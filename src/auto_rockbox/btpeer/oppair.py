"""bt-peer oppsend on a player: this PC sends files to the player's object
push server through BlueZ's RFCOMM socket (AF_BLUETOOTH; no obexd, no
Bumble: the adapter stays BlueZ's, already paired with the player). It
connects OBEX and puts each file in packets as large as the player takes,
then disconnects. Each offer is answered on the player through its dev
shell, `keys S` (Yes) or `keys L` (No), PRESS_FIRST_S after the offer and
again every PRESS_AGAIN_S until the answer comes (a press can come before
the screen does).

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
import hashlib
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
    make_file,
    response_name,
    stored_name,
)
from .options import OppAirOptions

CONNECT_S = 30.0                # RFCOMM channel up (paging, security)
PRESS_FIRST_S = 2.0             # the offer's screen is up by then
PRESS_AGAIN_S = 3.0
KEYS = {"yes": "S", "no": "L"}  # dev shell key script letters (devlog.h)
COPIES_MAX = 99                 # "name (99).ext": the last name the apps try

CardMount = Callable[[], AbstractContextManager[Path]]
ShellCall = Callable[[str, float], Reply]      # a dev shell command line, its timeout


async def press(shell: ShellCall, key: str, f: Sent) -> None:
    """KEY on the player until F's offer is answered"""
    await asyncio.sleep(PRESS_FIRST_S)
    while not f.answered:
        reply = await asyncio.to_thread(shell, f"keys {key}", 10.0)
        if not reply.ok:
            log.warning("shell: keys %s: %s", key, reply.text or "no reply")
        await asyncio.sleep(PRESS_AGAIN_S)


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
            presser = asyncio.ensure_future(press(shell, KEYS[opts.answer], f))
            try:
                await obex.put(f.name, f.path.read_bytes(), opts.abort_at, f)
            finally:
                presser.cancel()
            log.info("put %s: %s, %d of %d bytes, %.2f s after the answer (%.1f KiB/s)",
                     f.name, response_name(f.code), f.bytes_sent, f.size, f.seconds, f.kbps)
        await obex.disconnect()
        return None
    finally:
        reader.cancel()


async def send(opts: OppAirOptions, shell: ShellCall, files: list[Sent]) -> str | None:
    """The player's channel through BlueZ, then the files over it"""
    loop = asyncio.get_running_loop()
    with socket.socket(socket.AF_BLUETOOTH, socket.SOCK_STREAM,
                       socket.BTPROTO_RFCOMM) as sock:
        sock.setblocking(False)
        t0 = time.monotonic()
        await asyncio.wait_for(loop.sock_connect(sock, (opts.player, opts.channel)),
                               CONNECT_S)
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
    paths = opts.files + [make_file(opts.out, size) for size in opts.make]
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
