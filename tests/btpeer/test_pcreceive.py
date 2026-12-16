"""bt-peer pcreceive and yp3 bt-peer oppreceive without BlueZ or a player:
the OBEX server refusing part way; the profile helper on fake dbus-python
and GLib modules, and on the real ones against a fake BlueZ on a private
bus (when this machine has them); the receiver with a fake helper that
hands over connections as BlueZ does (SCM_RIGHTS); and the player scenario
end to end, a fake player on a fake dev shell sending from a fake card."""

from __future__ import annotations

import asyncio
import contextlib
import importlib.util
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import types
from collections.abc import Callable, Generator
from pathlib import Path
from typing import Any
from unittest.mock import patch

from auto_rockbox.btpeer import oppreceiveair, pcreceive
from auto_rockbox.btpeer.obex import (
    CONTINUE,
    FORBIDDEN,
    HI_BODY,
    HI_END_OF_BODY,
    HI_LENGTH,
    HI_NAME,
    OP_ABORT,
    OP_CONNECT,
    OP_DISCONNECT,
    OP_PUT,
    OP_PUT_FINAL,
    SUCCESS,
    ObexServer,
    bytes_header,
    folder_headers,
    obex_packet,
    sent_folders,
    text_header,
)
from auto_rockbox.btpeer.options import OppReceiveAirOptions, PcReceiveOptions
from auto_rockbox.btpeer.pcreceive import Receiver, ReceiverError
from auto_rockbox.shell import Reply
from tests import Skip

PC = "F0:F0:F0:F0:F0:0A"
PLAYER = "F0:F0:F0:F0:F0:0B"
DEVICE_PATH = "/org/bluez/hci0/dev_" + PLAYER.replace(":", "_")
HELPER = Path(pcreceive.__file__).with_name("bluez_opp.py")
PACKET = 4096                   # the fake player's body bytes a packet

# A stand-in for bluez_opp.py with BlueZ's part played too: it listens on
# FAKE_BLUEZ_SOCKET and hands each connection to arb as BlueZ hands over an
# RFCOMM socket; it notes in FAKE_BLUEZ_LOG that it unregistered
FAKE_HELPER = """
import os, select, socket, sys
from pathlib import Path
link = socket.socket(fileno=int(sys.argv[1]))
def tell(text, fds=()):
    socket.send_fds(link, [text.encode()], list(fds))
if os.environ.get("FAKE_BLUEZ_ERROR"):
    tell("error " + os.environ["FAKE_BLUEZ_ERROR"])
    sys.exit(1)
listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
listener.bind(os.environ["FAKE_BLUEZ_SOCKET"])
listener.listen()
tell("adapter /org/bluez/hci0 F0:F0:F0:F0:F0:0A 1")
tell("adapter /org/bluez/hci1 00:11:22:33:44:55 0")
tell("registered /org/rockbox/arb/opp1 " + sys.argv[2])
while True:
    ready = select.select([link, listener], [], [])[0]
    if listener in ready:
        conn, _ = listener.accept()
        tell("connection " + os.environ["FAKE_BLUEZ_DEVICE"], [conn.fileno()])
        conn.close()
    if link in ready and not link.recv(16):
        break
Path(os.environ["FAKE_BLUEZ_LOG"]).write_text("unregistered\\n")
"""

# BlueZ's part on a private bus, for the real helper: the adapter, then
# NewConnection with a socket connected to argv[2] once a profile registers
FAKE_BLUEZ_DBUS = """
import socket, sys
import dbus, dbus.service
from dbus.mainloop.glib import DBusGMainLoop
from gi.repository import GLib
DBusGMainLoop(set_as_default=True)
bus = dbus.SystemBus()
log = open(sys.argv[1], "a", buffering=1)
loop = GLib.MainLoop()

class Root(dbus.service.Object):
    @dbus.service.method("org.freedesktop.DBus.ObjectManager", out_signature="a{oa{sa{sv}}}")
    def GetManagedObjects(self):
        return {"/org/bluez/hci0": {"org.bluez.Adapter1": {
            "Address": "F0:F0:F0:F0:F0:0A", "Powered": dbus.Boolean(True)}}}

class Manager(dbus.service.Object):
    @dbus.service.method("org.bluez.ProfileManager1", in_signature="osa{sv}",
                         sender_keyword="sender")
    def RegisterProfile(self, path, uuid, options, sender=None):
        log.write("register " + uuid + " " + " ".join(
            f"{k}={v}:{type(v).__name__}" for k, v in sorted(options.items())) + "\\n")
        GLib.idle_add(connect, sender, path)

    @dbus.service.method("org.bluez.ProfileManager1", in_signature="o")
    def UnregisterProfile(self, path):
        log.write("unregister\\n")
        GLib.timeout_add(100, loop.quit)

def connect(sender, path):
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.connect(sys.argv[2])
    profile = dbus.Interface(bus.get_object(sender, path), "org.bluez.Profile1")
    profile.NewConnection(dbus.ObjectPath("/org/bluez/hci0/dev_F0_F0_F0_F0_F0_0B"),
                          dbus.types.UnixFd(s), {"Version": dbus.UInt16(0x0102)},
                          reply_handler=lambda: None,
                          error_handler=lambda e: log.write(f"NewConnection: {e}\\n"))
    s.close()
    return False

name = dbus.service.BusName("org.bluez", bus)
Root(bus, "/")
Manager(bus, "/org/bluez")
print("ready", flush=True)
loop.run()
"""


# ---------------------------------------------------------------- a player's push client

def request(s: socket.socket, packet: bytes) -> bytes:
    s.sendall(packet)
    rsp = b""
    while len(rsp) < 3 or len(rsp) < int.from_bytes(rsp[1:3], "big"):
        more = s.recv(65536)
        assert more, "the receiver closed the connection"
        rsp += more
    return rsp


class Push:
    """The player's object push client over a connected socket, blocking:
    each file's result as the stack names it; CANCEL is asked before each
    of a taken file's packets"""

    def __init__(self, s: socket.socket, cancel: Callable[[], bool] = lambda: False) -> None:
        self.s = s
        self.cancel = cancel
        self.done = self.size = 0
        rsp = request(s, obex_packet(OP_CONNECT, bytes([0x10, 0, 0x20, 0])))
        assert rsp[0] == SUCCESS
        self.cid = rsp[7:12]            # its ConnectionID header

    def put(self, name: str, data: bytes, corrupt: bool = False,
            folders: tuple[str | None, str] | None = None) -> str:
        self.size, self.done = len(data), 0
        first = True
        while True:
            if not first and self.cancel():
                request(self.s, obex_packet(OP_ABORT, self.cid))
                return "cancelled"
            chunk = data[self.done:self.done + PACKET]
            if corrupt and self.done:
                chunk = bytes([chunk[0] ^ 1]) + chunk[1:]
            last = self.done + len(chunk) >= len(data)
            head = self.cid + (text_header(HI_NAME, name) + bytes([HI_LENGTH])
                               + len(data).to_bytes(4, "big") + folder_headers(folders)
                               if first else b"")
            rsp = request(self.s, obex_packet(OP_PUT_FINAL if last else OP_PUT, head
                          + bytes_header(HI_END_OF_BODY if last else HI_BODY, chunk)))
            if rsp[0] == SUCCESS and last:
                self.done = len(data)
                return "ok"
            if rsp[0] != CONTINUE:
                return "failed" if not first else "declined"
            first = False
            self.done += len(chunk)
            time.sleep(0.005)

    def close(self) -> None:
        request(self.s, obex_packet(OP_DISCONNECT, self.cid))


class FakePlayer:
    """The player's dev shell (bt stack on/send/push, keys L) and its send,
    from CARD through the fake BlueZ's socket BLUEZ; CORRUPT damages a
    byte of each file's second packet, DEAF ignores Cancel"""

    def __init__(self, card: Path, bluez: Path, corrupt: bool = False,
                 deaf: bool = False) -> None:
        self.card, self.bluez = card, bluez
        self.corrupt, self.deaf = corrupt, deaf
        self.sending = self.cancelled = False
        self.push: Push | None = None
        self.result, self.files = "ok", 0
        self.lines: list[str] = []

    def __call__(self, line: str, timeout: float) -> Reply:
        self.lines.append(line)
        if line == "bt stack push":
            p = self.push
            return Reply(True, [f"bt push {'sending' if self.sending else 'none'} {self.result} "
                                f"{self.files} {p.done if p else 0}/{p.size if p else 0}"
                                + (" sending" if self.sending else ""), "ok"])
        if line.startswith("bt stack send "):
            _, _, _, addr, path = line.split(" ", 4)
            assert addr == PC
            self.sending, self.cancelled = True, False
            threading.Thread(target=self.send, args=(path,), daemon=True).start()
        elif line == "keys L":
            self.cancelled = not self.deaf
        elif line != "bt stack on":
            return Reply(False, [f"err {line}"])
        return Reply(True, ["ok"])

    def send(self, path: str) -> None:
        local = self.card / path.lstrip("/")
        files = sorted(p for p in local.rglob("*") if p.is_file()) if local.is_dir() else [local]
        self.result, self.files = "ok", 0
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.connect(str(self.bluez))
            self.push = Push(s, lambda: self.cancelled)
            for f in files:
                folders = sent_folders(path, "/" + str(f.relative_to(self.card)))
                self.result = self.push.put(f.name, f.read_bytes(), self.corrupt, folders)
                self.files += 1
                if self.result != "ok":
                    break
            self.push.close()
        self.sending = False


# ---------------------------------------------------------------- fixtures

@contextlib.contextmanager
def fake_helper(tmp: Path, error: str = "") -> Generator[Path]:
    """pcreceive runs FAKE_HELPER (with this Python); yields the socket
    path the fake BlueZ listens on"""
    script = tmp / "fake_helper.py"
    script.write_text(FAKE_HELPER)
    sock = tmp / "bluez.sock"
    env = {"FAKE_BLUEZ_SOCKET": str(sock), "FAKE_BLUEZ_LOG": str(tmp / "bluez-fake.log"),
           "FAKE_BLUEZ_DEVICE": DEVICE_PATH, "FAKE_BLUEZ_ERROR": error}
    with (patch.object(pcreceive, "SYSTEM_PYTHON", sys.executable),
          patch.object(pcreceive, "HELPER", script), patch.dict(os.environ, env),
          own_use_lock()):
        yield sock


def own_use_lock() -> contextlib.AbstractContextManager[object]:
    """The receiver's use lock, not the adapter's: a test must not hold off
    a torture run's lend, nor fail during one"""
    return patch.object(pcreceive, "RADIO_USE", "test-bt-radio-use")


def short_tmp() -> tempfile.TemporaryDirectory[str]:
    """A directory whose socket paths fit sun_path"""
    return tempfile.TemporaryDirectory(prefix="arb", dir="/tmp")


# ---------------------------------------------------------------- the OBEX server

def test_a_file_is_refused_part_way() -> None:
    sent: list[bytes] = []
    s = ObexServer(sent.append, refuse_at=8)

    def put(body: bytes, final: bool, head: bytes = b"") -> bytes:
        return obex_packet(OP_PUT_FINAL if final else OP_PUT,
                           head + bytes_header(HI_END_OF_BODY if final else HI_BODY, body))
    s.on_data(obex_packet(OP_CONNECT, bytes([0x10, 0, 0xFF, 0xFF]))
              + put(b"12345", False, text_header(HI_NAME, "r.bin")) + put(b"678", False))
    assert [p[0] for p in sent] == [SUCCESS, CONTINUE, FORBIDDEN]
    assert (s.files[0].outcome, bytes(s.files[0].body)) == ("refused", b"12345678")
    s.on_data(put(b"ab", False, text_header(HI_NAME, "s.bin")) + put(b"c", True))
    assert [p[0] for p in sent[3:]] == [CONTINUE, SUCCESS] and s.files[1].outcome == "complete"


# ---------------------------------------------------------------- the helper, faked D-Bus

class DBusException(Exception):
    def get_dbus_name(self) -> str:
        return self.args[0]

    def get_dbus_message(self) -> str:
        return self.args[1]


class FakeBus:
    """The system bus: BlueZ's manager and root object, what is exported"""

    def __init__(self, fail: bool = False) -> None:
        self.fail = fail
        self.calls: list[tuple[Any, ...]] = []
        self.exported: dict[str, Any] = {}

    def get_object(self, name: str, path: str) -> Any:
        assert name == "org.bluez"
        return self if path == "/org/bluez" else types.SimpleNamespace(
            GetManagedObjects=lambda dbus_interface: {
                "/org/bluez/hci0/dev_X": {"org.bluez.Device1": {}},
                "/org/bluez/hci0": {"org.bluez.Adapter1": {"Address": PC, "Powered": True}}})

    def RegisterProfile(self, path: str, uuid: str, options: dict[str, Any]) -> None:
        self.calls.append(("register", path, uuid, options))
        if self.fail:
            raise DBusException("org.bluez.Error.NotPermitted", "UUID already registered")

    def UnregisterProfile(self, path: str) -> None:
        self.calls.append(("unregister", path))


class FakeLoop:
    """GLib.MainLoop: run() plays SCRIPT"""

    script: Callable[[FakeLoop], None] = staticmethod(lambda loop: None)
    stopped = False

    def run(self) -> None:
        type(self).script(self)

    def quit(self) -> None:
        self.stopped = True


class UInt16(int):
    pass


def fake_modules(watches: list[Any]) -> dict[str, types.ModuleType]:
    dbus = types.ModuleType("dbus")
    service = types.ModuleType("dbus.service")

    class Object:
        def __init__(self, bus: FakeBus, path: str) -> None:
            bus.exported[path] = self
    vars(service).update(Object=Object, method=lambda *a, **k: lambda f: f)
    mainloop, glib = types.ModuleType("dbus.mainloop"), types.ModuleType("dbus.mainloop.glib")
    vars(glib).update(DBusGMainLoop=lambda set_as_default: None)
    vars(dbus).update(service=service, mainloop=mainloop, UInt16=UInt16,
                      Interface=lambda obj, iface: obj,
                      exceptions=types.SimpleNamespace(DBusException=DBusException))
    gi, repository = types.ModuleType("gi"), types.ModuleType("gi.repository")
    vars(repository).update(GLib=types.SimpleNamespace(
        MainLoop=FakeLoop, PRIORITY_DEFAULT=0, IO_IN=1, IO_ERR=8, IO_HUP=16,
        unix_signal_add=lambda prio, sig, fn: watches.append(("signal", sig, fn)),
        io_add_watch=lambda fd, prio, cond, fn: watches.append(("io", fd, fn))))
    return {"dbus": dbus, "dbus.service": service, "dbus.mainloop": mainloop,
            "dbus.mainloop.glib": glib, "gi": gi, "gi.repository": repository}


def load_helper(watches: list[Any]) -> types.ModuleType:
    spec = importlib.util.spec_from_file_location("bluez_opp_under_test", HELPER)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules, fake_modules(watches)):
        spec.loader.exec_module(mod)
    return mod


def messages(s: socket.socket) -> list[tuple[str, list[int]]]:
    out = []
    s.setblocking(False)
    with contextlib.suppress(BlockingIOError):
        while True:
            data, fds, _, _ = socket.recv_fds(s, 1024, 4)
            out.append((data.decode(), fds))
    return out


def test_the_helper_registers_hands_over_and_unregisters() -> None:
    watches: list[Any] = []
    helper = load_helper(watches)
    bus = FakeBus()
    ours, theirs = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
    player, conn = socket.socketpair()

    class Fd:
        def take(self) -> int:
            return os.dup(conn.fileno())

    got: list[tuple[str, list[int]]] = []

    def script(loop: FakeLoop) -> None:
        (profile,) = bus.exported.values()
        profile.NewConnection(DEVICE_PATH, Fd(), {})
        profile.RequestDisconnection(DEVICE_PATH)
        got.extend(messages(ours))
        ours.close()                    # arb is done: the watch stops the loop
        (fd, stop), = [(w[1], w[2]) for w in watches if w[0] == "io"]
        assert fd == theirs.fileno()
        assert stop(fd, 1) is False
        assert loop.stopped
    with patch.object(FakeLoop, "script", staticmethod(script)), player, conn:
        assert helper.serve(bus, theirs, 9) == 0
        path = f"/org/rockbox/arb/opp{os.getpid()}"
        assert bus.calls == [
            ("register", path, "00001105-0000-1000-8000-00805f9b34fb",
             {"Name": "Object Push", "Role": "server", "Channel": 9,
              "RequireAuthentication": False, "RequireAuthorization": False,
              "AutoConnect": False}),
            ("unregister", path)]
        assert isinstance(bus.calls[0][3]["Channel"], UInt16)
        assert [m for m, _ in got] == [f"adapter /org/bluez/hci0 {PC} 1",
                                      f"registered {path} 9", f"connection {DEVICE_PATH}",
                                      f"disconnect {DEVICE_PATH}"]
        (fd,) = got[2][1]
        with socket.socket(fileno=fd) as handed:      # the connection's own socket
            handed.sendall(b"obex")
            assert player.recv(4) == b"obex"
        assert sorted(w[1] for w in watches if w[0] == "signal") == [2, 15]
    theirs.close()


def test_the_helper_says_why_registering_failed() -> None:
    helper = load_helper([])
    bus = FakeBus(fail=True)
    ours, theirs = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
    with ours, theirs:
        assert helper.serve(bus, theirs, 9) == 1
        assert [m for m, _ in messages(ours)][-1] == (
            "error org.bluez.Error.NotPermitted: UUID already registered")
        assert [c[0] for c in bus.calls] == ["register"]


# ---------------------------------------------------------------- the receiver

def test_the_receiver_takes_files_and_lets_the_helper_go() -> None:
    with short_tmp() as d:
        tmp = Path(d)
        data = bytes(range(256)) * 100
        with fake_helper(tmp) as bluez:
            async def go() -> Receiver:
                async with Receiver(tmp / "out", 9) as rx:
                    assert rx.address() == PC
                    assert [a.powered for a in rx.adapters] == [True, False]

                    def player() -> list[str]:
                        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
                            s.connect(str(bluez))
                            push = Push(s)
                            results = [push.put("a.bin", data), push.put("a.bin", b"x")]
                            push.close()
                            return results
                    assert await asyncio.to_thread(player) == ["ok", "ok"]
                    assert await rx.settle()
                return rx
            rx = asyncio.run(go())
        (link,) = rx.links
        assert link.device == PLAYER and not link.server.faults
        assert sorted(p.name for p in (tmp / "out/received").iterdir()) == ["a (1).bin", "a.bin"]
        assert (tmp / "out/received/a.bin").read_bytes() == data
        line = pcreceive.file_line(link.server.files[0])
        assert line.startswith("a.bin: 25600 bytes, complete,") and "KiB/s, sha256 " in line
        assert (tmp / "bluez-fake.log").read_text() == "unregistered\n"
        assert rx.proc is None


def test_pcreceive_runs_its_time_and_reports_each_file() -> None:
    with short_tmp() as d:
        tmp = Path(d)
        out = tmp / "out"
        with fake_helper(tmp) as bluez:
            def player() -> None:
                deadline = time.monotonic() + 5
                while not bluez.exists() and time.monotonic() < deadline:
                    time.sleep(0.02)
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
                    s.connect(str(bluez))
                    push = Push(s)
                    push.put("kept.txt", b"taken")
                    push.close()
            sender = threading.Thread(target=player)
            sender.start()
            rc = pcreceive.main(PcReceiveOptions(out=out, seconds=1.0, refuse_at=1 << 20))
            sender.join()
        assert rc == 0
        (line,) = (out / "files.txt").read_text().splitlines()
        assert line.startswith(f"{PLAYER}: kept.txt: 5 bytes, complete,")
        assert line.endswith("-> received/kept.txt")
        assert (out / "received/kept.txt").read_bytes() == b"taken"
        assert "RESULT: PASS  connections 1  files 1  complete 1" in (out / "peer.log").read_text()


def test_the_receiver_reports_a_failed_registration() -> None:
    with short_tmp() as d:
        tmp = Path(d)
        with fake_helper(tmp, error="org.bluez.Error.NotPermitted: UUID already registered"):
            async def go() -> None:
                async with Receiver(tmp / "out", 9):
                    raise AssertionError("registered")
            try:
                asyncio.run(go())
            except ReceiverError as e:
                assert "UUID already registered" in str(e)
            else:
                raise AssertionError("no error")


def test_the_helper_on_a_private_bus() -> None:
    """The real helper (system Python, dbus-python, GLib) against a fake
    BlueZ on a bus of its own: the options' D-Bus types, the socket handed
    over, and the profile unregistered when arb lets go"""
    python = pcreceive.SYSTEM_PYTHON
    if not shutil.which("dbus-daemon") or subprocess.run(
            [python, "-c", "import dbus, gi"], capture_output=True, check=False).returncode:
        raise Skip(f"no dbus-daemon, or {python} lacks dbus-python or PyGObject")
    with short_tmp() as d, contextlib.ExitStack() as stack:
        tmp = Path(d)
        bus = subprocess.Popen(["dbus-daemon", "--session", "--nofork", "--print-address=1",
                                f"--address=unix:path={tmp}/bus"], stdout=subprocess.PIPE,
                               text=True)
        stack.callback(bus.wait)
        stack.callback(bus.terminate)
        assert bus.stdout is not None
        env = {"DBUS_SYSTEM_BUS_ADDRESS": bus.stdout.readline().strip()}
        stack.enter_context(patch.dict(os.environ, env))
        stack.enter_context(own_use_lock())
        listener = stack.enter_context(socket.socket(socket.AF_UNIX, socket.SOCK_STREAM))
        listener.bind(str(tmp / "player.sock"))
        listener.listen()
        (tmp / "fake_bluez.py").write_text(FAKE_BLUEZ_DBUS)
        log = tmp / "bluez.log"
        bluez = subprocess.Popen([python, "-I", str(tmp / "fake_bluez.py"), str(log),
                                  str(tmp / "player.sock")], stdout=subprocess.PIPE, text=True)
        stack.callback(bluez.wait, 10)
        stack.callback(bluez.terminate)
        assert bluez.stdout is not None and bluez.stdout.readline().strip() == "ready"

        async def go() -> Receiver:
            async with Receiver(tmp / "out", 9) as rx:
                assert rx.address() == PC

                def player() -> str:
                    s, _ = listener.accept()
                    with s:
                        push = Push(s)
                        result = push.put("p.txt", b"over the bus")
                        push.close()
                        return result
                assert await asyncio.to_thread(player) == "ok"
                assert await rx.settle()
            return rx
        rx = asyncio.run(go())
        assert bluez.wait(10) == 0      # it quits once unregistered
        assert log.read_text().splitlines() == [
            "register 00001105-0000-1000-8000-00805f9b34fb AutoConnect=0:Boolean "
            "Channel=9:UInt16 Name=Object Push:String RequireAuthentication=0:Boolean "
            "RequireAuthorization=0:Boolean Role=server:String", "unregister"]
        assert rx.links[0].device == PLAYER
        assert (tmp / "out/received/p.txt").read_bytes() == b"over the bus"


# ---------------------------------------------------------------- the player scenario

def opts(out: Path, cases: list[str] | None = None) -> OppReceiveAirOptions:
    return OppReceiveAirOptions(out=out, player=PLAYER, cases=cases or [], size=3000,
                                big=200 << 10, at=50 << 10)


def scenario(tmp: Path, player: Callable[[Path, Path], FakePlayer],
             cases: list[str] | None = None) -> tuple[int, str, FakePlayer]:
    card = tmp / "card"
    card.mkdir()
    o = opts(tmp / "out", cases)
    with fake_helper(tmp) as bluez, patch.object(oppreceiveair, "POLL_S", 0.1):
        fake = player(card, bluez)
        rc = oppreceiveair.main(o, fake, lambda: contextlib.nullcontext(card),
                                contextlib.nullcontext)
    return rc, (o.out / "cases.txt").read_text(), fake


def test_status_lines() -> None:
    s = oppreceiveair.parse_status("bt stack push\nbt push sending ok 1 4096/204800 sending\nok")
    assert s is not None and (s.state, s.result, s.files, s.done, s.size, s.sending) == (
        "sending", "ok", 1, 4096, 204800, True)
    s = oppreceiveair.parse_status("bt push none cancelled 1 0/0")
    assert s is not None and (s.result, s.sending) == ("cancelled", False)
    assert oppreceiveair.parse_status("err bt") is None


def test_the_files_go_on_the_card_alone() -> None:
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        old = tmp / "card" / oppreceiveair.CARD_DIR / "old.bin"
        old.parent.mkdir(parents=True)
        old.write_bytes(b"left over")
        sources, cases = oppreceiveair.plan(opts(tmp / "out", ["folder", "cancel"]))
        oppreceiveair.stage(tmp / "card", sources)
        root = tmp / "card" / oppreceiveair.CARD_DIR
        assert sorted(str(p.relative_to(root)) for p in root.rglob("*") if p.is_file()) == [
            "big.bin", "folder/a.bin", "folder/sub/b.bin", "folder/sub/deeper/c.bin", "one.bin"]
        assert (root / "folder" / oppreceiveair.FOLDER_EMPTY).is_dir()
        assert [(c.name, c.path, c.want) for c in cases] == [
            ("folder", "/arb-oppreceive/folder", "ok"),
            ("cancel", "/arb-oppreceive/big.bin", "cancelled")]
        assert (root / "big.bin").stat().st_size == 200 << 10


def test_every_case_passes_with_a_good_player() -> None:
    with short_tmp() as d:
        rc, text, fake = scenario(Path(d), FakePlayer)
        assert rc == 0, text
        for case in ("one", "big", "folder", "decline", "refuse", "cancel"):
            assert f"case {case}: PASS" in text, text
        assert "case cancel: PASS; player cancelled, 1 file(s)" in text
        assert "case folder: PASS; player ok, 3 file(s)" in text
        assert fake.lines.count("keys L") == 1
        received = Path(d) / "out/received"
        assert sorted(p.name for p in received.iterdir()) == [
            "a.bin", "b.bin", "big.bin", "c.bin", "one.bin"]


def test_damage_and_a_deaf_cancel_fail() -> None:
    with short_tmp() as d:
        rc, text, _ = scenario(Path(d), lambda card, bluez: FakePlayer(card, bluez,
                                                                       corrupt=True),
                               ["big"])
        assert rc == 1 and "big.bin: differs: " in text, text
    with short_tmp() as d:
        rc, text, _ = scenario(Path(d), lambda card, bluez: FakePlayer(card, bluez, deaf=True),
                               ["cancel"])
        assert rc == 1 and "the player says ok, not cancelled" in text, text
        assert "big.bin: complete, not aborted once" in text and "no Abort came" in text
