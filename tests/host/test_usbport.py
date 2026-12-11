"""Which USB device is the player's (usbport): a fake sysfs tree, fake
pyusb devices and lock files in a temporary directory, so no device (and no
real lease) is touched."""

from __future__ import annotations

import contextlib
import io
import struct
import tempfile
import unittest
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from unittest import mock

from auto_rockbox import recovery_request, usbport
from auto_rockbox.commands import fnb58 as fnb58_cmd
from auto_rockbox.lock import lease, leased_to
from auto_rockbox.registry import Context
from auto_rockbox.shell import NoShell, Shell
from auto_rockbox.target import Lcd, RunRequest, Target
from auto_rockbox.targets.yp3 import Yp3
from auto_rockbox.targets.yp3 import commands as yp3_commands
from auto_rockbox.usbport import Port, PortError, UsbDevice
from auto_rockbox.workspace import Workspace
from tests.torture.fakes import Clock, fast

SL6801, SL6806 = "20201111000001", "20220320000001"     # their boot ROMs' iSerials


def device(d: Path, ids: str, devnum: str, serial: str = "", product: str = "", *,
           hub: bool = False, interfaces: tuple[str, ...] = ("ff",)) -> None:
    """A USB device's sysfs directory D, with its interfaces (their classes);
    none: the kernel could not configure it (an empty bConfigurationValue)"""
    d.mkdir()
    vid, pid = ids.split(":")
    for attr, value in (("idVendor", vid), ("idProduct", pid), ("devnum", devnum),
                        ("serial", serial), ("product", product),
                        ("bDeviceClass", "09" if hub else "00")):
        if value:
            (d / attr).write_text(value + "\n")
    (d / "bConfigurationValue").write_text("1\n" if interfaces else "\n")
    for n, cls in enumerate(interfaces):
        i = d / f"{d.name}:1.{n}"
        i.mkdir()
        (i / "bInterfaceClass").write_text(cls + "\n")


def node(link: Path, target: Path) -> None:
    """A class device LINK (a tty, a disk) of the device at TARGET"""
    target.mkdir(parents=True)
    link.symlink_to(target)


class Bench(unittest.TestCase):
    """Two SL6801 ROMs, an SL6806 ROM, a running player with its serial port,
    another as a USB disk, a third the kernel could not configure, a hub; a
    serial port that is not USB"""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        root, ttys, blocks, uuids, locks = (base / n for n in ("usb", "tty", "block", "uuid",
                                                                "tmp"))
        for d in (root, ttys, blocks, uuids, locks):
            d.mkdir()
        device(root / "5-3.1", "301a:2800", "11", SL6801)
        device(root / "5-3.2", "301a:2800", "12", SL6806, "USB Boot")
        device(root / "5-3.3", "301a:2800", "13", SL6801)
        device(root / "5-3.4", "1209:0001", "14", "", "Rockbox media player",
               interfaces=("02", "0a"))
        device(root / "5-3.10", "1209:0003", "20", "", "Rockbox media player",
               interfaces=("08",))
        device(root / "5-3.6", "1209:0003", "21", "", "Rockbox media player", interfaces=())
        device(root / "5-3", "05e3:0610", "2", hub=True, interfaces=("09",))
        (root / "5-3.1:1.0").mkdir()            # an interface's own entry: no IDs
        (root / "usb5").mkdir()                 # a root hub: not a port
        (root / "usb5" / "idVendor").write_text("1d6b\n")
        node(ttys / "ttyACM1", root / "5-3.4" / "5-3.4:1.0" / "tty" / "ttyACM1")
        node(ttys / "ttyACM0", base / "platform" / "tty" / "ttyACM0")
        node(blocks / "sdb", root / "5-3.10" / "5-3.10:1.0" / "host7" / "target7:0:0"
             / "7:0:0:0" / "block" / "sdb")
        part = root / "5-3.10" / "5-3.10:1.0" / "host7" / "target7:0:0" / "7:0:0:0" / "block" \
            / "sdb" / "sdb1"
        part.mkdir()
        (part / "partition").write_text("1\n")
        (part / "dev").write_text("8:17\n")
        udev = root.parent / "udev"
        udev.mkdir()
        (udev / "b8:17").write_text("S:disk/by-uuid/BBE0-E65F\nE:ID_FS_TYPE=vfat\n")
        node(blocks / "nvme0n1", base / "pci" / "nvme0n1")
        (uuids / "BBE0-E65F").symlink_to("../../sdb1")
        for patch in (mock.patch.object(usbport, "SYSFS", root),
                      mock.patch.object(usbport, "TTYS", ttys),
                      mock.patch.object(usbport, "BLOCKS", blocks),
                      mock.patch.object(usbport, "BY_UUID", uuids),
                      mock.patch.object(usbport, "UDEV_DATA", udev),
                      mock.patch.object(tempfile, "tempdir", str(locks))):
            patch.start()
            self.addCleanup(patch.stop)
        self.root = root

    def test_pinned(self) -> None:
        assert usbport.find(0x301A, 0x2800, port="5-3.1") == Port("5-3.1", "11", SL6801)
        assert usbport.find(0x301A, 0x2800, port="5-3.1", serial=SL6801) \
            == Port("5-3.1", "11", SL6801)
        assert usbport.find(0x1209, 0x0001, port="5-3.4") == Port("5-3.4", "14", "")

    def test_pinned_other_serial(self) -> None:
        with self.assertRaises(PortError) as e:
            usbport.find(0x301A, 0x2800, port="5-3.2", serial=SL6801)
        assert str(e.exception) == (f"USB port 5-3.2 has 301a:2800 (USB Boot) serial {SL6806}, "
                                    f"not {SL6801}: another chip's ROM"), e.exception
        with self.assertRaises(PortError) as e:
            usbport.find(0x1209, 0x0001, port="5-3.4", serial=SL6801)
        assert "serial none" in str(e.exception), e.exception

    def test_pinned_absent(self) -> None:
        assert usbport.find(0x301A, 0x2800, port="5-3.9", serial=SL6801) is None
        # the player there in another mode is not the device asked for
        assert usbport.find(0x301A, 0x2800, port="5-3.4", serial=SL6801) is None
        assert usbport.find(0x301A, 0x2800, port="5-3.1:1.0") is None

    def test_unpinned_single(self) -> None:
        assert usbport.find(0x1209, 0x0001) == Port("5-3.4", "14", "")
        assert usbport.find(0x1209, 0x0003) == Port("5-3.10", "20", "")
        assert usbport.find(0x10D6, 0x10D6) is None

    def test_unpinned_two(self) -> None:
        with self.assertRaises(PortError) as e:
            usbport.find(0x301A, 0x2800)
        assert "5-3.1, 5-3.2, 5-3.3" in str(e.exception), e.exception
        assert "usb_port" in str(e.exception), e.exception
        with self.assertRaises(PortError) as e:
            usbport.find(0x301A, 0x2800, serial=SL6801)
        assert "on USB ports 5-3.1, 5-3.3:" in str(e.exception), e.exception

    def test_serial_filter(self) -> None:
        assert usbport.find(0x301A, 0x2800, serial=SL6806) == Port("5-3.2", "12", SL6806)
        assert usbport.find(0x301A, 0x2800, serial="20990101000001") is None

    def test_node(self) -> None:
        assert Port("5-3.1", "11", SL6801).node == Path("/dev/bus/usb/005/011")

    def test_target(self) -> None:
        pinned = Player(Workspace(self.root, {"targets": {"player": {"usb_port": "5-3.2"}}}))
        assert pinned.usb_port == "5-3.2"
        assert pinned.lock().path.name == "auto-rockbox-usb-5-3.2.lock"
        with self.assertRaises(PortError) as e:
            pinned.usb_device(0x301A, 0x2800)
        assert "another chip's ROM" in str(e.exception), e.exception
        with mock.patch.object(usbport, "open", lambda p: p):
            moved = Player(Workspace(self.root, {"targets": {"player": {"usb_port": "5-3.3"}}}))
            assert moved.usb_device(0x301A, 0x2800) == Port("5-3.3", "13", SL6801)
            unpinned = Player(Workspace(self.root, {"targets": {"player": {"lock": "x.lock"}}}))
            assert unpinned.usb_port is None and unpinned.lock().path.name == "x.lock"
            with self.assertRaises(PortError) as e:
                unpinned.usb_device(0x301A, 0x2800)        # two of its serial on the bus
            assert "more than one" in str(e.exception), e.exception
            with self.assertRaises(PortError) as e:
                moved.usb_device(0x10D6, 0x10D6)
            assert str(e.exception) == "10d6:10d6 is not on USB port 5-3.3", e.exception
            with self.assertRaises(PortError) as e:
                unpinned.usb_device(0x10D6, 0x10D6)
            assert str(e.exception) == "10d6:10d6 is not connected", e.exception

    def test_tty(self) -> None:
        assert usbport.owner(usbport.TTYS / "ttyACM1") == "5-3.4"
        assert usbport.owner(usbport.TTYS / "ttyACM0") is None
        assert usbport.tty(0x1209, 0x0001) == "/dev/ttyACM1"
        assert usbport.tty(0x1209, 0x0001, port="5-3.4") == "/dev/ttyACM1"
        assert usbport.tty(0x1209, 0x0001, port="5-3.3") is None
        assert usbport.tty(0x1209, 0x0003) is None
        sh = Shell("player", "1209", "0001", usb_port=lambda: "5-3.4")
        assert sh.port() == "/dev/ttyACM1"
        elsewhere = Shell("player", "1209", "0001", usb_port=lambda: "5-3.9")
        assert elsewhere.tty() is None
        with self.assertRaises(NoShell) as e:
            elsewhere.port()
        assert "1209:0001 on USB port 5-3.9" in str(e.exception), e.exception

    def test_devices(self) -> None:
        got = usbport.devices()
        assert [d.name for d in got] == ["5-3", "5-3.1", "5-3.2", "5-3.3", "5-3.4", "5-3.6",
                                         "5-3.10"]
        hub, player, disk = got[0], got[4], got[6]
        assert not got[5].configured and got[5].classes == frozenset()
        assert hub.hub and hub.classes == {"09"} and hub.ids == "05e3:0610"
        assert player == UsbDevice("5-3.4", "1209:0001", "Rockbox media player", "", False,
                                   frozenset({"02", "0a"}), ("/dev/ttyACM1",), ())
        assert disk.disks == (("/dev/sdb", ""), ("/dev/sdb1", "BBE0-E65F")), disk
        assert disk.filesystems == (("/dev/sdb1", "vfat"),), "the whole disk has no filesystem"
        assert got[2].product == "USB Boot" and got[2].serial == SL6806

    def test_meter(self) -> None:
        ws = Workspace(self.root, {"fnb58": {"port": "5-3.6"},
                                   "targets": {"player": {"usb_port": "5-3.2"}}})
        t = Player(ws)
        assert usbport.meter(Workspace(self.root)) is None
        assert usbport.meter(ws) == usbport.Meter("5-3.6", None)
        assert t.usb_port == "5-3.2"
        with lease(usbport.METER, player="player") as held:
            assert held.path.read_text().splitlines()[1] == "player player"
            assert leased_to(usbport.METER) == "player"
            assert usbport.meter(ws) == usbport.Meter("5-3.6", "player")
            assert t.usb_port == "5-3.6"
            assert t.lock().path.name == "auto-rockbox-usb-5-3.6.lock"
        # the file stays behind, held by no one: the player's own pin again
        assert "player player" in held.path.read_text()
        assert leased_to(usbport.METER) is None and t.usb_port == "5-3.2"
        with lease(usbport.METER, player="other"):
            assert t.usb_port == "5-3.2"
        with lease(usbport.METER):
            assert leased_to(usbport.METER) is None and t.usb_port == "5-3.2"
        # `arb fnb58 log --player yp3`
        yp3 = Yp3(Workspace(self.root, ws.data | {"targets": {"yp3": {"usb_port": "5-3.1"}}}))
        with fnb58_cmd._lease(Context(ws), "yp3"):
            assert yp3.usb_port == "5-3.6", yp3.usb_port
        # boards sharing the yp3 target: only the named one moves
        s_ws = {"targets": {"yp3": {"usb_port": "5-3.3", "player": "yp3-s"}}}
        yp3s = Yp3(Workspace(self.root, ws.data | s_ws))
        with fnb58_cmd._lease(Context(ws), "yp3-s"):
            assert yp3s.usb_port == "5-3.6" and yp3.usb_port == "5-3.1"
        with fnb58_cmd._lease(Context(ws), "yp3"):
            assert yp3s.usb_port == "5-3.3"
        assert yp3.usb_port == "5-3.1", yp3.usb_port
        # a name no target here has (another workspace's player): a note, no move
        with fnb58_cmd._lease(Context(ws), "nosuch"):
            assert yp3.usb_port == "5-3.1" and yp3s.usb_port == "5-3.3"

    def test_stuck(self) -> None:
        assert usbport.stuck("5-3.6") == Port("5-3.6", "21", "")
        assert usbport.stuck("5-3.4") is None                  # configured
        assert usbport.stuck("5-3.9") is None                  # nothing there
        assert usbport.find(0x1209, 0x0003, port="5-3.6") is None
        assert usbport.find(0x1209, 0x0003) == Port("5-3.10", "20", "")

    def test_revive(self) -> None:
        conf = self.root / "5-3.6" / "bConfigurationValue"
        opened: list[object] = []
        calls: list[tuple[int, int, object]] = []

        def os_open(path: object, flags: int) -> int:
            opened.append(path)
            return 7

        def ioctl(fd: int, request: int, arg: object) -> None:
            calls.append((fd, request, arg))
            if request == usbport.USBDEVFS_SETCONFIGURATION and configures:
                conf.write_text("1\n")

        stuck = usbport.stuck("5-3.6")
        assert stuck is not None
        with (mock.patch.object(usbport.os, "open", os_open),
              mock.patch.object(usbport.os, "close", lambda fd: None),
              mock.patch.object(usbport.fcntl, "ioctl", ioctl),
              mock.patch.object(usbport, "REVIVE_S", 0.0)):
            configures = False
            assert not usbport.revive(stuck)
            configures = True
            assert usbport.revive(stuck)
        assert opened == [Path("/dev/bus/usb/005/021")] * 2
        assert calls[:2] == [(7, 0x5514, 0), (7, 0x80045505, struct.pack("I", 1))], calls
        assert usbport.stuck("5-3.6") is None

    def test_one_revive_per_wait(self) -> None:
        """The dev shell's wait after a boot (`arb yp3 run --usb`): the stuck
        device on the pinned port gets one revive, then the wait gives up"""
        revived: list[Port] = []

        def revive(p: Port, config: int = 1) -> bool:
            revived.append(p)
            return True                 # configured, yet no serial port came

        pinned = Yp3(Workspace(self.root, {"targets": {"yp3": {"usb_port": "5-3.6"}}}))
        err = io.StringIO()
        with (mock.patch.object(usbport, "revive", revive), fast(Clock()),
              contextlib.redirect_stderr(err)):
            assert yp3_commands._shell_port(pinned, 30) is None
            assert usbport.Deadline(0.0, None).passed()        # unpinned: never
        assert revived == [Port("5-3.6", "21", "")]
        assert err.getvalue() == ("5-3.6 present but unconfigured: reset + set config 1 -> "
                                  "configured\n"), err.getvalue()

    def test_recovery_request(self) -> None:
        sent = FakeDevice(5, (3, 4), 14)
        with mock.patch.object(usbport, "open", lambda p: sent):
            assert recovery_request.present("0001", port="5-3.4")
            assert not recovery_request.present("0001", port="5-3.3")
            assert not recovery_request.present("0002")
            recovery_request.request_recovery("0001", port="5-3.4")
            assert sent.requests == [(0x40, 0x52, 0x5242, 0x5243, None)]
            with self.assertRaises(recovery_request.RecoveryRequestError) as e:
                recovery_request.request_recovery("0001", port="5-3.3")
            assert str(e.exception) == "no 1209:0001 on USB port 5-3.3", e.exception


class Player(Target):
    name = "player"
    summary = "a test target"
    lcd = Lcd(128, 160)
    key_letters = "UDLRS"
    rom_serial = SL6801

    def launch(self, req: RunRequest) -> None:
        raise NotImplementedError

    def wait_return(self, deadline: float, tick: Callable[[], None]) -> bool:
        raise NotImplementedError

    def read_log(self, elf: Path | None = None) -> str:
        raise NotImplementedError


@dataclass
class FakeDevice:
    bus: int
    port_numbers: tuple[int, ...] | None
    address: int
    requests: list[tuple[object, ...]] = field(default_factory=list)

    def ctrl_transfer(self, *request: object, timeout: int) -> None:
        self.requests.append(request)


class Open(unittest.TestCase):
    """open() picks the device by port and device number, as pyusb lists them"""

    def test_open(self) -> None:
        devices = [FakeDevice(5, None, 1), FakeDevice(5, (3, 1), 11), FakeDevice(5, (3, 2), 12),
                   FakeDevice(1, (3, 1), 4)]

        def find(custom_match: Callable[[Any], bool]) -> FakeDevice | None:
            return next((d for d in devices if custom_match(d)), None)

        with mock.patch.object(usbport.usb.core, "find", find):
            assert usbport.open(Port("5-3.2", "12", SL6806)) is devices[2]
            assert usbport.open(Port("1-3.1", "4", "")) is devices[3]
            with self.assertRaises(PortError) as e:
                usbport.open(Port("5-3.1", "10", SL6801))     # re-enumerated since
            assert "5-3.1" in str(e.exception), e.exception


if __name__ == "__main__":
    unittest.main()
