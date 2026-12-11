"""Which USB device is the player's (usbport): a fake sysfs tree and fake
pyusb devices, so no device is touched."""

from __future__ import annotations

import tempfile
import unittest
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from unittest import mock

from auto_rockbox import usbport
from auto_rockbox.target import Lcd, RunRequest, Target
from auto_rockbox.usbport import Port, PortError
from auto_rockbox.workspace import Workspace

SL6801, SL6806 = "20201111000001", "20220320000001"     # their boot ROMs' iSerials


def device(d: Path, ids: str, devnum: str, serial: str = "", product: str = "") -> None:
    """A USB device's sysfs directory D"""
    d.mkdir()
    vid, pid = ids.split(":")
    for attr, value in (("idVendor", vid), ("idProduct", pid), ("devnum", devnum),
                        ("serial", serial), ("product", product)):
        if value:
            (d / attr).write_text(value + "\n")


class Bench(unittest.TestCase):
    """Two SL6801 ROMs, an SL6806 ROM, a running player and a hub"""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        device(root / "5-3.1", "301a:2800", "11", SL6801)
        device(root / "5-3.2", "301a:2800", "12", SL6806, "USB Boot")
        device(root / "5-3.3", "301a:2800", "13", SL6801)
        device(root / "5-3.4", "1209:0001", "14", "", "Rockbox media player")
        device(root / "5-3", "05e3:0610", "2")
        (root / "5-3.1:1.0").mkdir()            # an interface: no IDs of its own
        patch = mock.patch.object(usbport, "SYSFS", root)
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
