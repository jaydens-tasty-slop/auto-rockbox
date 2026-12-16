"""OBEX object push, the client side (IrOBEX 1.5 over RFCOMM, as phones
send files), shared by bt-peer oppsend's virtual phone (opp.py, Bumble) and
its BlueZ socket mode (oppair.py): packets, the names the player's stack and
apps give a file, and the record of each file put."""

from __future__ import annotations

import array
import asyncio
import random
import re
import sys
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path

from .logs import log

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
ANSWER_S = 60.0                 # an offer's answer: the user's (BlueZ waits as long)
RESPONSE_S = 10.0
UNSAFE = re.compile(r'[\x00-\x1f\x7f/\\:*?"<>|]')


def obex_packet(op: int, payload: bytes) -> bytes:
    return bytes([op]) + (PKT_HDR + len(payload)).to_bytes(2, "big") + payload


CONNECT_PACKET = obex_packet(OP_CONNECT, bytes([OBEX_VERSION, 0]) + OUR_MAX.to_bytes(2, "big"))
ABORT_PACKET = obex_packet(OP_ABORT, b"")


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
    name cannot hold as "_", no leading dot, no trailing dot or space (FAT
    takes neither; names under 128 bytes)"""
    safe = UNSAFE.sub("_", name)
    return ("_" + safe[1:] if safe.startswith(".") else safe).rstrip(". ")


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


def pattern_bytes(size: int) -> bytes:
    """SIZE bytes of a counter: each 32-bit little-endian word holds its own
    offset, so any run of them tells where in the file it belongs"""
    words = array.array("I", range(0, (size + 3) // 4 * 4, 4))
    assert words.itemsize == 4
    if sys.byteorder == "big":
        words.byteswap()
    return words.tobytes()[:size]


def make_file(out: Path, size: int, pattern: bool = False) -> Path:
    """A file of SIZE bytes in OUT, the same each run: random, or with
    PATTERN a counter (pattern_bytes())"""
    path = out / f"{'pattern' if pattern else 'random'}-{size}.bin"
    if not path.exists() or path.stat().st_size != size:
        path.write_bytes(pattern_bytes(size) if pattern
                         else random.Random(size).randbytes(size))
    return path


DAMAGE_GAP = 8          # wrong bytes this close together are one run
DAMAGE_PROBE = 16       # bytes of a run looked up in the original, at most
DAMAGE_PROBE_MIN = 8    # ...at least (fewer: not looked up)


def damage(original: bytes, received: bytes, limit: int = 8) -> list[str]:
    """Where RECEIVED differs from ORIGINAL: each run of wrong bytes (runs
    DAMAGE_GAP apart or closer merged; at most LIMIT), with the offset in
    the original its first bytes come from, if they are found there (a
    counter-pattern file always tells), and a length difference"""
    runs: list[list[int]] = []
    n = min(len(original), len(received))
    block = 4096
    for at in range(0, n, block):
        a, b = original[at:at + block], received[at:at + block]
        if a == b:
            continue
        for i in range(len(b)):
            if a[i] == b[i]:
                continue
            if runs and at + i - runs[-1][1] <= DAMAGE_GAP:
                runs[-1][1] = at + i + 1
            elif len(runs) <= limit:
                runs.append([at + i, at + i + 1])
    lines = []
    for start, end in runs[:limit]:
        k = min(DAMAGE_PROBE, end - start)
        src = original.find(received[start:start + k]) if k >= DAMAGE_PROBE_MIN else -1
        where = (f"= offset 0x{src:x}'s bytes ({src - start:+d})" if src >= 0
                 else "not found in the file" if k >= DAMAGE_PROBE_MIN else "")
        lines.append(f"0x{start:x}..0x{end - 1:x} ({end - start} B) {where}".rstrip())
    if len(runs) > limit:
        lines.append("more runs")
    if len(original) != len(received):
        lines.append(f"{len(received)} bytes, not {len(original)}")
    return lines


def damage_note(original: Path, received: Path) -> str:
    """damage() of RECEIVED as one line for a result"""
    return "; ".join(damage(original.read_bytes(), received.read_bytes()))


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
    answered: float = 0.0       # the offer's answer (time.monotonic())
    saved_as: str | None = None     # its name in Downloads, if it should be there
    result: str = ""

    @property
    def after_answer(self) -> int:
        return self.bytes_sent - self.first

    @property
    def kbps(self) -> float:
        return self.after_answer / 1024 / self.seconds if self.seconds else 0.0


class ObexClient:
    """OBEX over a byte stream (an RFCOMM channel), one request at a time:
    SEND writes a packet, on_data() takes the bytes that come back; BETWEEN
    runs before each of a put's packets after the first"""

    def __init__(self, send: Callable[[bytes], Awaitable[None]],
                 between: Callable[[], Awaitable[None]] | None = None) -> None:
        self.send = send
        self.between = between
        self.rx = bytearray()
        self.responses: asyncio.Queue[bytes] = asyncio.Queue()
        self.max = 255                  # the server's largest packet, after Connect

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
        await self.send(packet)
        return await asyncio.wait_for(self.responses.get(), timeout)

    async def connect(self) -> int:
        rsp = await self.request(CONNECT_PACKET)
        if len(rsp) >= PKT_HDR + FIELDS:
            self.max = min(int.from_bytes(rsp[5:7], "big"), OUR_MAX)
        log.info("OBEX: Connect: %s, server packets up to %d", response_name(rsp[0]),
                 self.max)
        return rsp[0]

    async def disconnect(self) -> int:
        rsp = await self.request(obex_packet(OP_DISCONNECT, b""))
        log.info("OBEX: Disconnect: %s", response_name(rsp[0]))
        return rsp[0]

    async def put(self, name: str, data: bytes, abort_at: int | None, f: Sent,
                  stop: bytes = ABORT_PACKET) -> None:
        """Puts DATA as NAME: the first packet with Name, Length and as much
        body as fits, then Body packets, End-of-Body in the last; with
        ABORT_AT, STOP (an Abort) once that many bytes went. F gets the final
        response (to the last packet, the one that refused, or STOP), the
        bytes sent and the time from the offer's answer to the end."""
        sent = 0
        first = True
        t0 = time.monotonic()
        while True:
            if abort_at is not None and not first and sent >= abort_at:
                rsp = await self.request(stop)
                log.info("OBEX: request %02X after %d bytes: %s", stop[0], sent,
                         response_name(rsp[0]))
                f.code, f.bytes_sent, f.seconds = rsp[0], sent, time.monotonic() - t0
                return
            headers = (text_header(HI_NAME, name)
                       + bytes([HI_LENGTH]) + len(data).to_bytes(4, "big")) if first else b""
            room = self.max - PKT_HDR - len(headers) - 3
            chunk = data[sent:sent + room]
            last = sent + len(chunk) >= len(data)
            packet = obex_packet(OP_PUT_FINAL if last else OP_PUT, headers + bytes_header(
                HI_END_OF_BODY if last else HI_BODY, chunk))
            if not first and self.between is not None:
                await self.between()
            rsp = await self.request(packet, ANSWER_S if first else RESPONSE_S)
            sent += len(chunk)
            if first:
                log.info("OBEX: offer of %s answered: %s", name, response_name(rsp[0]))
                t0 = f.answered = time.monotonic()
                f.first = sent
            first = False
            if last or rsp[0] != CONTINUE:
                f.code, f.bytes_sent, f.seconds = rsp[0], sent, time.monotonic() - t0
                return
