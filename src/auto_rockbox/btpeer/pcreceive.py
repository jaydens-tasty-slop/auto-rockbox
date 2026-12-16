"""bt-peer pcreceive: this PC's adapter takes files sent to it by object
push (OBEX), as a computer's "receive files" does, through BlueZ with no
obexd. The system's Python runs bluez_opp.py, which registers an Object
Push profile on a fixed RFCOMM channel (BlueZ adds its SDP record; no
authentication or authorization asked, never connecting out) and hands
over the socket of each connection BlueZ makes; an OBEX server
(obex.ObexServer) runs on it here: Connect (with a ConnectionID that every
request must then carry), Put (Name, Length, Body, End-of-Body), Abort,
Disconnect. The Policy answers each file: taken, refused (Forbidden to its
first packet), or refused once N bytes of it came.

Complete files go into OUT/received under their names (" (n)" before the
extension when one is taken). Each file's line gives its name, size,
outcome, ms (first packet to last), KiB/s and SHA-256.

While it runs it holds the adapter's use lock shared (btpeer.RADIO_USE),
as every run with links through BlueZ does: no Bumble peer may borrow the
adapter meanwhile, and it does not start while one has it.

The profile goes when the run does, however it ends: the helper
unregisters once its socket to arb closes, on SIGINT or SIGTERM (a Ctrl-C
reaches both), and BlueZ drops it with the helper's D-Bus connection.

Exit 0: PASS (every request well formed). Outputs in OUT: peer.log,
bluez.log (the helper's errors), received/, files.txt.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import os
import signal
import socket
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from types import TracebackType

from ..lock import SharedLock
from . import RADIO_USE
from .logs import log, peer_logging, why
from .obex import ObexServer, Received, free_name, stored_name
from .options import PcReceiveOptions

SYSTEM_PYTHON = "/usr/bin/python3"      # has dbus-python and PyGObject; arb's has neither
HELPER = Path(__file__).with_name("bluez_opp.py")
CONNECTION_ID = 1               # given in the Connect response
START_S = 15.0                  # for the profile to be registered
STOP_S = 5.0                    # for the helper to unregister and exit
SETTLE_S = 5.0                  # for a connection to close after its sender is done
RECV = 65536
MESSAGE = 1024                  # the longest helper message


class ReceiverError(Exception):
    """The profile could not be registered, or the helper went"""


@dataclass
class Policy:
    """How the PC answers each file"""

    answer: str = "yes"             # yes: taken; no: Forbidden to its first packet
    refuse_at: int | None = None    # Forbidden once this many bytes of it came


@dataclass
class Adapter:
    path: str                       # BlueZ's object, /org/bluez/hci0
    address: str
    powered: bool


@dataclass
class Link:
    """One connection BlueZ handed over, and the OBEX server on it"""

    device: str                     # the sender's BD_ADDR
    server: ObexServer
    sock: socket.socket
    open: bool = True
    saved: dict[int, Path] = field(default_factory=dict)    # index in server.files: where


def device_address(path: str) -> str:
    """The BD_ADDR in a BlueZ device object path (.../dev_AA_BB_CC_DD_EE_FF)"""
    return path.rsplit("/", 1)[-1].removeprefix("dev_").replace("_", ":")


def file_line(f: Received) -> str:
    """NAME: what came of it, its size, ms, KiB/s and SHA-256 when whole"""
    ms = (f.t1 - f.t0) * 1000 if f.t1 else 0.0
    if f.outcome == "complete":
        return (f"{f.name}: {len(f.body)} bytes, complete, {ms:.0f} ms, {f.kbps:.1f} KiB/s, "
                f"sha256 {hashlib.sha256(f.body).hexdigest()}")
    return f"{f.name}: {f.outcome} after {len(f.body)} of {f.length} bytes, {ms:.0f} ms"


class Receiver:
    """The helper (SYSTEM_PYTHON running HELPER, given the link's fd and
    CHANNEL), the connections it hands over and the files put on them.
    POLICY may change between connections: each takes the one in force when
    it came."""

    def __init__(self, out: Path, channel: int, policy: Policy | None = None) -> None:
        self.out = out
        self.received = out / "received"
        self.channel = channel
        self.policy = policy or Policy()
        self.adapters: list[Adapter] = []
        self.links: list[Link] = []
        self.failure: str | None = None
        self.ready = asyncio.Event()
        self.gone = False
        self.link: socket.socket | None = None
        self.proc: subprocess.Popen[bytes] | None = None
        self.tasks: set[asyncio.Task[None]] = set()
        self.use = SharedLock(RADIO_USE)

    async def __aenter__(self) -> Receiver:
        try:
            await self.start()
        except BaseException:
            await self.stop()
            raise
        return self

    async def __aexit__(self, kind: type[BaseException] | None, error: BaseException | None,
                        tb: TracebackType | None) -> None:
        await self.stop()

    async def start(self) -> None:
        """The adapter's use lock, then the helper until its profile is
        registered"""
        if not self.use.take(exclusive=False):
            raise ReceiverError("this PC's adapter is lent to a Bumble peer (a torture's bt-* "
                                "step, or a bt-peer command)")
        self.out.mkdir(parents=True, exist_ok=True)
        ours, theirs = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        self.link = ours
        with theirs, (self.out / "bluez.log").open("wb") as errors:
            self.proc = subprocess.Popen(
                [SYSTEM_PYTHON, "-I", str(HELPER), str(theirs.fileno()), str(self.channel)],
                pass_fds=[theirs.fileno()], stdin=subprocess.DEVNULL, stderr=errors)
        ours.setblocking(False)
        asyncio.get_running_loop().add_reader(ours.fileno(), self.on_message)
        try:
            await asyncio.wait_for(self.ready.wait(), START_S)
        except TimeoutError:
            self.failure = f"no profile registered in {START_S:.0f} s"
        if self.failure:
            raise ReceiverError(f"Object Push profile: {self.failure}")
        log.info("Object Push profile registered: RFCOMM channel %d", self.channel)

    async def stop(self) -> None:
        """Connections closed (their files saved), then the helper told to
        go (its link closed) and waited for: it unregisters the profile"""
        for task in list(self.tasks):
            task.cancel()
        for task in list(self.tasks):
            with contextlib.suppress(asyncio.CancelledError):
                await task
        if self.link is not None:
            with contextlib.suppress(ValueError):
                asyncio.get_running_loop().remove_reader(self.link.fileno())
            self.link.close()
            self.link = None
        if self.proc is not None:
            proc, self.proc = self.proc, None
            try:
                await asyncio.to_thread(proc.wait, STOP_S)
            except subprocess.TimeoutExpired:
                log.warning("the BlueZ helper did not exit; terminating it")
                proc.terminate()
                try:
                    await asyncio.to_thread(proc.wait, STOP_S)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    await asyncio.to_thread(proc.wait)
        self.use.release()

    def on_message(self) -> None:
        """A message from the helper (the reader callback)"""
        assert self.link is not None
        try:
            data, fds, _flags, _addr = socket.recv_fds(self.link, MESSAGE, 4)
        except BlockingIOError:
            return
        except OSError as error:
            data, fds = b"", []
            log.warning("BlueZ helper link: %s", why(error))
        if not data:
            asyncio.get_running_loop().remove_reader(self.link.fileno())
            self.gone = True
            if not self.ready.is_set():
                self.failure = self.failure or "the helper exited (see bluez.log)"
                self.ready.set()
            else:
                log.warning("the BlueZ helper went: no more connections")
            return
        self.message(data.decode(errors="replace"), fds)

    def message(self, text: str, fds: list[int]) -> None:
        kind, _, rest = text.partition(" ")
        if kind == "connection" and fds:
            self.connect(rest, fds[0])
            fds = fds[1:]
        elif kind == "adapter":
            path, address, powered = rest.split()
            self.adapters.append(Adapter(path, address, powered == "1"))
        elif kind == "registered":
            self.ready.set()
        elif kind == "error":
            self.failure = rest
            self.ready.set()
        elif kind == "disconnect":
            log.info("BlueZ asks the connections from %s to end", device_address(rest))
            for link in self.links:
                if link.open and link.device == device_address(rest):
                    with contextlib.suppress(OSError):
                        link.sock.shutdown(socket.SHUT_RDWR)
        else:
            log.info("BlueZ: %s", text)
        for fd in fds:
            os.close(fd)

    def connect(self, device_path: str, fd: int) -> None:
        """A connection: the OBEX server on its socket, answering as the
        policy says now"""
        sock = socket.socket(fileno=fd)
        sock.setblocking(False)

        def respond(data: bytes) -> None:
            try:
                sock.send(data)         # a response: a few bytes into an empty buffer
            except OSError as error:
                log.warning("OBEX: response not sent: %s", why(error))
        p = self.policy
        link = Link(device_address(device_path),
                    ObexServer(respond, answer=p.answer, connection_id=CONNECTION_ID,
                               refuse_at=p.refuse_at), sock)
        self.links.append(link)
        log.info("connection %d from %s (answer %s%s)", len(self.links), link.device, p.answer,
                 "" if p.refuse_at is None else f", refused at {p.refuse_at} bytes")
        task = asyncio.ensure_future(self.serve(link))
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    async def serve(self, link: Link) -> None:
        loop = asyncio.get_running_loop()
        try:
            while data := await loop.sock_recv(link.sock, RECV):
                link.server.on_data(data)
        except OSError as error:
            log.info("connection from %s: %s", link.device, why(error))
        finally:
            link.sock.close()
            link.server.closed()
            link.open = False
            self.save(link)
            log.info("connection from %s closed", link.device)
            for f in link.server.files:
                log.info("  %s", file_line(f))

    def save(self, link: Link) -> None:
        """LINK's complete files into OUT/received"""
        for i, f in enumerate(link.server.files):
            if f.outcome != "complete" or i in link.saved:
                continue
            self.received.mkdir(parents=True, exist_ok=True)
            taken = {p.name for p in self.received.iterdir()}
            path = self.received / free_name(stored_name(f.name) or "unnamed", taken)
            path.write_bytes(bytes(f.body))
            link.saved[i] = path

    def address(self) -> str:
        """The adapter's address, if BlueZ has one powered adapter"""
        powered = [a.address for a in self.adapters if a.powered]
        if len(powered) != 1:
            raise ReceiverError(f"{len(powered)} powered adapters ("
                                f"{' '.join(powered) or 'none'}): say which (--to)")
        return powered[0]

    def file_bytes(self, first: int = 0) -> int:
        """The bytes in so far of a file still coming (links from FIRST on)"""
        return max((len(c.body) for link in self.links[first:]
                    if (c := link.server.current) is not None), default=0)

    async def settle(self, first: int = 0) -> bool:
        """Until the connections from FIRST on are closed (SETTLE_S at most)"""
        deadline = time.monotonic() + SETTLE_S
        while any(link.open for link in self.links[first:]):
            if time.monotonic() > deadline:
                return False
            await asyncio.sleep(0.05)
        return True


async def run(opts: PcReceiveOptions) -> int:
    loop = asyncio.get_running_loop()
    stop = asyncio.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    rx = Receiver(opts.out, opts.channel, Policy(opts.answer, opts.refuse_at))
    failure = None
    try:
        async with rx:
            for a in rx.adapters:
                log.info("adapter %s%s", a.address, "" if a.powered else " (powered off)")
            log.info("ready: send files to this PC; %s",
                     f"for {opts.seconds:.0f} s" if opts.seconds else "Ctrl-C ends")
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), opts.seconds or None)
            await rx.settle()
    except ReceiverError as error:
        failure = str(error)
    finally:
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.remove_signal_handler(sig)
    return 0 if report(opts.out, rx, failure) else 1


def report(out: Path, rx: Receiver, failure: str | None) -> bool:
    """Each file's line into OUT/files.txt and the log, then the RESULT"""
    lines = [f"{link.device}: {file_line(f)}" + (f" -> received/{link.saved[i].name}"
                                                 if i in link.saved else "")
             for link in rx.links for i, f in enumerate(link.server.files)]
    (out / "files.txt").write_text("".join(f"{line}\n" for line in lines))
    for line in lines:
        log.info("%s", line)
    reasons = ([failure] if failure else []) + [
        f"{link.device}: {fault}" for link in rx.links for fault in link.server.faults]
    whole = [f for link in rx.links for f in link.server.files if f.outcome == "complete"]
    total = sum(len(f.body) for f in whole)
    secs = sum(f.t1 - f.t0 for f in whole)
    log.info("RESULT: %s  connections %d  files %d  complete %d  throughput %s%s",
             "FAIL" if reasons else "PASS", len(rx.links), len(lines), len(whole),
             f"{total / 1024 / secs:.1f} KiB/s" if total and secs else "-",
             f"  [{'; '.join(reasons)}]" if reasons else "")
    return not reasons


def main(opts: PcReceiveOptions) -> int:
    opts.out.mkdir(parents=True, exist_ok=True)
    with peer_logging(opts.out / "peer.log", opts.verbose):
        return asyncio.run(run(opts))
