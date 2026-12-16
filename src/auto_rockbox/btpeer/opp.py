"""bt-peer oppsend: a phone sending files to the stack's object push server
(OBEX over RFCOMM), as "send via Bluetooth" does. Controller A is served
to the simulator, started here, as H4 over TCP; the phone runs on another
controller of the same LocalLink. The simulator turns Bluetooth on and
makes the stack discoverable; the phone finds it by inquiry, pages it,
pairs (Just Works), looks up the Object Push channel over SDP, opens it
and connects OBEX, then puts each file in packets as large as the server
takes and disconnects.

The simulator answers each offer's screen (files=yes or no; none leaves it
to time out) and may cancel a file once N bytes are in (cancel=N); the
phone may abort one itself (abort_at). What arrives in simdisk/Downloads
is checked against what was sent: each accepted file whole (SHA-256)
under the name the apps give it (" (1)" and so on when the name is
taken), nothing left of the others. The files the run made there are
deleted afterwards (keep: left).

With sink, the virtual sink (sink.py) first streams a 1 kHz tone from the
simulator, and the files go beside the stream: the stack is linked to the
sink, so the phone can only page it while it is discoverable. The stream
is judged as a sink run's after its lead (multipoint: audio first).

Exit 0: PASS. Outputs in OUT: peer.log, sim.log, hci-stack.btsnoop,
keys.json (the phone's), files.txt (one line per file); with sink also
stream.sbc, stream.wav, sink/keys.json.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import random
import re
import signal
import time
from dataclasses import dataclass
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
from .options import OppOptions, SinkOptions, split_hci
from .profiles import authenticate, classic_device, just_works
from .sink import Sink, decode
from .sinkhid import ensure_tone

PHONE_NAME = "Bumble Phone"
PHONE_COD = 0x5A020C            # object transfer, telephony...; phone, smartphone

# OBEX (IrOBEX 1.5): opcodes (final bit set), response codes, headers
OP_CONNECT, OP_DISCONNECT, OP_PUT, OP_PUT_FINAL, OP_ABORT = 0x80, 0x81, 0x02, 0x82, 0xFF
CONTINUE, SUCCESS, FORBIDDEN = 0x90, 0xA0, 0xC3
HI_NAME, HI_LENGTH, HI_BODY, HI_END_OF_BODY = 0x01, 0xC3, 0x48, 0x49
RESPONSES = {CONTINUE: "Continue", SUCCESS: "Success", 0xC0: "Bad Request",
             FORBIDDEN: "Forbidden", 0xC6: "Not Acceptable", 0xD0: "Internal Server Error",
             0xD1: "Not Implemented", 0xD3: "Service Unavailable",
             0xE0: "Database Full"}
OBEX_VERSION = 0x10
OUR_MAX = 0xFFFF                # the largest packet the phone takes
PKT_HDR = 3                     # opcode, length
FIELDS = 4                      # Connect: version, flags, maximum packet length

INQUIRY_S = 3.0                 # each inquiry the phone makes to find the stack
ANSWER_S = 60.0                 # an offer's answer: the user's (BlueZ waits as long)
RESPONSE_S = 10.0
SECURE_S = 10.0                 # for the stack to secure a link it made
LEAD_S = 3.0                    # the stream's start that is not judged
FLOWING_S = 1.0                 # media arrived this recently: the stream flows
AFTER_S = 3.0                   # stream kept after the files, then judged
UNSAFE = re.compile(r'[\x00-\x1f\x7f/\\:*?"<>|]')


def obex_packet(op: int, payload: bytes) -> bytes:
    return bytes([op]) + (PKT_HDR + len(payload)).to_bytes(2, "big") + payload


def text_header(hi: int, text: str) -> bytes:
    value = text.encode("utf-16-be") + b"\0\0"
    return bytes([hi]) + (3 + len(value)).to_bytes(2, "big") + value


def bytes_header(hi: int, value: bytes) -> bytes:
    return bytes([hi]) + (3 + len(value)).to_bytes(2, "big") + value


def response_name(code: int | None) -> str:
    if code is None:
        return "no answer"
    return f"0x{code:02X} {RESPONSES.get(code, '?')}"


def stored_name(name: str) -> str:
    """The file name the stack makes of NAME (obex.c): characters a file
    name cannot hold as "_", no leading dot (names under 128 bytes)"""
    safe = UNSAFE.sub("_", name)
    return "_" + safe[1:] if safe.startswith(".") else safe


def free_name(name: str, taken: set[str]) -> str:
    """The name the apps give a file in Downloads (bluetooth_transfer.c):
    NAME, else " (n)" before its extension"""
    dot = name.rfind(".")
    base, ext = (name[:dot], name[dot:]) if dot > 0 else (name, "")
    n = 0
    candidate = name
    while candidate.lower() in {t.lower() for t in taken}:    # FAT: case blind
        n += 1
        candidate = f"{base} ({n}){ext}"
    return candidate


def make_file(out: Path, size: int) -> Path:
    """A file of SIZE random bytes in OUT (the same bytes each run)"""
    path = out / f"random-{size}.bin"
    if not path.exists() or path.stat().st_size != size:
        path.write_bytes(random.Random(size).randbytes(size))
    return path


@dataclass
class Sent:
    """One file put, and what came of it"""

    path: Path
    name: str                   # as sent
    size: int
    sha256: str
    code: int | None = None     # the final response
    bytes_sent: int = 0
    first: int = 0              # ...of them in the offer's packet
    seconds: float = 0.0        # from the offer's answer to the end
    saved_as: str | None = None     # its name in Downloads, if it should be there
    result: str = ""

    @property
    def after_answer(self) -> int:
        return self.bytes_sent - self.first

    @property
    def kbps(self) -> float:
        return self.after_answer / 1024 / self.seconds if self.seconds else 0.0


class ObexClient:
    """OBEX over an RFCOMM DLC, one request at a time"""

    def __init__(self, dlc: rfcomm.DLC) -> None:
        self.dlc = dlc
        self.rx = bytearray()
        self.responses: asyncio.Queue[bytes] = asyncio.Queue()
        self.max = 255                  # the server's largest packet, after Connect
        dlc.sink = self.on_data

    def on_data(self, data: bytes) -> None:
        self.rx += data
        while len(self.rx) >= PKT_HDR:
            n = int.from_bytes(self.rx[1:3], "big")
            if n < PKT_HDR:
                log.warning("OBEX: response with length %d dropped", n)
                self.rx.clear()
                return
            if len(self.rx) < n:
                return
            self.responses.put_nowait(bytes(self.rx[:n]))
            del self.rx[:n]

    async def request(self, packet: bytes, timeout: float = RESPONSE_S) -> bytes:
        self.dlc.write(packet)
        return await asyncio.wait_for(self.responses.get(), timeout)

    async def connect(self) -> int:
        rsp = await self.request(obex_packet(
            OP_CONNECT, bytes([OBEX_VERSION, 0]) + OUR_MAX.to_bytes(2, "big")))
        if len(rsp) >= PKT_HDR + FIELDS:
            self.max = min(int.from_bytes(rsp[5:7], "big"), OUR_MAX)
        log.info("OBEX: Connect: %s, server packets up to %d", response_name(rsp[0]),
                 self.max)
        return rsp[0]

    async def disconnect(self) -> int:
        rsp = await self.request(obex_packet(OP_DISCONNECT, b""))
        log.info("OBEX: Disconnect: %s", response_name(rsp[0]))
        return rsp[0]

    async def put(self, name: str, data: bytes, abort_at: int | None, f: Sent) -> None:
        """Puts DATA as NAME: the first packet with Name, Length and as much
        body as fits, then Body packets, End-of-Body in the last; with
        ABORT_AT, an Abort once that many bytes went. F gets the final
        response (to the last packet, the one that refused, or the Abort),
        the bytes sent and the time from the offer's answer to the end."""
        sent = 0
        first = True
        t0 = time.monotonic()
        while True:
            if abort_at is not None and not first and sent >= abort_at:
                rsp = await self.request(obex_packet(OP_ABORT, b""))
                log.info("OBEX: Abort after %d bytes: %s", sent, response_name(rsp[0]))
                f.code, f.bytes_sent, f.seconds = rsp[0], sent, time.monotonic() - t0
                return
            headers = (text_header(HI_NAME, name)
                       + bytes([HI_LENGTH]) + len(data).to_bytes(4, "big")) if first else b""
            room = self.max - PKT_HDR - len(headers) - 3
            chunk = data[sent:sent + room]
            last = sent + len(chunk) >= len(data)
            packet = obex_packet(OP_PUT_FINAL if last else OP_PUT, headers + bytes_header(
                HI_END_OF_BODY if last else HI_BODY, chunk))
            rsp = await self.request(packet, ANSWER_S if first else RESPONSE_S)
            sent += len(chunk)
            if first:
                log.info("OBEX: offer of %s answered: %s", name, response_name(rsp[0]))
                t0 = time.monotonic()
                f.first = sent
            first = False
            if last or rsp[0] != CONTINUE:
                f.code, f.bytes_sent, f.seconds = rsp[0], sent, time.monotonic() - t0
                return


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
        """Connects and puts FILES; a failure on the way, or None"""
        if not await self.find_stack():
            return "the stack was not discoverable"
        conn = await self.connect()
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
        obex = ObexClient(dlc)
        if (code := await obex.connect()) != SUCCESS:
            return f"OBEX Connect answered {response_name(code)}"
        for f in files:
            await obex.put(f.name, f.path.read_bytes(), self.opts.abort_at, f)
            log.info("put %s: %s, %d of %d bytes, %.2f s after the answer (%.1f KiB/s)",
                     f.name, response_name(f.code), f.bytes_sent, f.size, f.seconds, f.kbps)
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
    want = FORBIDDEN if refused else SUCCESS
    whole = not refused and opts.abort_at is None
    for f in files:
        if whole:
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
                f.result = f"FAIL: {f.saved_as} differs ({path.stat().st_size} bytes)"
            else:
                f.result = f"ok: {f.saved_as} whole"
        if f.result.startswith("FAIL"):
            reasons.append(f"{f.name}: {f.result[6:]}")
    now = {p.name for p in downloads.iterdir()} if downloads.is_dir() else set()
    extra = now - before - {f.saved_as for f in files if f.saved_as}
    if extra:
        reasons.append("left in Downloads: " + ", ".join(sorted(extra)))
    return reasons


class Stream:
    """With sink: the sink streaming a tone beside the files"""

    def __init__(self, opts: OppOptions, link: LocalLink, tally: Tally) -> None:
        self.recorder = Recorder(opts.out / "stream.sbc")
        self.sink = Sink(SinkOptions(out=opts.out / "sink", sink_address=opts.sink_address,
                                     seconds=0, expect_freq=opts.expect_freq),
                         link, self.recorder, tally)

    def flowing(self) -> bool:
        p = self.recorder.packets
        return bool(p) and time.monotonic() - p[-1].arrival < FLOWING_S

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
        if o.cancel_at is not None:
            words.append(f"cancel={o.cancel_at}")
        if self.stream:
            words = ["scan", f"connect={o.sink_address}",
                     f"play={ensure_tone(o.sim, o.expect_freq)}", *words]
        return " ".join(["on=2", *words])

    async def work(self) -> str | None:
        """The stream first (with sink), then the files; a failure, or None"""
        if self.stream and not await self.stream.wait_flowing(self.opts.timeout):
            return "the sink's stream did not start"
        failure = await self.phone.send(self.files)
        if self.stream and failure is None:
            await asyncio.sleep(AFTER_S)
            if not self.stream.flowing():
                failure = "the sink's stream stopped"
        return failure

    def report(self, failure: str | None) -> bool:
        def out(s: str) -> None:
            log.info("%s", s)
        out("=" * 25 + " bt-peer oppsend report " + "=" * 25)
        reasons = [failure] if failure else []
        reasons += check(self.opts, self.files, self.before, self.downloads)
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
            + (f"{total / 1024 / secs:.1f} KiB/s" if secs else "-")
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
    opts.files = opts.files + [make_file(opts.out, size) for size in opts.make]
    if opts.forget:
        for keys in (opts.out / "keys.json", opts.out / "sink/keys.json",
                     opts.sim / "simdisk/.rockbox/bluetooth.dat"):
            keys.unlink(missing_ok=True)
    with peer_logging(opts.out / "peer.log", opts.verbose, opts.trace):
        return asyncio.run(run(opts))
