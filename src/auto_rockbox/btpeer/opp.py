"""bt-peer oppsend: a phone sending files to the stack's object push server
(OBEX over RFCOMM), as "send via Bluetooth" does. Controller A is served
to the simulator, started here, as H4 over TCP; the phone runs on another
controller of the same LocalLink. The simulator turns Bluetooth on and
makes the stack discoverable; the phone finds it by inquiry, pages it,
pairs (Just Works), looks up the Object Push channel over SDP, opens it
and connects OBEX, then puts each file in packets as large as the server
takes and disconnects.

The simulator answers each offer's screen (files=yes or no, a press a
second until it is answered, or one press only: press_once; none leaves it
to time out: no key may be pressed then); with auto_accept it takes the
files of a sender paired before their link without asking (no key may be
pressed for those, and one must for a file on a link paired on it), and
relink puts each file on a link of its own, paged anew; the screen dark when the offer
comes if its backlight goes off soon (backlight), and may cancel a file
once N bytes are in (cancel=N) or shut
down (shutdown=N: the transfer breaks off with the link); the phone may
abort one itself (abort_at), or break the first one off with a new
Connect (reconnect_at: the others must then arrive whole, under their own
names). What arrives in simdisk/Downloads
is checked against what was sent: each accepted file whole (SHA-256)
under the name the apps give it (" (1)" and so on when the name is
taken), nothing left of the others; and each one seen done through the
apps' bt_file_info(), though the next was offered first. The files the run made there are
deleted afterwards (keep: left).

With sink, the virtual sink (sink.py) first streams a 1 kHz tone from the
simulator, then the files come: the stack is linked to the sink, so the
phone can only page it while it is discoverable. Accepting a file stops
playback (its memory takes the file), so the stream must stop within
STOP_S of the first answer, and the files arrive whole meanwhile; the
stream up to then is judged as a sink run's after its lead.

Exit 0: PASS. Outputs in OUT: peer.log, sim.log, hci-stack.btsnoop,
keys.json (the phone's), files.txt (one line per file); with sink also
stream.sbc, stream.wav, sink/keys.json.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import re
import signal
import time
from collections import Counter
from pathlib import Path

from bumble import core, hci, rfcomm
from bumble.core import PhysicalTransport
from bumble.device import Connection, Device
from bumble.host import Host
from bumble.link import LocalLink
from bumble.transport.common import AsyncPipeSink

from .analysis import analyse_wav
from .controller import PeerController, StackHciServer
from .hid import launch_sim, stop_sim
from .logs import Tally, log, peer_logging, why
from .media import FAILING, TONE_TOLERANCE, Recorder
from .obex import (
    CONNECT_PACKET,
    FORBIDDEN,
    SUCCESS,
    ObexClient,
    Sent,
    damage_note,
    free_name,
    make_file,
    response_name,
    stored_name,
)
from .options import OppOptions, SinkOptions, split_hci
from .profiles import authenticate, classic_device, just_works
from .sink import Sink, decode
from .sinkhid import ensure_tone

PHONE_NAME = "Bumble Phone"
PHONE_COD = 0x5A020C            # object transfer, telephony...; phone, smartphone

INQUIRY_S = 3.0                 # each inquiry the phone makes to find the stack
SECURE_S = 10.0                 # for the stack to secure a link it made
LEAD_S = 3.0                    # the stream's start that is not judged
FLOWING_S = 1.0                 # media arrived this recently: the stream flows
STOP_S = 2.0                    # the stream ends this soon after the first answer
MODE_S = 2.0                    # a sniff request's Mode Change
RELINK_S = 1.0                  # relink: the stack sees the link go before the next page
MODE_SNIFF = hci.HCI_Mode_Change_Event.Mode.SNIFF
DONE_LINE = re.compile(r"^bt-test: file \d+ done ", re.MULTILINE)
KEY_LINE = re.compile(r"^bt-test: file (\d+) key$", re.MULTILINE)


class Phone:
    """The sender on its controller: finds the stack, pages and pairs,
    then puts the files over OBEX"""

    def __init__(self, opts: OppOptions, link: LocalLink, tally: Tally, name: str) -> None:
        self.opts = opts
        self.ctrl = PeerController(name, link, opts.sender_address, tally, acl_size=1021,
                                   acl_count=8, air_kbps=opts.stack.acl_rate, le=False)
        self.device: Device = classic_device(PHONE_NAME, PHONE_COD,
                                             Host(self.ctrl, AsyncPipeSink(self.ctrl)),
                                             opts.out / "keys.json", just_works(),
                                             address=opts.sender_address)
        self.mtu = 0
        self.sniff_faults: list[str] = []
        self.keyed: list[Connection] = []   # links a link key came on: paired on them
        self.device.on("connection", self.on_connection)

    def on_connection(self, conn: Connection) -> None:
        conn.on(conn.EVENT_LINK_KEY, lambda: self.keyed.append(conn))

    async def ask_sniff(self, conn: Connection) -> bool | None:
        """Asks for sniff mode on CONN (--sniff): whether the link went to
        sniff (False: refused), None if it was in sniff already"""
        if conn.classic_mode == MODE_SNIFF:
            return None
        done: asyncio.Future[bool] = asyncio.get_running_loop().create_future()

        def changed(*_args: object) -> None:
            if not done.done():
                done.set_result(conn.classic_mode == MODE_SNIFF)
        conn.on(conn.EVENT_MODE_CHANGE, changed)
        conn.on(conn.EVENT_MODE_CHANGE_FAILURE, changed)
        n = self.opts.sniff
        try:
            await self.device.send_command(hci.HCI_Sniff_Mode_Command(
                connection_handle=conn.handle, sniff_max_interval=n, sniff_min_interval=n,
                sniff_attempt=1, sniff_timeout=0))
            return await asyncio.wait_for(done, MODE_S)
        finally:
            conn.remove_listener(conn.EVENT_MODE_CHANGE, changed)
            conn.remove_listener(conn.EVENT_MODE_CHANGE_FAILURE, changed)

    async def sniff_around(self, conn: Connection, when: str) -> None:
        """Before a file and after the last: sniff mode must be allowed"""
        if await self.ask_sniff(conn) is False:
            self.sniff_faults.append(f"sniff refused {when}")
        log.info("sniff: asked %s: link %s", when, "in sniff" if conn.classic_mode ==
                 MODE_SNIFF else "active")

    async def sniff_within(self, conn: Connection, name: str) -> None:
        """Between an accepted file's packets: the stack took the link out
        of sniff when it took the file, and refuses it until the end"""
        fault = None
        if conn.classic_mode == MODE_SNIFF:
            fault = f"the link stayed in sniff during {name}"
        elif await self.ask_sniff(conn):
            fault = f"sniff allowed during {name}"
        if fault and fault not in self.sniff_faults:
            self.sniff_faults.append(fault)

    async def find_stack(self) -> bool:
        """Inquiries until the stack answers one (it is discoverable)"""
        stack = self.opts.stack.address.upper()
        found = asyncio.Event()

        def on_result(address: hci.Address, *_args: object) -> None:
            if str(address).split("/")[0].upper() == stack:
                found.set()
        self.device.on("inquiry_result", on_result)
        deadline = time.monotonic() + self.opts.timeout
        try:
            while not found.is_set() and time.monotonic() < deadline:
                await self.device.start_discovery(auto_restart=False)
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(found.wait(), INQUIRY_S)
                await self.device.stop_discovery()
        finally:
            self.device.remove_listener("inquiry_result", on_result)
        log.info("inquiry: the stack %s", "answered: discoverable" if found.is_set()
                 else "never answered")
        return found.is_set()

    async def connect(self) -> Connection:
        """The link to the stack: the one it made (it pages its most
        recent paired device at power-on), else a page; secured"""
        addr = hci.Address(self.opts.stack.address, hci.Address.PUBLIC_DEVICE_ADDRESS)
        conn = self.device.find_connection_by_bd_addr(addr, PhysicalTransport.BR_EDR)
        if conn is not None:
            log.info("ACL: the stack connected to us already; waiting for it to secure it")
            deadline = time.monotonic() + SECURE_S
            while not conn.is_encrypted and time.monotonic() < deadline:
                await asyncio.sleep(0.1)
        else:
            log.info("ACL: paging the stack %s", self.opts.stack.address)
            conn = await self.device.connect(addr, transport=PhysicalTransport.BR_EDR)
        if not conn.is_encrypted:
            await authenticate(self.device, conn)
            await conn.encrypt()
        log.info("ACL: up, authenticated and encrypted")
        return conn

    async def send(self, files: list[Sent]) -> str | None:
        """Finds the stack and puts FILES: on one link, or with relink each
        on its own; a failure on the way, or None"""
        if not await self.find_stack():
            return "the stack was not discoverable"
        if not self.opts.relink:
            return await self.session(files)
        for i, f in enumerate(files):
            if i:
                await asyncio.sleep(RELINK_S)
            if failure := await self.session([f]):
                return failure
        return None

    async def session(self, files: list[Sent]) -> str | None:
        """Connects, puts FILES and disconnects; a failure on the way, or
        None"""
        conn = await self.connect()
        fresh = any(c is conn for c in self.keyed)
        log.info("ACL: %s", "paired on this link" if fresh else "paired before this link")
        for f in files:
            f.fresh = fresh
        channel = await rfcomm.find_rfcomm_channel_with_uuid(
            conn, core.BT_OBEX_OBJECT_PUSH_SERVICE)
        if channel is None:
            return "no Object Push record in the stack's SDP"
        log.info("SDP: Object Push on RFCOMM channel %d", channel)
        mux = await rfcomm.Client(conn).start()
        dlc = await mux.open_dlc(channel, max_frame_size=self.opts.frame_size)
        self.mtu = dlc.mtu
        log.info("RFCOMM: DLC open, frames up to %d bytes (asked %d)", dlc.mtu,
                 self.opts.frame_size)
        async def send(packet: bytes) -> None:
            dlc.write(packet)
        name = ""

        async def between() -> None:
            await self.sniff_within(conn, name)
        obex = ObexClient(send, between if self.opts.sniff else None)
        dlc.sink = obex.on_data
        if (code := await obex.connect()) != SUCCESS:
            return f"OBEX Connect answered {response_name(code)}"
        for i, f in enumerate(files):
            name = f.name
            if self.opts.sniff:
                await self.sniff_around(conn, f"before {f.name}")
            if not i and self.opts.reconnect_at is not None:
                await obex.put(f.name, f.path.read_bytes(), self.opts.reconnect_at, f,
                               CONNECT_PACKET)
            else:
                await obex.put(f.name, f.path.read_bytes(), self.opts.abort_at, f)
            log.info("put %s: %s, %d of %d bytes, %.2f s after the answer (%.1f KiB/s)",
                     f.name, response_name(f.code), f.bytes_sent, f.size, f.seconds, f.kbps)
        if self.opts.sniff:
            await self.sniff_around(conn, "after the last file")
        await obex.disconnect()
        await dlc.disconnect()
        await mux.disconnect()
        await conn.disconnect()
        return None


def check(opts: OppOptions, files: list[Sent], before: set[str], downloads: Path
          ) -> list[str]:
    """What arrived against what was sent; the reasons it fails"""
    reasons = []
    taken = set(before)
    # refused, timed out (No) or cancelled: Forbidden; else Success (to the
    # last packet, or to the Abort)
    refused = opts.answer != "yes" or opts.cancel_at is not None
    cut = opts.shutdown_at is not None          # no final response at all
    want = None if cut else FORBIDDEN if refused else SUCCESS
    whole = not refused and not cut and opts.abort_at is None
    for i, f in enumerate(files):
        if whole and (i or opts.reconnect_at is None):
            f.saved_as = free_name(stored_name(f.name), taken)
            taken.add(f.saved_as)
        if f.code != want:
            f.result = f"FAIL: answered {response_name(f.code)}, expected {response_name(want)}"
        elif opts.cancel_at is not None and f.bytes_sent <= opts.cancel_at:
            f.result = "FAIL: refused before the cancel"
        elif f.saved_as is None:
            f.result = "ok: nothing kept"
        else:
            path = downloads / f.saved_as
            if not path.is_file():
                f.result = f"FAIL: {f.saved_as} missing"
            elif hashlib.sha256(path.read_bytes()).hexdigest() != f.sha256:
                f.result = f"FAIL: {f.saved_as} differs: {damage_note(f.path, path)}"
            else:
                f.result = f"ok: {f.saved_as} whole"
        if f.result.startswith("FAIL"):
            reasons.append(f"{f.name}: {f.result[6:]}")
    now = {p.name for p in downloads.iterdir()} if downloads.is_dir() else set()
    extra = now - before - {f.saved_as for f in files if f.saved_as}
    if extra:
        reasons.append("left in Downloads: " + ", ".join(sorted(extra)))
    return reasons


def auto_accept_faults(opts: OppOptions, files: list[Sent], keys: list[str]) -> list[str]:
    """With auto_accept, the keys pressed at each offer (KEYS: the offer id
    of each "file ID key" line; the stack numbers offers from 1, one a
    file): none for a file from a sender paired before its link, at least
    one for one paired on it (the prompt shows)"""
    if not opts.auto_accept:
        return []
    pressed = Counter(int(k) for k in keys)
    faults = []
    for i, f in enumerate(files):
        n = pressed.get(i + 1, 0)
        if f.fresh and not n:
            faults.append(f"{f.name}: paired on its link, yet taken with no key")
        elif not f.fresh and n:
            faults.append(f"{f.name}: from a paired sender, yet {n} key(s) pressed")
    return faults


class Stream:
    """With sink: the sink streaming a tone until the first file is taken"""

    def __init__(self, opts: OppOptions, link: LocalLink, tally: Tally) -> None:
        self.recorder = Recorder(opts.out / "stream.sbc")
        self.sink = Sink(SinkOptions(out=opts.out / "sink", sink_address=opts.sink_address,
                                     seconds=0, expect_freq=opts.expect_freq),
                         link, self.recorder, tally)

    def flowing(self) -> bool:
        p = self.recorder.packets
        return bool(p) and time.monotonic() - p[-1].arrival < FLOWING_S

    def stopped_by(self, t: float) -> bool:
        """The last media came before T (time.monotonic())"""
        p = self.recorder.packets
        return bool(p) and p[-1].arrival < t

    async def wait_flowing(self, timeout: float) -> bool:
        deadline = time.monotonic() + timeout
        while not self.flowing():
            if time.monotonic() > deadline:
                return False
            await asyncio.sleep(0.1)
        return True

    def judge(self, opts: OppOptions, tally: Tally) -> list[str]:
        """The stream after its lead: tone, gaps, stalls, packet problems"""
        def out(s: str) -> None:
            log.info("%s", s)
        rec = self.recorder
        timing = rec.summary(out)
        reasons = []
        wav = None
        if rec.packets and decode(rec.path, opts.out / "stream.wav"):
            wav = analyse_wav(opts.out / "stream.wav", out)
        gaps = [g for g in (wav.gaps if wav else []) if g[0] >= LEAD_S]
        for start, length in gaps[:20]:
            out(f"  GAP: {length:.0f} ms below half the median level at {start:.3f} s")
        tol = opts.expect_freq * TONE_TOLERANCE
        if wav is None:
            reasons.append("no stream" if not rec.packets else "ffmpeg decode failed")
        elif any(m is None or abs(m - opts.expect_freq) > tol for m in wav.medians):
            reasons.append("tone")
        if gaps:
            reasons.append(f"{len(gaps)} audio gaps")
        if timing.stalls:
            reasons.append(f"{len(timing.stalls)} stalls")
        reasons += [kind for kind in FAILING if rec.problems.get(kind)]
        if tally.violations_line():
            reasons.append("HCI/L2CAP violations " + tally.violations_line())
        out(f"stream: {rec.audio_seconds:.1f} s, audio gaps {len(gaps)}, stalls>100ms "
            f"{len(timing.stalls)}")
        return reasons


class Run:
    """The phone, the files and (with sink) the stream of one run"""

    def __init__(self, opts: OppOptions, tally: Tally) -> None:
        self.opts = opts
        self.tally = tally
        link = LocalLink()
        self.stream = Stream(opts, link, tally) if opts.sink else None
        self.phone = Phone(opts, link, tally, "C" if self.stream else "B")
        self.files = [Sent(p, p.name, p.stat().st_size,
                           hashlib.sha256(p.read_bytes()).hexdigest()) for p in opts.files]
        self.downloads = opts.sim / "simdisk" / "Downloads"
        self.before = self.listing()
        self.server = StackHciServer(link, opts.stack, tally, opts.out / "hci-stack.btsnoop")
        if self.stream:
            self.stream.sink.stack_server = self.server

    def listing(self) -> set[str]:
        d = self.downloads
        return {p.name for p in d.iterdir()} if d.is_dir() else set()

    def test_words(self) -> str:
        """The simulator's: on, discoverable, the answers (and the stream)"""
        o = self.opts
        words = [f"discoverable={int(o.discoverable)}"]
        if o.answer != "none":
            words.append(f"files={o.answer}")
        if o.press_once is not None:
            words.append(f"once={o.press_once}")
        if o.backlight is not None:
            words.append(f"backlight={o.backlight}")
        if o.cancel_at is not None:
            words.append(f"cancel={o.cancel_at}")
        if o.shutdown_at is not None:
            words.append(f"shutdown={o.shutdown_at}")
        if o.squeeze:
            words.append(f"squeeze={o.squeeze}")
        # either way: the simulator saves the setting with the others
        words.append("autoaccept=on" if o.auto_accept else "autoaccept=off")
        if self.stream:
            words = ["scan", f"connect={o.sink_address}",
                     f"play={ensure_tone(o.sim, o.expect_freq)}", *words]
        return " ".join(["on=2", *words])

    async def work(self) -> str | None:
        """The stream first (with sink), then the files, which stop it; a
        failure, or None"""
        if self.stream and not await self.stream.wait_flowing(self.opts.timeout):
            return "the sink's stream did not start"
        if self.opts.shutdown_at is not None:
            try:
                await self.phone.send(self.files)
            except Exception as error:      # the link goes with the simulator
                log.info("the transfer broke off: %s", why(error))
                return None
            return "the transfer outlived the shutdown"
        failure = await self.phone.send(self.files)
        first = self.files[0].answered if self.files else 0.0
        if self.stream and failure is None and first and not self.stream.stopped_by(
                first + STOP_S):
            failure = "the stream went on after a file was taken"
        return failure

    def report(self, failure: str | None) -> bool:
        def out(s: str) -> None:
            log.info("%s", s)
        out("=" * 25 + " bt-peer oppsend report " + "=" * 25)
        reasons = [failure] if failure else []
        reasons += check(self.opts, self.files, self.before, self.downloads)
        reasons += self.phone.sniff_faults
        sim_log = self.opts.out / "sim.log"
        text = sim_log.read_text(errors="replace") if sim_log.is_file() else ""
        if (done := len(DONE_LINE.findall(text))) != (
                want := sum(f.saved_as is not None for f in self.files)):
            reasons.append(f"the apps saw {done} file(s) done, not {want}")
        keys = KEY_LINE.findall(text)
        reasons += auto_accept_faults(self.opts, self.files, keys)
        if self.opts.answer == "none" and keys:
            reasons.append(f"{len(keys)} key(s) pressed with --answer none")
        elif self.opts.press_once is not None and len(keys) != len(self.files):
            reasons.append(f"{len(keys)} key(s) pressed for {len(self.files)} offer(s)")
        lines = [f"{f.name}: {f.size} bytes, {response_name(f.code)}, {f.bytes_sent} sent, "
                 f"{f.seconds:.2f} s after the answer ({f.kbps:.1f} KiB/s): {f.result}"
                 for f in self.files]
        for line in lines:
            out(line)
        (self.opts.out / "files.txt").write_text("\n".join(lines) + "\n")
        whole = [f for f in self.files if f.saved_as and f.result.startswith("ok")]
        total = sum(f.after_answer for f in whole)
        secs = sum(f.seconds for f in whole)
        if self.stream:
            reasons += self.stream.judge(self.opts, self.tally)
        elif self.tally.violations_line():
            reasons.append("HCI/L2CAP violations " + self.tally.violations_line())
        out("controller patches exercised: " + self.tally.patches_line())
        if not self.opts.keep:
            for f in whole:
                (self.downloads / str(f.saved_as)).unlink(missing_ok=True)
        out(f"RESULT: {'FAIL' if reasons else 'PASS'}  files {len(self.files)}  whole "
            f"{len(whole)}  RFCOMM frames {self.phone.mtu} B  throughput "
            + (f"{total / 1024 / secs:.1f} KiB/s" if total and secs else "-")
            + (f"  [{'; '.join(reasons)}]" if reasons else ""))
        return not reasons


async def run(opts: OppOptions) -> int:
    loop = asyncio.get_running_loop()
    stop = asyncio.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    tally = Tally()
    r = Run(opts, tally)
    devices = ([r.stream.sink.device] if r.stream else []) + [r.phone.device]
    for device in devices:
        await device.power_on()
        await device.set_discoverable(True)
        await device.set_connectable(True)
    host, port = split_hci(opts.hci)
    await r.server.start(host, port)
    log.info("peer ready: stack HCI on %s:%d, phone %s, %d file(s), %d bytes", host or "*",
             r.server.port, opts.sender_address, len(r.files), sum(f.size for f in r.files))
    sim = launch_sim(opts.sim, opts.out, opts.hci, r.server.port, r.test_words())
    failure: str | None = None
    work = asyncio.ensure_future(r.work())
    stopped = asyncio.ensure_future(stop.wait())
    try:
        await asyncio.wait([work, stopped], return_when=asyncio.FIRST_COMPLETED)
        failure = "stopped by a signal" if stop.is_set() else work.result()
    except Exception as error:      # a Bumble or protocol error ends the run as a FAIL
        failure = why(error)
    finally:
        work.cancel()
        stopped.cancel()
        stop_sim(sim)
        if r.stream:
            r.stream.recorder.stop()
            r.stream.sink.stopping = True
        r.server.close()
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.remove_signal_handler(sig)
    return 0 if r.report(failure) else 1


def main(opts: OppOptions) -> int:
    opts.out.mkdir(parents=True, exist_ok=True)
    if opts.sink:
        (opts.out / "sink").mkdir(exist_ok=True)
    opts.files = opts.files + [make_file(opts.out, size, opts.pattern)
                               for size in opts.make]
    if opts.forget:
        for keys in (opts.out / "keys.json", opts.out / "sink/keys.json",
                     opts.sim / "simdisk/.rockbox/bluetooth.dat"):
            keys.unlink(missing_ok=True)
    with peer_logging(opts.out / "peer.log", opts.verbose, opts.trace):
        return asyncio.run(run(opts))
