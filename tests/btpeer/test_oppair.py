"""bt-peer oppsend's BlueZ mode against a made-up player on a socket pair:
the files go in packets as large as it takes, its offer waits for the key
the shell presses, and the card check finds a file under the name the
apps gave it."""

from __future__ import annotations

import asyncio
import hashlib
import socket
import tempfile
from pathlib import Path

from auto_rockbox.btpeer.obex import CONTINUE, SUCCESS, Sent
from auto_rockbox.btpeer.oppair import judge, put_files
from auto_rockbox.btpeer.options import OppAirOptions
from auto_rockbox.shell import Reply

MAX = 1000                      # the made-up player's largest packet


class Player:
    """Answers Connect, each Put packet (the first once a key came) and
    Disconnect; keeps the body bytes"""

    def __init__(self) -> None:
        self.keys: list[str] = []
        self.body = bytearray()
        self.offers = 0

    def shell(self, line: str, _timeout: float) -> Reply:
        self.keys.append(line)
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
                    self.offers += 1
                    while not self.keys:
                        await asyncio.sleep(0.05)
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


def test_put_through_socket() -> None:
    data = bytes(range(256)) * 20
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "a.bin"
        path.write_bytes(data)
        f = Sent(path, path.name, len(data), hashlib.sha256(data).hexdigest())
        opts = OppAirOptions(out=Path(tmp), player="00:00:00:00:00:00")
        player = Player()

        async def go() -> str | None:
            ours, theirs = socket.socketpair()
            ours.setblocking(False)
            theirs.setblocking(False)
            server = asyncio.ensure_future(player.serve(theirs))
            try:
                return await put_files(ours, opts, player.shell, [f])
            finally:
                ours.close()
                await server
                theirs.close()
        assert asyncio.run(go()) is None
    assert player.offers == 1 and player.keys[0] == "keys S"
    assert bytes(player.body) == data
    assert f.code == SUCCESS and f.bytes_sent == len(data) and f.answered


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
