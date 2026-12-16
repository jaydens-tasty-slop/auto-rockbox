"""bt-peer oppsend on a player: this PC sends files to the player's object
push server through BlueZ's RFCOMM socket (no obexd, no Bumble: the
adapter stays BlueZ's, already paired with the player). It connects OBEX
and puts each file in packets as large as the player takes, then
disconnects. Each offer is answered on the player through its dev shell,
`keys S` (Yes) or `keys L` (No), PRESS_FIRST_S after the offer and again
every PRESS_AGAIN_S until the answer comes (a press can come before the
screen does); a press under way when the answer comes ends before the next
file is offered, so that it cannot answer that one. With answer none no
key is pressed: each offer must time out to No.

The socket comes from libc (socket(2), connect(2)), then is wrapped by
Python: the Python arb runs on (uv's builds) may have no AF_BLUETOOTH.

Each file's line gives its final response, its KiB/s (from the offer's
answer to the end) and its SHA-256. With a card (the player booted as USB
storage afterwards), each file that should have arrived is looked for in
/Downloads under the name the apps give it (" (n)" when taken: any of
them may be this run's) and must hash the same; it is then deleted (keep:
left). Without one, compare the hashes by hand.

Exit 0: PASS. Outputs in OUT: peer.log, files.txt.
"""

from __future__ import annotations

import asyncio
import contextlib
import ctypes
import errno
import hashlib
import os
import socket
import time
from collections.abc import Callable
from contextlib import AbstractContextManager
from pathlib import Path

from ..shell import Reply
from .logs import log, peer_logging, why
from .obex import (
    FORBIDDEN,
    SUCCESS,
    ObexClient,
    Sent,
    damage_note,
    make_file,
    response_name,
    stored_name,
)
from .options import OppAirOptions

CONNECT_S = 30.0                # RFCOMM channel up (paging, security)
PRESS_FIRST_S = 2.0             # the offer's screen is up by then
PRESS_AGAIN_S = 3.0
PRESS_POLL_S = 0.05             # for the answer, between presses
KEYS = {"yes": "S", "no": "L"}  # dev shell key script letters (devlog.h)
COPIES_MAX = 99                 # "name (99).ext": the last name the apps try

AF_BLUETOOTH = 31               # linux/socket.h
BTPROTO_RFCOMM = 3              # bluetooth/bluetooth.h

CardMount = Callable[[], AbstractContextManager[Path]]
ShellCall = Callable[[str, float], Reply]      # a dev shell command line, its timeout


class SockaddrRc(ctypes.Structure):
    """struct sockaddr_rc (bluetooth/rfcomm.h): the BD_ADDR's least
    significant byte first"""

    _fields_ = (("family", ctypes.c_ushort), ("bdaddr", ctypes.c_ubyte * 6),
                ("channel", ctypes.c_ubyte))


def sockaddr_rc(addr: str, channel: int) -> SockaddrRc:
    """ADDR ("AA:BB:CC:DD:EE:FF") and CHANNEL as connect(2) takes them"""
    octets = bytes.fromhex(addr.replace(":", ""))
    if len(octets) != 6:
        raise ValueError(f"{addr!r}: not a BD_ADDR")
    return SockaddrRc(AF_BLUETOOTH, (ctypes.c_ubyte * 6)(*reversed(octets)), channel)


async def rfcomm_connect(addr: str, channel: int, timeout: float) -> socket.socket:
    """A non-blocking RFCOMM socket connected to ADDR's CHANNEL"""
    libc = ctypes.CDLL(None, use_errno=True)
    libc.socket.argtypes = (ctypes.c_int, ctypes.c_int, ctypes.c_int)
    libc.connect.argtypes = (ctypes.c_int, ctypes.c_void_p, ctypes.c_uint)
    fd = libc.socket(AF_BLUETOOTH, socket.SOCK_STREAM | socket.SOCK_NONBLOCK
                     | socket.SOCK_CLOEXEC, BTPROTO_RFCOMM)
    if fd < 0:
        err = ctypes.get_errno()
        raise OSError(err, f"RFCOMM socket: {os.strerror(err)}")
    sock = socket.socket(fileno=fd)
    try:
        sock.setblocking(False)
        sa = sockaddr_rc(addr, channel)
        if libc.connect(fd, ctypes.byref(sa), ctypes.sizeof(sa)) < 0:
            if (err := ctypes.get_errno()) != errno.EINPROGRESS:
                raise OSError(err, f"RFCOMM connect: {os.strerror(err)}")
            loop = asyncio.get_running_loop()
            writable = loop.create_future()
            loop.add_writer(fd, lambda: writable.done() or writable.set_result(None))
            try:
                await asyncio.wait_for(writable, timeout)
            finally:
                loop.remove_writer(fd)
            if err := sock.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR):
                raise OSError(err, f"RFCOMM connect: {os.strerror(err)}")
    except BaseException:
        sock.close()
        raise
    return sock


async def press(shell: ShellCall, key: str, f: Sent) -> None:
    """KEY on the player until F's offer is answered; returns once no press
    is under way"""
    due = time.monotonic() + PRESS_FIRST_S
    while not f.answered:
        if time.monotonic() >= due:
            reply = await asyncio.to_thread(shell, f"keys {key}", 10.0)
            if not reply.ok:
                log.warning("shell: keys %s: %s", key, reply.text or "no reply")
            due = time.monotonic() + PRESS_AGAIN_S
        await asyncio.sleep(PRESS_POLL_S)


async def receive(sock: socket.socket, obex: ObexClient) -> None:
    loop = asyncio.get_running_loop()
    while data := await loop.sock_recv(sock, 4096):
        obex.on_data(data)
    log.info("RFCOMM: the player closed the channel")


async def put_files(sock: socket.socket, opts: OppAirOptions, shell: ShellCall,
                    files: list[Sent]) -> str | None:
    """OBEX over SOCK (connected, non-blocking): Connect, FILES, Disconnect;
    a failure on the way, or None"""
    loop = asyncio.get_running_loop()

    async def write(packet: bytes) -> None:
        await loop.sock_sendall(sock, packet)
    obex = ObexClient(write)
    reader = asyncio.ensure_future(receive(sock, obex))
    try:
        if (code := await obex.connect()) != SUCCESS:
            return f"OBEX Connect answered {response_name(code)}"
        for f in files:
            presser = (asyncio.ensure_future(press(shell, KEYS[opts.answer], f))
                       if opts.answer in KEYS else None)
            try:
                await obex.put(f.name, f.path.read_bytes(), opts.abort_at, f)
                if presser:
                    await presser       # not into the next offer
            finally:
                if presser and not presser.done():
                    presser.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await presser
            log.info("put %s: %s, %d of %d bytes, %.2f s after the answer (%.1f KiB/s)",
                     f.name, response_name(f.code), f.bytes_sent, f.size, f.seconds, f.kbps)
        await obex.disconnect()
        return None
    finally:
        reader.cancel()


async def send(opts: OppAirOptions, shell: ShellCall, files: list[Sent]) -> str | None:
    """The player's channel through BlueZ, then the files over it"""
    t0 = time.monotonic()
    with await rfcomm_connect(opts.player, opts.channel, CONNECT_S) as sock:
        log.info("RFCOMM: channel %d up in %.2f s", opts.channel, time.monotonic() - t0)
        return await put_files(sock, opts, shell, files)


def copies(name: str) -> list[str]:
    """NAME and the names the apps give it when it is taken"""
    dot = name.rfind(".")
    base, ext = (name[:dot], name[dot:]) if dot > 0 else (name, "")
    return [name] + [f"{base} ({n}){ext}" for n in range(1, COPIES_MAX + 1)]


def find_whole(f: Sent, downloads: Path) -> Path | None:
    """The file in DOWNLOADS that is F, under any name the apps give it"""
    for name in copies(stored_name(f.name)):
        path = downloads / name
        if (path.is_file() and path.stat().st_size == f.size
                and hashlib.sha256(path.read_bytes()).hexdigest() == f.sha256):
            return path
    return None


def judge(opts: OppAirOptions, files: list[Sent], downloads: Path | None) -> list[str]:
    """Each file's answer, and with the card each whole file there"""
    want = SUCCESS if opts.answer == "yes" else FORBIDDEN
    whole = opts.answer == "yes" and opts.abort_at is None
    reasons = []
    for f in files:
        if f.code != want:
            f.result = f"FAIL: answered {response_name(f.code)}, expected {response_name(want)}"
        elif not whole:
            f.result = "ok"
        elif downloads is None:
            f.result = "ok (not read back)"
        elif (path := find_whole(f, downloads)) is None:
            f.result = "FAIL: not whole in /Downloads"
            damaged = [p for name in copies(stored_name(f.name))
                       if (p := downloads / name).is_file()]
            if damaged:
                f.result += f" ({damaged[0].name}: {damage_note(f.path, damaged[0])})"
        else:
            f.result = f"ok: {path.name} whole"
            f.saved_as = path.name
            if not opts.keep:
                path.unlink()
        if f.result.startswith("FAIL"):
            reasons.append(f"{f.name}: {f.result[6:]}")
    return reasons


async def run(opts: OppAirOptions, shell: ShellCall, files: list[Sent]) -> str | None:
    try:
        return await send(opts, shell, files)
    except Exception as error:      # a socket or protocol error ends the run as a FAIL
        return why(error)


def main(opts: OppAirOptions, shell: ShellCall, card: CardMount | None) -> int:
    opts.out.mkdir(parents=True, exist_ok=True)
    paths = opts.files + [make_file(opts.out, size, opts.pattern) for size in opts.make]
    files = [Sent(p, p.name, p.stat().st_size, hashlib.sha256(p.read_bytes()).hexdigest())
             for p in paths]
    with peer_logging(opts.out / "peer.log", opts.verbose):
        log.info("sending %d file(s), %d bytes, to %s channel %d over BlueZ", len(files),
                 sum(f.size for f in files), opts.player, opts.channel)
        failure = asyncio.run(run(opts, shell, files))
        reasons = [failure] if failure else []
        if card is None:
            reasons += judge(opts, files, None)
        else:
            log.info("reading the files back: the player boots as USB storage")
            with card() as mp:
                reasons += judge(opts, files, mp / "Downloads")
        lines = [f"{f.name}: {f.size} bytes, {response_name(f.code)}, {f.bytes_sent} sent, "
                 f"{f.seconds:.2f} s after the answer ({f.kbps:.1f} KiB/s), "
                 f"sha256 {f.sha256}: {f.result}" for f in files]
        for line in lines:
            log.info("%s", line)
        (opts.out / "files.txt").write_text("\n".join(lines) + "\n")
        moved = [f for f in files if f.after_answer and f.code == SUCCESS]
        total = sum(f.after_answer for f in moved)
        secs = sum(f.seconds for f in moved)
        log.info("RESULT: %s  files %d  throughput %s%s", "FAIL" if reasons else "PASS",
                 len(files), f"{total / 1024 / secs:.1f} KiB/s" if total and secs else "-",
                 f"  [{'; '.join(reasons)}]" if reasons else "")
    return 1 if reasons else 0
