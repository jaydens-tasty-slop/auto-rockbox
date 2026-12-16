"""bt-peer sinkhid: multipoint, the virtual sink (sink.py) and a virtual
DualShock 4 or keyboard (hid.py) connected to the stack at once. Three
controllers share one LocalLink: A served to the simulator as H4 over TCP,
the sink on B, the input device on C. The simulator, started here, scans,
connects the sink and plays a 1 kHz tone, then connects the input device
pad_at s later ($ROCKBOX_BT_TEST, bt-simtest.c). While the stream runs:

  pad up      the input device's channels come up beside the stream; it
              presses its keys
  pad drop    the simulator disconnects it (drop_at): the sink stays
  pad back    the simulator connects it again (back_at), or with pad_pages
              it pages the stack (a build with BT_SCAN_WHILE_LINKED); keys
  pad lost    its link is lost (both sides see a timeout): beside the sink
              the stack does not page it (that would cost the stream gaps);
              it comes back as in pad back (relink_at); keys
  sink lost   the sink's link is lost: the input device stays up (keys
              meanwhile) and the stack pages the sink again, which streams
  pad alone   the sink disconnects, then the pad's link is lost: now the
              stack pages it again; keys

Each phase has timeout s. The stream until the sink's loss is judged as a
sink run's (tone, gaps, stalls, RTP/SBC, stack violations), after its lead
(the simulator's switch from its own sink leaves up to ~2 s of silence);
the keys the simulator logs must be the presses of every round. Exit 0:
PASS. Outputs in OUT: peer.log, sim.log, stream.sbc, stream.wav,
hci-stack.btsnoop, keys.json (the input device's), sink/keys.json.
"""

from __future__ import annotations

import asyncio
import signal
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from bumble.host import Host
from bumble.link import LocalLink
from bumble.transport.common import AsyncPipeSink

from . import hidkeys
from .analysis import analyse_wav
from .controller import PeerController, StackHciServer
from .hid import InputDevice, start_sim, stop_sim
from .logs import Tally, log, peer_logging
from .media import FAILING, TONE_TOLERANCE, Recorder
from .options import HidOptions, SinkHidOptions, SinkOptions, split_hci
from .sink import Sink, decode

LEAD_S = 3.0                # the stream's start that is not judged (see above)
QUIET_S = 8.0               # past the stack's re-page delay (5 s)
FLOWING_S = 1.0             # media arrived this recently: the stream flows
TONE_S = 240                # the tone made in simdisk if missing


@dataclass
class Phase:
    name: str
    ok: bool
    note: str


class Run:
    """The sink and the input device in one run, and the phases' results"""

    def __init__(self, opts: SinkHidOptions, sink: Sink, pad: InputDevice,
                 pad_ctrl: PeerController) -> None:
        self.opts = opts
        self.sink = sink
        self.pad = pad
        self.pad_ctrl = pad_ctrl
        self.phases: list[Phase] = []
        self.rounds = 0
        self.judged_until: float | None = None      # audio seconds: the sink's loss
        self.pad_dropped = False                     # while the sink was away

    def flowing(self) -> bool:
        p = self.sink.recorder.packets
        return bool(p) and time.monotonic() - p[-1].arrival < FLOWING_S

    def phase(self, name: str, ok: bool, note: str) -> bool:
        self.phases.append(Phase(name, ok, note))
        log.info("PHASE %s: %s (%s)", name, "ok" if ok else "FAILED", note)
        return ok

    async def until(self, what: Callable[[], bool]) -> bool:
        """WHAT came true within the phase timeout"""
        deadline = time.monotonic() + self.opts.timeout
        while not what():
            if time.monotonic() > deadline:
                return False
            await asyncio.sleep(0.1)
        return True

    async def keys(self) -> None:
        await asyncio.sleep(1)
        await self.pad.press_all()
        self.rounds += 1

    def beside(self) -> str:
        """How the sink fares meanwhile"""
        if self.sink.connection is None:
            return "the sink's link is gone"
        return "stream flows" if self.flowing() else "the sink's stream stands still"

    async def run(self) -> None:
        """The phases in turn, until one fails"""
        o = self.opts
        if not self.phase("sink streams", await self.until(self.flowing),
                          "the stack paged the sink and started the stream"):
            return
        ok = await self.until(self.pad.up.is_set)
        if not self.phase("pad up", ok and self.flowing(), f"pad channels up: {ok}, "
                          + self.beside()):
            return
        await self.keys()
        if not self.phase("keys beside the stream", self.flowing(), self.beside()):
            return

        ok = await self.until(lambda: not self.pad.up.is_set())
        if not self.phase("pad drop", ok and self.sink.connection is not None
                          and self.flowing(), f"pad dropped: {ok}, " + self.beside()):
            return
        ok = await self.pad_back()
        if not self.phase("pad back", ok and self.flowing(),
                          ("the pad paged the stack" if o.pad_pages
                           else "the stack paged the pad") + f": {ok}, " + self.beside()):
            return
        await self.keys()

        self.lose_pad()
        await asyncio.sleep(QUIET_S)
        quiet = not self.pad_ctrl.classic_connections
        ok = quiet and await self.pad_back()
        if not self.phase("pad lost", ok and self.flowing(),
                          f"not paged beside the sink: {quiet}, back: {ok}, "
                          + self.beside()):
            return
        await self.keys()

        log.info("LINK: the sink's link is lost")
        self.judged_until = self.sink.recorder.audio_seconds
        segment = self.sink.recorder.segment
        self.sink.ctrl.lose_links()
        watch = asyncio.ensure_future(self.watch_pad())
        await self.keys()
        ok = await self.until(lambda: self.sink.recorder.segment > segment and self.flowing())
        watch.cancel()
        if not self.phase("sink lost", ok and not self.pad_dropped,
                          f"the stack paged the sink again and streams: {ok}; the pad "
                          + ("dropped meanwhile" if self.pad_dropped else "stayed up")):
            return

        log.info("LINK: the sink disconnects")
        if self.sink.connection is not None:
            await self.sink.connection.disconnect()
        await asyncio.sleep(1)
        self.lose_pad()
        ok = await self.until(self.pad.up.is_set)
        self.phase("pad alone", ok, f"the stack paged the pad again: {ok}")
        if ok:
            await self.keys()
        await asyncio.sleep(2)

    def lose_pad(self) -> None:
        log.info("LINK: the pad's link is lost")
        self.pad_ctrl.lose_links()
        self.pad.up.clear()         # channels the pad opened tell nobody

    async def pad_back(self) -> bool:
        """The pad's channels up again: the stack's doing, or with pad_pages
        the pad pages it"""
        task = None
        if self.opts.pad_pages:
            self.pad.opts.connect_delay = 1.0
            task = asyncio.ensure_future(self.pad.connect())
        ok = await self.until(self.pad.up.is_set)
        if task is not None:
            await asyncio.wait([task], timeout=self.opts.timeout)
        return ok

    async def watch_pad(self) -> None:
        while True:
            if not self.pad.up.is_set():
                self.pad_dropped = True
            await asyncio.sleep(0.05)


def ensure_tone(sim: Path, freq: float) -> str:
    """The FREQ Hz tone's path in SIM's simdisk (made with ffmpeg if
    missing)"""
    name = f"sinkhid-{freq:g}hz.mp3"
    path = sim / "simdisk" / name
    if not path.exists():
        subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi",
                        "-i", f"sine=frequency={freq:g}:duration={TONE_S}:"
                        "sample_rate=44100", "-ac", "2", "-b:a", "128k", str(path)],
                       check=True, timeout=120)
    return "/" + name


def judge(opts: SinkHidOptions, run: Run, rec: Recorder, tally: Tally) -> bool:
    """The stream until the sink's loss, the keys, the phases"""
    def out(s: str = "") -> None:
        log.info("%s", s)
    out("=" * 25 + " bt-peer sinkhid report " + "=" * 25)
    for p in run.phases:
        out(f"{p.name}: {'ok' if p.ok else 'FAILED'} ({p.note})")
    reasons = [f"phase {p.name}" for p in run.phases if not p.ok]
    if not run.phases or run.phases[-1].name != "pad alone":
        reasons.append("did not get through the phases")
    out("controller patches exercised: " + tally.patches_line())
    timing = rec.summary(out)
    until = run.judged_until if run.judged_until is not None else rec.audio_seconds
    stalls = [s for s in timing.stalls if s[0] < until]
    wav = None
    if rec.packets and decode(rec.path, opts.out / "stream.wav"):
        wav = analyse_wav(opts.out / "stream.wav", out)
    gaps = [g for g in (wav.gaps if wav else []) if LEAD_S <= g[0] < until]
    for start, length in gaps[:20]:
        out(f"  GAP: {length:.0f} ms below half the median level at {start:.3f} s")
    tol = opts.expect_freq * TONE_TOLERANCE
    if wav is None:
        reasons.append("no stream" if not rec.packets else "ffmpeg decode failed")
    elif any(m is None or abs(m - opts.expect_freq) > tol for m in wav.medians):
        reasons.append("tone")
    if gaps:
        reasons.append("audio gaps")
    if stalls:
        reasons.append("stalls")
    reasons += [kind for kind in FAILING if rec.problems.get(kind)]
    if tally.violations_line():
        reasons.append("HCI/L2CAP violations " + tally.violations_line())
    outcome = hidkeys.check_sim_log((opts.out / "sim.log").read_text(errors="replace"),
                                    opts.press * run.rounds, opts.buttons)
    for line in outcome.notes:
        out(line)
    if not outcome.ok:
        reasons.append("keys")
    out(f"RESULT: {'FAIL' if reasons else 'PASS'}  phases {len(run.phases)}  key rounds "
        f"{run.rounds}  audio gaps {len(gaps)}  stalls>100ms {len(stalls)}  stack violations "
        f"{sum(tally.violations.values())}  judged {until:.1f} s of {rec.audio_seconds:.1f} s"
        + (f"  [{'; '.join(reasons)}]" if reasons else ""))
    return not reasons


async def run(opts: SinkHidOptions) -> int:
    loop = asyncio.get_running_loop()
    stop = asyncio.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    tally = Tally()
    link = LocalLink()
    recorder = Recorder(opts.out / "stream.sbc")
    sink_opts = SinkOptions(out=opts.out / "sink", sink_address=opts.sink_address,
                            seconds=0, expect_freq=opts.expect_freq)
    sink = Sink(sink_opts, link, recorder, tally)
    pad_opts = HidOptions(out=opts.out, kind=opts.kind, press=opts.press,
                          step=opts.step, hold=opts.hold, hci=opts.hci, stack=opts.stack,
                          device_address=opts.device_address, sim=opts.sim,
                          buttons=opts.buttons)
    pad_ctrl = PeerController("C", link, opts.device_address, tally, acl_size=1021,
                              acl_count=8, le=False)
    pad = InputDevice(pad_opts, Host(pad_ctrl, AsyncPipeSink(pad_ctrl)), tally,
                      opts.stack.address, address=opts.device_address)
    for device in (sink.device, pad.device):
        await device.power_on()
        await device.set_discoverable(True)
        await device.set_connectable(True)
    server = StackHciServer(link, opts.stack, tally, opts.out / "hci-stack.btsnoop",
                            watch=pad.watch_passkey)
    sink.stack_server = server
    host, port = split_hci(opts.hci)
    await server.start(host, port)
    tone = ensure_tone(opts.sim, opts.expect_freq)
    test = (f"on=2 scan connect={opts.sink_address} connect={opts.device_address}@"
            f"{opts.pad_at:g} disconnect={opts.device_address}@{opts.drop_at:g} "
            + ("" if opts.pad_pages else f"connect={opts.device_address}@{opts.back_at:g} "
               f"connect={opts.device_address}@{opts.relink_at:g} ")
            + f"play={tone}")
    log.info('peer ready: stack HCI on %s:%d, sink %s, %s %s', host or "*", server.port,
             opts.sink_address, opts.kind, opts.device_address)
    sim = start_sim(pad_opts, server.port, test)
    run_ = Run(opts, sink, pad, pad_ctrl)
    tasks = [asyncio.ensure_future(pad.stream())]
    try:
        main = asyncio.ensure_future(run_.run())
        stopped = asyncio.ensure_future(stop.wait())
        tasks += [main, stopped]
        await asyncio.wait([main, stopped], return_when=asyncio.FIRST_COMPLETED)
        if stop.is_set():
            log.info("stopping: signal")
    finally:
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        stop_sim(sim)
        recorder.stop()
        sink.stopping = True
        server.close()
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.remove_signal_handler(sig)
    return 0 if judge(opts, run_, recorder, tally) else 1


def main(opts: SinkHidOptions) -> int:
    opts.out.mkdir(parents=True, exist_ok=True)
    (opts.out / "sink").mkdir(exist_ok=True)
    if opts.forget:
        for keys in (opts.out / "keys.json", opts.out / "sink/keys.json",
                     opts.sim / "simdisk/.rockbox/bluetooth.dat"):
            keys.unlink(missing_ok=True)
    with peer_logging(opts.out / "peer.log", opts.verbose, opts.trace):
        return asyncio.run(run(opts))
