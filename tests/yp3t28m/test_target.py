"""The Yp3T28m class: the YP3's transport with the T28M's panel and keys.
No device is touched."""

from __future__ import annotations

import importlib
from pathlib import Path

from auto_rockbox import registry
from auto_rockbox.keys import KeyScriptError
from auto_rockbox.targets.yp3 import Yp3
from auto_rockbox.targets.yp3t28m import Yp3T28m
from auto_rockbox.workspace import Workspace


def _target(conf: dict | None = None) -> Yp3T28m:
    return Yp3T28m(Workspace(Path("/w"), {"paths": {"build": "out"}, **(conf or {})}))


def test_registered() -> None:
    importlib.import_module("auto_rockbox.commands")
    assert registry.targets()["yp3t28m"] is Yp3T28m
    assert issubclass(Yp3T28m, Yp3)
    yp3, t28m = registry.commands_for(Yp3), registry.commands_for(Yp3T28m)
    for name in ("run", "log", "fault", "rom", "read-flash", "pmu", "stock", "profile", "keys"):
        assert name in t28m, name
        assert name in yp3, name
    assert registry.commands_for(Yp3T28m)["rom"].fn is registry.commands_for(Yp3)["rom"].fn


def test_lcd() -> None:
    """The panel is 240x320, and shot reads rows of 480 bytes (the YP3's 256
    would never be complete)"""
    assert (Yp3T28m.lcd.width, Yp3T28m.lcd.height) == (240, 320)
    assert Yp3T28m.lcd.format == Yp3.lcd.format == "rgb565-swapped"
    assert (Yp3.lcd.width, Yp3.lcd.height) == (128, 160)
    assert 2 * Yp3T28m.lcd.width == 480


def test_capabilities() -> None:
    assert Yp3T28m.capabilities == Yp3.capabilities | {"touch"}
    assert "framebuffer" not in Yp3T28m.capabilities


def test_key_scripts() -> None:
    t = _target()
    for ok in ("9000 B S M V v B+", "BM", "S* V+++", "@120:160", "@120:300>120:40+ 500 @5:5"):
        t.check_keys(ok)
    for bad in ("U", "D L R", "b", "P", "@240:10", "@10:320"):
        try:
            t.check_keys(bad)
        except KeyScriptError:
            continue
        raise AssertionError(f"{bad!r} passed")


def test_config_section() -> None:
    """Its settings are [targets.yp3t28m]; [targets.yp3] is another player's"""
    t = _target({"targets": {"yp3": {"elf": "/yp3.elf"},
                             "yp3t28m": {"usb_port": "5-3.1.2", "player": "yp3-t28m"}}})
    assert t.usb_port == "5-3.1.2"
    assert t.default_elf == Path("/w/out/yp3t28m/rockbox.elf")
    other = _target({"targets": {"yp3t28m": {"elf": "/x.elf"}}})
    assert other.default_elf == Path("/x.elf")
    assert Yp3(Workspace(Path("/w"), {"paths": {"build": "out"}})).default_elf == \
        Path("/w/out/yp3/rockbox.elf")


def test_locks_and_ids() -> None:
    t = _target()
    assert t.lock().path.name == "auto-rockbox-yp3t28m.lock"
    assert t.shell().vid == "1209" and t.shell().pid == Yp3.usb_product == "0001"
    assert t.rom_serial == Yp3.rom_serial and t.dev_dir == "/yp3dev"
