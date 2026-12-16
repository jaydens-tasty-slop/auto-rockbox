"""OBEX object push (IrOBEX 1.5 over RFCOMM). The client side, as phones
send files, shared by bt-peer oppsend's virtual phone (opp.py, Bumble) and
its BlueZ socket mode (oppair.py): packets, the names the player's stack and
apps give a file, and the record of each file put. The server side, as a
computer takes files, for bt-peer oppreceive (oppreceive.py): each file put
to it, and the simulator's lines on its own sending."""

from __future__ import annotations

import array
import asyncio
import random
import re
import sys
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from .logs import log

# OBEX (IrOBEX 1.5): opcodes (final bit set), response codes, headers
OP_CONNECT, OP_DISCONNECT, OP_PUT, OP_PUT_FINAL, OP_ABORT = 0x80, 0x81, 0x02, 0x82, 0xFF
CONTINUE, SUCCESS, BAD_REQUEST, FORBIDDEN = 0x90, 0xA0, 0xC0, 0xC3
NOT_IMPLEMENTED = 0xD1
HI_NAME, HI_LENGTH, HI_BODY, HI_END_OF_BODY = 0x01, 0xC3, 0x48, 0x49
HI_CONNECTION_ID = 0xCB
HI_FOLDER, HI_ORIGIN = 0x70, 0x71   # Rockbox's own (user-defined bytes): see sent_folders()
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
    fresh: bool = False         # put on a link paired on it, not before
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


def sent_folders(target: str, path: str) -> tuple[str | None, str]:
    """The folder headers a Rockbox player sends with the file at PATH
    when TARGET (that file, or a folder it is in) is what the user sent:
    HI_FOLDER, the file's folder from TARGET's name on (None for a file
    sent alone), and HI_ORIGIN, the folder that holds TARGET (/ at the
    top). A Rockbox receiver keeps the first below Downloads, or both,
    as the sender had them."""
    t, p = PurePosixPath(target), PurePosixPath(path)
    return (None if p == t else str(p.parent.relative_to(t.parent))), str(t.parent)


def folder_headers(folders: tuple[str | None, str] | None) -> bytes:
    """HI_ORIGIN and HI_FOLDER for FOLDERS (sent_folders()), as a Rockbox
    player puts them after Length"""
    if folders is None:
        return b""
    folder, origin = folders
    return bytes_header(HI_ORIGIN, origin.encode()) + (
        b"" if folder is None else bytes_header(HI_FOLDER, folder.encode()))


def parse_headers(data: bytes) -> list[tuple[int, bytes | int]]:
    """A packet's headers (after its opcode, length and any fields): the
    identifier's top two bits say how the value is stored (text and bytes:
    a 2-byte length that counts the identifier and itself; a byte; 4 bytes).
    ValueError if they do not fill DATA exactly."""
    out: list[tuple[int, bytes | int]] = []
    i = 0
    while i < len(data):
        hi, kind = data[i], data[i] & 0xC0
        if kind == 0x80:
            if i + 2 > len(data):
                raise ValueError(f"header {hi:02X} cut short")
            out.append((hi, data[i + 1]))
            i += 2
        elif kind == 0xC0:
            if i + 5 > len(data):
                raise ValueError(f"header {hi:02X} cut short")
            out.append((hi, int.from_bytes(data[i + 1:i + 5], "big")))
            i += 5
        else:
            n = int.from_bytes(data[i + 1:i + 3], "big") if i + 3 <= len(data) else 0
            if n < 3 or i + n > len(data):
                raise ValueError(f"header {hi:02X} of length {n} in {len(data) - i} bytes")
            out.append((hi, bytes(data[i + 3:i + n])))
            i += n
    return out


@dataclass
class Received:
    """One file put to the server, and what came of it: complete (Success
    to its last packet), refused (Forbidden to its first, or to the one that
    brought refuse_at bytes), aborted, cut (the connection or link went
    first) or open (still coming)"""

    name: str = ""
    length: int | None = None       # its Length header
    folder: str | None = None       # Rockbox's folder headers (sent_folders())
    origin: str | None = None
    body: bytearray = field(default_factory=bytearray)
    packets: int = 0
    outcome: str = "open"
    t0: float = 0.0                 # its first packet (time.monotonic())
    t1: float = 0.0                 # ...its last

    @property
    def kbps(self) -> float:
        return len(self.body) / 1024 / (self.t1 - self.t0) if self.t1 > self.t0 else 0.0


class ObexServer:
    """OBEX object push over a byte stream, the server side (a computer
    taking files): SEND writes a response, on_data() takes the bytes that
    come. Connect gets Success with packets up to MAX_PACKET (and
    CONNECTION_ID, which each request must then carry); each Put's first
    packet Continue, or Forbidden with ANSWER no; its last Success, unless
    REFUSE_AT bytes of it came before: Forbidden to the packet that brought
    them; Abort and Disconnect Success. ON_BYTES sees the count of bytes in
    so far, after each piece: true from it stops the server (the link is
    being dropped; nothing is answered from then on). What the client got
    wrong is in faults."""

    def __init__(self, send: Callable[[bytes], None], *, answer: str = "yes",
                 max_packet: int = 0xFFFF, connection_id: int | None = None,
                 on_bytes: Callable[[int], bool] | None = None,
                 refuse_at: int | None = None) -> None:
        self.send = send
        self.answer = answer
        self.refuse_at = refuse_at
        self.max_packet = max_packet
        self.connection_id = connection_id
        self.on_bytes = on_bytes
        self.rx = bytearray()
        self.bytes_in = 0
        self.stopped = False
        self.files: list[Received] = []
        self.current: Received | None = None
        self.connects = self.disconnects = self.aborts = 0
        self.largest = 0                # the longest request
        self.faults: list[str] = []

    def on_data(self, data: bytes) -> None:
        if self.stopped:
            return
        self.bytes_in += len(data)
        if self.on_bytes is not None and self.on_bytes(self.bytes_in):
            self.stopped = True
            if self.current is not None:
                self.current.outcome = "cut"
                self.current = None
            return
        self.rx += data
        while len(self.rx) >= PKT_HDR:
            n = int.from_bytes(self.rx[1:3], "big")
            if n < PKT_HDR:
                self.faults.append(f"request {self.rx[0]:02X} with length {n}")
                self.rx.clear()
                return
            if len(self.rx) < n:
                return
            packet = bytes(self.rx[:n])
            del self.rx[:n]
            self.request(packet)

    def closed(self) -> None:
        """The connection went: a file still coming is cut"""
        if self.current is not None:
            self.current.outcome = "cut"
            self.current.t1 = time.monotonic()
            self.current = None
        self.rx.clear()

    def respond(self, code: int, payload: bytes = b"") -> None:
        self.send(obex_packet(code, payload))

    def request(self, packet: bytes) -> None:
        op = packet[0]
        self.largest = max(self.largest, len(packet))
        if op != OP_CONNECT and len(packet) > self.max_packet:
            self.faults.append(f"request {op:02X} of {len(packet)} bytes, over our "
                               f"{self.max_packet}")
        try:
            headers = parse_headers(packet[PKT_HDR + FIELDS if op == OP_CONNECT
                                           else PKT_HDR:])
        except ValueError as error:
            self.faults.append(f"request {op:02X}: {error}")
            self.respond(BAD_REQUEST)
            return
        if op != OP_CONNECT and self.connection_id is not None and (
                HI_CONNECTION_ID, self.connection_id) not in headers:
            self.faults.append(f"request {op:02X} without our ConnectionID")
        if op == OP_CONNECT:
            self.connects += 1
            payload = bytes([OBEX_VERSION, 0]) + self.max_packet.to_bytes(2, "big")
            if self.connection_id is not None:
                payload += bytes([HI_CONNECTION_ID]) + self.connection_id.to_bytes(4, "big")
            self.respond(SUCCESS, payload)
        elif op in (OP_PUT, OP_PUT_FINAL):
            self.put(headers, op == OP_PUT_FINAL)
        elif op == OP_ABORT:
            self.aborts += 1
            if self.current is not None:
                self.current.outcome = "aborted"
                self.current.t1 = time.monotonic()
                self.current = None
            self.respond(SUCCESS)
        elif op == OP_DISCONNECT:
            self.disconnects += 1
            self.closed()
            self.respond(SUCCESS)
        else:
            self.faults.append(f"request {op:02X}: not object push")
            self.respond(NOT_IMPLEMENTED)

    def put(self, headers: list[tuple[int, bytes | int]], final: bool) -> None:
        f = self.current
        first = f is None
        if f is None:
            f = self.current = Received(t0=time.monotonic())
            self.files.append(f)
        f.packets += 1
        for hi, value in headers:
            if hi == HI_NAME and isinstance(value, bytes):
                f.name = value.decode("utf-16-be", errors="replace").rstrip("\0")
            elif hi == HI_LENGTH and isinstance(value, int):
                f.length = value
            elif hi == HI_FOLDER and isinstance(value, bytes):
                f.folder = value.decode("utf-8", errors="replace")
            elif hi == HI_ORIGIN and isinstance(value, bytes):
                f.origin = value.decode("utf-8", errors="replace")
            elif hi in (HI_BODY, HI_END_OF_BODY) and isinstance(value, bytes):
                f.body += value
        if first:
            log.info("OBEX: Put of %r, %s bytes: %s", f.name, f.length,
                     "refused" if self.answer == "no" else "taken")
        if first and self.answer == "no":
            f.outcome = "refused"
            f.t1 = time.monotonic()
            self.current = None
            self.respond(FORBIDDEN)
        elif final:
            f.outcome = "complete"
            f.t1 = time.monotonic()
            self.current = None
            self.respond(SUCCESS)
        elif self.refuse_at is not None and len(f.body) >= self.refuse_at:
            log.info("OBEX: %r refused after %d bytes", f.name, len(f.body))
            f.outcome = "refused"
            f.t1 = time.monotonic()
            self.current = None
            self.respond(FORBIDDEN)
        else:
            self.respond(CONTINUE)


PUSH_LINE = re.compile(r"^bt-test: push (\w+) (\w+) (\d+) (\d+)/(\d+)\s*$", re.MULTILINE)


@dataclass
class PushLog:
    """The simulator's own sending, from its "bt-test: push STATE RESULT
    FILES DONE/SIZE" lines: each file's result in order, and the last
    line's state and result (the connection's, once closed)"""

    results: list[str] = field(default_factory=list)
    state: str = "none"
    result: str = ""
    states: list[str] = field(default_factory=list)     # each state, once in a row


def parse_push(text: str) -> PushLog:
    """PushLog of a simulator log: a file's result is the line's where its
    count of files rose (by more than one if lines were missed)"""
    p = PushLog()
    files = 0
    for state, result, n, _done, _size in PUSH_LINE.findall(text):
        if int(n) > files:
            p.results += [result] * (int(n) - files)
            files = int(n)
        if not p.states or p.states[-1] != state:
            p.states.append(state)
        p.state, p.result = state, result
    return p
