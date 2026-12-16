"""bt-peer oppreceive: the simulator sends files to a virtual computer's
object push server, as the file browser's "Send via Bluetooth" does once a
device is picked. Controller A is served to the simulator, started here,
as H4 over TCP; the computer runs on controller B of the same LocalLink:
connectable, with an Object Push record in its SDP (an RFCOMM channel not
the stack's own) and an OBEX server on that channel (ObexServer).

The files (--make, random or a counter pattern) go into a folder of their
own in the simulator's simdisk; the simulator sends the one file there, or
with folder the folder (send=ADDR>PATH): its files and its folders', the
second file a folder down, the third two (SUBDIRS, in turn), beside an
empty folder; they arrive side by side. It may cancel a file once N bytes
of it went (sendcancel=N). The computer answers each file (answer no:
Forbidden to its first packet; refuse_at: Forbidden once N bytes of it
came) and may lose the link once N bytes came (drop_at). The run ends
when the simulator says its send ended, and judges: what the computer
kept against what was sent (byte for byte), the folder headers it came
with (sent_folders()), each file's result in the simulator's push lines,
the requests (none over the largest packet the computer takes, each with
its ConnectionID if it gave one) and the HCI/L2CAP checks.

With receiver_sim, a second simulator receives instead of the computer,
on controller B (receiver_address): discoverable, it answers each file
(files=yes or no, Auto-Accept off, Save Received Files To save_to) and
with drop_at powers off once that many bytes of a file are in, its link
lost with it. What it saved is checked against what was sent, where it
belongs (Downloads, or the sender's folder, and below it the folders the
file was sent in: sent_folders()), and its own lines for
what it saw of each file; Abort, packet sizes and ConnectionID are the
computer's checks only.

Exit 0: PASS. Outputs in OUT: peer.log, sim.log, hci-stack.btsnoop,
keys.json (the computer's), received/ (the files it kept), files.txt; with
receiver_sim, receiver/ (its sim.log and hci-stack.btsnoop) instead of the
computer's.
"""

from __future__ import annotations

import asyncio
import re
import shutil
import signal
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from bumble import core, rfcomm, sdp
from bumble.device import Connection, Device
from bumble.host import Host
from bumble.link import LocalLink
from bumble.transport.common import AsyncPipeSink

from .controller import PeerController, StackHciServer
from .hid import launch_sim, stop_sim
from .logs import Tally, log, peer_logging, why
from .obex import ObexServer, PushLog, Received, damage, make_file, parse_push, sent_folders
from .options import OppReceiveOptions, StackSettings, split_hci
from .profiles import classic_device, just_works

PC_NAME = "Bumble PC"
PC_COD = 0x10010C               # object transfer; computer, laptop
OPP_CHANNEL = 9                 # its Object Push channel (the stack's own is 2)
OPP_RECORD = 0x00010005
OPP_VERSION = 0x0102            # Object Push profile 1.2
SUPPORTED_FORMATS = 0x0303      # attribute: the formats it takes
ANY_FORMAT = 0xFF               # ...any type of object
SIM_DIR = "arb-oppreceive"      # the files to send, in simdisk
SUBDIRS = ("", "sub/", "sub/deeper/")   # with folder: file i's, in SIM_DIR (i mod 3)
EMPTY_DIR = "empty"             # ...and a folder with no files, passed over
POLL_S = 0.25                   # for the simulator's lines
LOST = ("lost", "failed")       # a link lost mid-file, as the simulator may say it
FILE_LINE = re.compile(r"^bt-test: file (\d+) (\w+) (\d+)/\d+ ?(.*)$", re.MULTILINE)


def opp_record(handle: int, channel: int) -> list[sdp.ServiceAttribute]:
    """An Object Push server's SDP record: its class, L2CAP, RFCOMM on
    CHANNEL and OBEX, the profile and its version, any format"""
    de = sdp.DataElement
    return [
        sdp.ServiceAttribute(sdp.SDP_SERVICE_RECORD_HANDLE_ATTRIBUTE_ID,
                             de.unsigned_integer_32(handle)),
        sdp.ServiceAttribute(sdp.SDP_SERVICE_CLASS_ID_LIST_ATTRIBUTE_ID,
                             de.sequence([de.uuid(core.BT_OBEX_OBJECT_PUSH_SERVICE)])),
        sdp.ServiceAttribute(sdp.SDP_PROTOCOL_DESCRIPTOR_LIST_ATTRIBUTE_ID, de.sequence([
            de.sequence([de.uuid(core.BT_L2CAP_PROTOCOL_ID)]),
            de.sequence([de.uuid(core.BT_RFCOMM_PROTOCOL_ID), de.unsigned_integer_8(channel)]),
            de.sequence([de.uuid(core.BT_OBEX_PROTOCOL_ID)]),
        ])),
        sdp.ServiceAttribute(sdp.SDP_BROWSE_GROUP_LIST_ATTRIBUTE_ID,
                             de.sequence([de.uuid(sdp.SDP_PUBLIC_BROWSE_ROOT)])),
        sdp.ServiceAttribute(sdp.SDP_BLUETOOTH_PROFILE_DESCRIPTOR_LIST_ATTRIBUTE_ID,
                             de.sequence([de.sequence([
                                 de.uuid(core.BT_OBEX_OBJECT_PUSH_SERVICE),
                                 de.unsigned_integer_16(OPP_VERSION)])])),
        sdp.ServiceAttribute(SUPPORTED_FORMATS,
                             de.sequence([de.unsigned_integer_8(ANY_FORMAT)])),
    ]


@dataclass
class Source:
    """A file the simulator sends: here, and its path in simdisk"""

    path: Path
    sim_path: str

    @property
    def name(self) -> str:
        return self.path.name


@dataclass
class Verdict:
    """What judge() found: the reasons the run fails, and a line per file"""

    reasons: list[str] = field(default_factory=list)
    lines: list[str] = field(default_factory=list)


def whole_wanted(opts: OppReceiveOptions) -> bool:
    """Each file should arrive whole: taken, and nothing breaks it off"""
    return (opts.answer == "yes" and opts.cancel_at is None and opts.drop_at is None
            and opts.refuse_at is None)


def result_faults(opts: OppReceiveOptions, files: int, push: PushLog) -> list[str]:
    """The simulator's result for each of FILES files against the run's"""
    results = push.results
    if opts.answer == "no":
        if not results or any(r != "declined" for r in results):
            return [f"results {results or 'none'}, expected declined"]
    elif opts.cancel_at is not None:
        if "cancelled" not in results:
            return [f"results {results or 'none'}: none cancelled"]
    elif opts.refuse_at is not None:
        if "failed" not in results:
            return [f"results {results or 'none'}: none failed"]
    elif opts.drop_at is not None:
        if not any(r in LOST for r in [*results, push.result]):
            return [f"results {results or 'none'} ({push.state} {push.result}): "
                    "the link loss was not seen"]
    elif len(results) != files or any(r != "ok" for r in results):
        return [f"results {results or 'none'}, expected ok for {files} file(s)"]
    return []


def judge(opts: OppReceiveOptions, sources: list[Source], server: ObexServer,
          push: PushLog, target: str) -> Verdict:
    """The files the computer kept, the simulator's results for them, the
    folder headers each came with (TARGET sent) and the requests, against
    what the run asked for"""
    v = Verdict(reasons=result_faults(opts, len(sources), push))
    got = {f.name: f for f in server.files}
    if opts.cancel_at is not None and not server.aborts:
        v.reasons.append("no Abort came")
    for s in sources:
        f = got.get(s.name)
        line, fault = describe(opts, s, f)
        v.lines.append(line)
        if fault:
            v.reasons.append(f"{s.name}: {fault}")
        want = sent_folders(target, s.sim_path)
        if f is not None and (f.folder, f.origin) != want:
            v.reasons.append(f"{s.name}: folders {f.folder}, {f.origin}; not "
                             f"{want[0]}, {want[1]}")
    strays = [f.name for f in server.files if f.name not in {s.name for s in sources}]
    if strays:
        v.reasons.append("files not sent: " + ", ".join(strays))
    v.reasons += server.faults
    return v


def describe(opts: OppReceiveOptions, s: Source, f: Received | None
             ) -> tuple[str, str | None]:
    """A file's line, and what is wrong with it (None: nothing). Kept
    whole only when the computer takes files and nothing breaks them off;
    a complete file must then be byte-identical, with its Length."""
    data = s.path.read_bytes()
    if f is None:
        return f"{s.name}: {len(data)} bytes, never offered", (
            "never offered" if whole_wanted(opts) else None)
    head = (f"{s.name}: {len(data)} bytes, {f.outcome}, {len(f.body)} in {f.packets} "
            f"packet(s)" + (f", {f.kbps:.1f} KiB/s" if f.outcome == "complete" else ""))
    if f.outcome != "complete":
        return head, f"{f.outcome}, not complete" if whole_wanted(opts) else None
    if opts.answer == "no":
        return head, "kept, though refused"
    if f.length != len(data):
        return head, f"Length {f.length}, not {len(data)}"
    if bytes(f.body) != data:
        return head, "differs: " + "; ".join(damage(data, bytes(f.body)))
    return head + ": whole", None


class Pc:
    """The computer on controller B: connectable, its Object Push record
    and server; the files put to it"""

    def __init__(self, opts: OppReceiveOptions, link: LocalLink, tally: Tally) -> None:
        self.opts = opts
        self.ctrl = PeerController("B", link, opts.receiver_address, tally, acl_size=1021,
                                   acl_count=8, air_kbps=opts.stack.acl_rate, le=False)
        self.device: Device = classic_device(PC_NAME, PC_COD,
                                             Host(self.ctrl, AsyncPipeSink(self.ctrl)),
                                             opts.out / "keys.json", just_works(),
                                             address=opts.receiver_address)
        self.device.sdp_service_records = {OPP_RECORD: opp_record(OPP_RECORD, OPP_CHANNEL)}
        self.server = ObexServer(self.write, answer=opts.answer, max_packet=opts.max_packet,
                                 connection_id=opts.connection_id, on_bytes=self.maybe_drop,
                                 refuse_at=opts.refuse_at)
        self.dlc: rfcomm.DLC | None = None
        self.dropped = False
        rfcomm.Server(self.device).listen(self.on_dlc, OPP_CHANNEL)
        self.device.on("connection", self.on_connection)

    def on_connection(self, conn: Connection) -> None:
        log.info("ACL: the stack connected (handle %d)", conn.handle)
        conn.on("disconnection", lambda reason: log.info("ACL: down (%s)", reason))

    def on_dlc(self, dlc: rfcomm.DLC) -> None:
        log.info("RFCOMM: DLC open on channel %d, frames up to %d bytes", OPP_CHANNEL,
                 dlc.mtu)
        self.dlc = dlc
        dlc.sink = self.server.on_data
        dlc.on(dlc.EVENT_CLOSE, self.on_close)

    def on_close(self) -> None:
        log.info("RFCOMM: DLC closed")
        self.server.closed()
        self.dlc = None

    def write(self, data: bytes) -> None:
        if self.dlc is not None:
            self.dlc.write(data)

    def maybe_drop(self, count: int) -> bool:
        """--drop-at: the link is lost once that many bytes came"""
        if self.opts.drop_at is None or self.dropped or count < self.opts.drop_at:
            return False
        log.info("link: lost after %d bytes (as out of range)", count)
        self.dropped = True
        self.ctrl.lose_links()
        return True


class SimReceiver:
    """With receiver_sim: the second simulator on controller B, its offers
    answered files=yes or no, powering off drop_at bytes into a file"""

    def __init__(self, opts: OppReceiveOptions, sim: Path, link: LocalLink,
                 tally: Tally) -> None:
        self.opts = opts
        self.sim = sim
        self.out = opts.out / "receiver"
        self.out.mkdir(parents=True, exist_ok=True)
        self.server = StackHciServer(link, StackSettings(opts.receiver_address,
                                                         acl_rate=opts.stack.acl_rate),
                                     tally, self.out / "hci-stack.btsnoop")
        self.downloads = sim / "simdisk" / "Downloads"
        self.proc: subprocess.Popen[bytes] | None = None

    def place(self, target: str, path: str) -> Path:
        """Where it saves the file at PATH (TARGET sent): Downloads, or with
        save_to sender the sender's folder; below, the folders it came in"""
        folder, origin = sent_folders(target, path)
        base = (self.sim / "simdisk" / origin.lstrip("/") if self.opts.save_to == "sender"
                else self.downloads)
        return base / folder if folder else base

    def saved(self, name: str, where: Path | None = None) -> list[Path]:
        """NAME in WHERE (Downloads), and the copies the apps saved as
        NAME (N).EXT"""
        where = where or self.downloads
        stem, ext = Path(name).stem, Path(name).suffix
        copy = re.compile(re.escape(stem) + r"( \(\d+\))?" + re.escape(ext))
        if not where.is_dir():
            return []
        return [p for p in where.iterdir() if copy.fullmatch(p.name)]

    async def start(self, host: str | None, port: int) -> None:
        """Its controller's server on PORT, then the simulator, up once it
        is discoverable"""
        await self.server.start(host, port)
        words = ["on=1", f"discoverable={int(self.opts.timeout)}",
                 f"files={self.opts.answer}", "autoaccept=off", f"saveto={self.opts.save_to}"]
        if self.opts.drop_at is not None:
            words.append(f"shutdown={self.opts.drop_at}")
        self.proc = launch_sim(self.sim, self.out, f"{host or '127.0.0.1'}:{port}",
                               self.server.port, " ".join(words))
        deadline = time.monotonic() + self.opts.timeout
        while "bt-test: discoverable" not in self.log():
            if self.proc.poll() is not None or time.monotonic() > deadline:
                raise RuntimeError("the receiving simulator did not become discoverable")
            await asyncio.sleep(POLL_S)

    def log(self) -> str:
        path = self.out / "sim.log"
        return path.read_text(errors="replace") if path.is_file() else ""

    def offers(self) -> dict[str, tuple[str, int]]:
        """Each file offered to it, by name: its last state and bytes in"""
        names: dict[str, str] = {}
        last: dict[str, tuple[str, int]] = {}
        for fid, state, done, name in FILE_LINE.findall(self.log()):
            if name.strip():
                names.setdefault(fid, name.strip())
            last[fid] = (state, int(done))
        return {names[i]: v for i, v in last.items() if i in names}

    def stop(self) -> None:
        if self.proc is not None:
            stop_sim(self.proc)
        self.server.close()


def judge_sim(opts: OppReceiveOptions, sources: list[Source], rx: SimReceiver,
              push: PushLog, target: str) -> Verdict:
    """What the receiving simulator saved (where TARGET's files belong)
    and saw of each file, and the sender's results, against what the run
    asked for"""
    v = Verdict(reasons=result_faults(opts, len(sources), push))
    offers = rx.offers()
    for s in sources:
        data = s.path.read_bytes()
        state, done = offers.get(s.name, ("never offered", 0))
        saved = rx.saved(s.name, rx.place(target, s.sim_path))
        line = f"{s.name}: {len(data)} bytes, {state} ({done} in), saved {len(saved)}"
        fault = None
        if not whole_wanted(opts):
            fault = "saved, though not sent whole" if saved else None
        elif len(saved) != 1:
            fault = f"saved {len(saved)} times, not once"
        elif (kept := saved[0].read_bytes()) != data:
            fault = "differs: " + "; ".join(damage(data, kept))
        else:
            line += ": whole"
        v.lines.append(line)
        if fault:
            v.reasons.append(f"{s.name}: {fault}")
    return v


class Run:
    """The computer (or receiving simulator), the files and the
    simulator's send of one run"""

    def __init__(self, opts: OppReceiveOptions, tally: Tally) -> None:
        self.opts = opts
        self.tally = tally
        link = LocalLink()
        self.pc = None if opts.receiver_sim else Pc(opts, link, tally)
        self.rx = (SimReceiver(opts, opts.receiver_sim, link, tally)
                   if opts.receiver_sim else None)
        self.server = StackHciServer(link, opts.stack, tally, opts.out / "hci-stack.btsnoop")
        self.dir = opts.sim / "simdisk" / SIM_DIR
        made = [make_file(opts.out, size, opts.pattern) for size in opts.make]
        self.sources = [Source(p, f"/{SIM_DIR}/{SUBDIRS[i % len(SUBDIRS)] if opts.folder else ''}"
                                  f"{p.name}") for i, p in enumerate(made)]
        self.target = f"/{SIM_DIR}" if opts.folder else self.sources[0].sim_path
        self.push = PushLog()

    def stage(self) -> None:
        """The files into a folder of their own in simdisk, nothing else
        there (with folder, an empty folder too); none of them in the
        receiving simulator's Downloads"""
        shutil.rmtree(self.dir, ignore_errors=True)
        self.dir.mkdir(parents=True)
        if self.opts.folder:
            (self.dir / EMPTY_DIR).mkdir()
        for s in self.sources:
            dest = self.dir / s.sim_path.removeprefix(f"/{SIM_DIR}/")
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(s.path, dest)
        self.clear_received()

    def clear_received(self) -> None:
        if self.rx is not None:
            for s in self.sources:
                for p in self.rx.saved(s.name, self.rx.place(self.target, s.sim_path)):
                    p.unlink()

    def test_words(self) -> str:
        words = ["on=2", f"send={self.opts.receiver_address}>{self.target}"]
        if self.opts.cancel_at is not None:
            words.append(f"sendcancel={self.opts.cancel_at}")
        if self.opts.squeeze:
            words.append(f"squeeze={self.opts.squeeze}")
        return " ".join(words)

    async def work(self, sim_log: Path, alive: Callable[[], bool]) -> str | None:
        """Waits for the simulator's send to end; a failure, or None"""
        ended = f"bt-test: send {self.target} ended"
        deadline = time.monotonic() + self.opts.timeout
        while time.monotonic() < deadline:
            text = sim_log.read_text(errors="replace") if sim_log.is_file() else ""
            if ended in text:
                return None
            if not alive():
                return "the simulator exited"
            await asyncio.sleep(POLL_S)
        return f"the send did not end in {self.opts.timeout:.0f} s"

    def report(self, failure: str | None) -> bool:
        def out(s: str) -> None:
            log.info("%s", s)
        out("=" * 24 + " bt-peer oppreceive report " + "=" * 24)
        sim_log = self.opts.out / "sim.log"
        text = sim_log.read_text(errors="replace") if sim_log.is_file() else ""
        self.push = parse_push(text)
        if f"bt-test: send {self.target} started" not in text and failure is None:
            failure = "the simulator never started the send"
        if self.rx is not None:
            v = judge_sim(self.opts, self.sources, self.rx, self.push, self.target)
        else:
            assert self.pc is not None
            v = judge(self.opts, self.sources, self.pc.server, self.push, self.target)
        reasons = ([failure] if failure else []) + v.reasons
        if self.tally.violations_line():
            reasons.append("HCI/L2CAP violations " + self.tally.violations_line())
        out(f"simulator: states {' '.join(self.push.states) or '-'}; results "
            f"{' '.join(self.push.results) or '-'}; last {self.push.state} {self.push.result}")
        tail = self.computer_report(out) if self.pc is not None else "  (simulator to simulator)"
        for line in v.lines:
            out(line)
        (self.opts.out / "files.txt").write_text("\n".join(v.lines) + "\n")
        out("controller patches exercised: " + self.tally.patches_line())
        if not self.opts.keep:
            shutil.rmtree(self.dir, ignore_errors=True)
            self.clear_received()
        whole = sum(line.endswith(": whole") for line in v.lines)
        out(f"RESULT: {'FAIL' if reasons else 'PASS'}  files {len(self.sources)}  complete "
            f"{whole}{tail}" + (f"  [{'; '.join(reasons)}]" if reasons else ""))
        return not reasons

    def computer_report(self, out: Callable[[str], None]) -> str:
        """The computer's requests, the files it kept into OUT/received;
        the RESULT line's packet size and throughput"""
        assert self.pc is not None
        s = self.pc.server
        out(f"computer: {s.connects} Connect, {s.aborts} Abort, {s.disconnects} Disconnect; "
            f"largest request {s.largest} of {self.opts.max_packet} bytes")
        received = self.opts.out / "received"
        received.mkdir(exist_ok=True)
        for f in s.files:
            if f.outcome == "complete" and f.name:
                (received / Path(f.name).name).write_bytes(bytes(f.body))
        whole = [f for f in s.files if f.outcome == "complete"]
        total = sum(len(f.body) for f in whole)
        secs = sum(f.t1 - f.t0 for f in whole)
        return (f"  largest packet {s.largest} B  throughput "
                + (f"{total / 1024 / secs:.1f} KiB/s" if total and secs else "-"))


async def run(opts: OppReceiveOptions) -> int:
    loop = asyncio.get_running_loop()
    stop = asyncio.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    tally = Tally()
    r = Run(opts, tally)
    r.stage()
    host, port = split_hci(opts.hci)
    failure: str | None = None
    sim: subprocess.Popen[bytes] | None = None
    work = stopped = None
    try:
        if r.rx is not None:
            await r.rx.start(host, port + 1)
        else:
            assert r.pc is not None
            await r.pc.device.power_on()
            await r.pc.device.set_discoverable(True)
            await r.pc.device.set_connectable(True)
        await r.server.start(host, port)
        log.info("peer ready: stack HCI on %s:%d, %s %s, %d file(s), %d bytes, sending %s",
                 host or "*", r.server.port, "receiving simulator" if r.rx else "computer",
                 opts.receiver_address, len(r.sources),
                 sum(s.path.stat().st_size for s in r.sources), r.target)
        sim = launch_sim(opts.sim, opts.out, opts.hci, r.server.port, r.test_words())
        proc = sim
        work = asyncio.ensure_future(r.work(opts.out / "sim.log",
                                            lambda: proc.poll() is None))
        stopped = asyncio.ensure_future(stop.wait())
        await asyncio.wait([work, stopped], return_when=asyncio.FIRST_COMPLETED)
        failure = "stopped by a signal" if stop.is_set() else work.result()
    except Exception as error:      # a Bumble or protocol error ends the run as a FAIL
        failure = why(error)
    finally:
        for task in (work, stopped):
            if task is not None:
                task.cancel()
        if sim is not None:
            stop_sim(sim)
        r.server.close()
        if r.rx is not None:
            r.rx.stop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.remove_signal_handler(sig)
    return 0 if r.report(failure) else 1


def main(opts: OppReceiveOptions) -> int:
    opts.out.mkdir(parents=True, exist_ok=True)
    if opts.forget:
        sims = [opts.sim] + ([opts.receiver_sim] if opts.receiver_sim else [])
        for keys in [opts.out / "keys.json", *(s / "simdisk/.rockbox/bluetooth.dat"
                                               for s in sims)]:
            keys.unlink(missing_ok=True)
    with peer_logging(opts.out / "peer.log", opts.verbose, opts.trace):
        return asyncio.run(run(opts))
