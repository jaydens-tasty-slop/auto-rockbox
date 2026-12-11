"""Download mode's device choice: every Actions boot ROM is 10d6:10d6, so
two players at once are refused unless the target pins its port. No device
is touched (a fake sysfs)."""

from __future__ import annotations

import tempfile
from pathlib import Path
from unittest import mock

from auto_rockbox import usbport
from auto_rockbox.targets.ts17 import Ts17, adfu
from auto_rockbox.usbport import Port, PortError
from auto_rockbox.workspace import Workspace


def _sysfs(root: Path, devices: dict[str, tuple[str, str, str]]) -> None:
    for name, (vid, pid, devnum) in devices.items():
        d = root / name
        d.mkdir()
        (d / "idVendor").write_text(vid + "\n")
        (d / "idProduct").write_text(pid + "\n")
        (d / "devnum").write_text(devnum + "\n")
        (d / "bConfigurationValue").write_text("1\n")


def test_two_boot_roms() -> None:
    with tempfile.TemporaryDirectory() as tmp, mock.patch.object(usbport, "SYSFS", Path(tmp)):
        _sysfs(Path(tmp), {"1-7": ("10d6", "10d6", "12"), "1-8": ("10d6", "10d6", "15"),
                           "1-3": ("1209", "0003", "4")})
        adfu.use_port(lambda: None)
        try:
            adfu.present()
        except PortError as e:
            assert "1-7, 1-8" in str(e) and "usb_port" in str(e), e
        else:
            raise AssertionError("two boot ROMs, unpinned, were not refused")
        adfu.use_port(lambda: "1-8")
        assert adfu.present() == Port("1-8", "15", "")
        adfu.use_port(lambda: "2-1")
        assert adfu.present() is None
        adfu.use_port(lambda: None)
        (Path(tmp) / "1-7" / "idProduct").write_text("1101\n")    # the other one left
        assert adfu.present() == Port("1-8", "15", "")


def test_port_from_config() -> None:
    t = Ts17(Workspace(Path("/w"), {"targets": {"ts17": {"usb_port": "1-8"}}}))
    assert adfu.pinned() == "1-8"
    assert t.lock().path.name == "auto-rockbox-usb-1-8.lock"
    t = Ts17(Workspace(Path("/w"), {"targets": {"ts17": {"lock": "ts17dev.lock"}}}))
    assert adfu.pinned() is None
    assert t.lock().path.name == "ts17dev.lock"
