"""bt-peer oppsend's BlueZ mode against a made-up player on a socket pair:
the files go in packets as large as it takes, its offer waits for the key
the shell presses (a press under way ends before the next offer; none is
pressed with answer none), and the card check finds a file under the name
the apps gave it. The RFCOMM address is laid out as connect(2) takes it."""

from __future__ import annotations

import asyncio
import ctypes
import hashlib
import socket
import tempfile
import time
from pathlib import Path

from auto_rockbox.btpeer import oppair
from auto_rockbox.btpeer.obex import CONTINUE, FORBIDDEN, SUCCESS, Sent
from auto_rockbox.btpeer.oppair import judge, put_files, sockaddr_rc
from auto_rockbox.btpeer.options import OppAirOptions
from auto_rockbox.shell import Reply

MAX = 1000                      # the made-up player's largest packet
KEY_S = 0.3                     # a press through the shell: the hold, then the reply


class Player:
    """Answers Connect, each Put packet (the first once a key came, else
    Forbidden after its offer's timeout) and Disconnect; keeps the body
    bytes, when each offer came and when each key went down and its reply
    came"""

    def __init__(self, timeout: float = 10.0) -> None:
        self.timeout = timeout
        self.keys: list[str] = []
        self.presses: list[tuple[float, float]] = []
        self.offered: list[float] = []
        self.body = bytearray()

    def shell(self, line: str, _timeout: float) -> Reply:
        start = time.monotonic()
        self.keys.append(line)
        time.sleep(KEY_S)
        self.presses.append((start, time.monotonic()))
        return Reply(True, ["ok"])

    async def serve(self, sock: socket.socket) -> None:
        loop = asyncio.get_running_loop()
        buf = bytearray()
        first = True
        while True:
            while len(buf) < 3 or len(buf) < int.from_bytes(buf[1:3], "big"):
                if not (data := await loop.sock_recv(sock, 4096)):
                    return
                buf += data
            n = int.from_bytes(buf[1:3], "big")
            op, pkt = buf[0], bytes(buf[3:n])
            del buf[:n]
            if op == 0x80:
                rsp = bytes([SUCCESS, 0, 7, 0x10, 0]) + MAX.to_bytes(2, "big")
            elif op in (0x02, 0x82):
                if first:
                    self.offered.append(time.monotonic())
                    keys = len(self.keys)
                    while len(self.keys) == keys and (
                            time.monotonic() - self.offered[-1] < self.timeout):
                        await asyncio.sleep(0.02)
                    if len(self.keys) == keys:
                        await loop.sock_sendall(sock, bytes([FORBIDDEN, 0, 3]))
                        first = op == 0x82
                        continue
                first = op == 0x82
                i = 0
                while i < len(pkt):     # headers: keep Body and End-of-Body
                    hi = pkt[i]
                    if hi & 0xC0 == 0xC0:
                        i += 5
                        continue
                    hlen = int.from_bytes(pkt[i + 1:i + 3], "big")
                    if hi in (0x48, 0x49):
                        self.body += pkt[i + 3:i + hlen]
                    i += hlen
                rsp = bytes([SUCCESS if op == 0x82 else CONTINUE, 0, 3])
            else:
                rsp = bytes([SUCCESS, 0, 3])
            await loop.sock_sendall(sock, rsp)


def send(player: Player, opts: OppAirOptions, files: list[Sent]) -> str | None:
    async def go() -> str | None:
        ours, theirs = socket.socketpair()
        ours.setblocking(False)
        theirs.setblocking(False)
        server = asyncio.ensure_future(player.serve(theirs))
        try:
            return await put_files(ours, opts, player.shell, files)
        finally:
            ours.close()
            await server
            theirs.close()
    return asyncio.run(go())


def sent(tmp: str, name: str, data: bytes) -> Sent:
    path = Path(tmp) / name
    path.write_bytes(data)
    return Sent(path, name, len(data), hashlib.sha256(data).hexdigest())


def test_put_through_socket() -> None:
    data = bytes(range(256)) * 20
    with tempfile.TemporaryDirectory() as tmp:
        f = sent(tmp, "a.bin", data)
        player = Player()
        assert send(player, OppAirOptions(out=Path(tmp), player="00:00:00:00:00:00"),
                    [f]) is None
    assert len(player.offered) == 1 and player.keys[0] == "keys S"
    assert bytes(player.body) == data
    assert f.code == SUCCESS and f.bytes_sent == len(data) and f.answered


def test_no_press_reaches_the_next_offer() -> None:
    """Presses come every 0.1 s and take KEY_S: one is under way when each
    answer comes, and must end before the next file is offered"""
    first, again = oppair.PRESS_FIRST_S, oppair.PRESS_AGAIN_S
    oppair.PRESS_FIRST_S = oppair.PRESS_AGAIN_S = 0.1
    try:
        with tempfile.TemporaryDirectory() as tmp:
            files = [sent(tmp, f"{n}.bin", bytes([n]) * 3000) for n in range(3)]
            player = Player()
            assert send(player, OppAirOptions(out=Path(tmp), player="00:00:00:00:00:00"),
                        files) is None
    finally:
        oppair.PRESS_FIRST_S, oppair.PRESS_AGAIN_S = first, again
    assert len(player.offered) == 3 and all(f.code == SUCCESS for f in files)
    for offer in player.offered[1:]:
        assert not [p for p in player.presses if p[0] < offer < p[1]], "a press spans an offer"


def test_answer_none_presses_nothing() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        files = [sent(tmp, "a.bin", b"a" * 100), sent(tmp, "b.bin", b"b" * 100)]
        player = Player(timeout=0.5)
        opts = OppAirOptions(out=Path(tmp), player="00:00:00:00:00:00", answer="none")
        assert send(player, opts, files) is None
        assert judge(opts, files, None) == []
    assert not player.keys and len(player.offered) == 2
    assert all(f.code == FORBIDDEN for f in files)


def test_rfcomm_address_layout() -> None:
    sa = sockaddr_rc("AA:BB:CC:DD:EE:0F", 2)
    assert bytes(sa)[:9] == bytes([31, 0, 0x0F, 0xEE, 0xDD, 0xCC, 0xBB, 0xAA, 2])
    assert ctypes.sizeof(sa) == 10      # as the C struct, padded


def test_card_check_finds_the_copy() -> None:
    data = b"x" * 100
    with tempfile.TemporaryDirectory() as tmp:
        downloads = Path(tmp)
        (downloads / "a.bin").write_bytes(b"older")
        (downloads / "a (1).bin").write_bytes(data)
        f = Sent(downloads / "src", "a.bin", len(data), hashlib.sha256(data).hexdigest(),
                 code=SUCCESS)
        opts = OppAirOptions(out=downloads, player="00:00:00:00:00:00")
        assert judge(opts, [f], downloads) == []
        assert f.saved_as == "a (1).bin" and not (downloads / "a (1).bin").exists()
        assert (downloads / "a.bin").exists()
