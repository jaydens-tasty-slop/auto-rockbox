"""Target.check_settings: a run's --set refused when the image would ignore
it, before any device call (the dev config once took bluetooth=on without a
word and left the radio off)."""

from __future__ import annotations

import tempfile
from collections.abc import Mapping
from pathlib import Path

from auto_rockbox.suites.soak import SoakSuite
from auto_rockbox.target import RunConfigError
from auto_rockbox.targets.yp3 import Yp3
from auto_rockbox.workspace import Workspace

from .test_elf import one_segment

LOADED = b"bluetooth\0speaker\0usb\0"


def refused(t: Yp3, image: Path, settings: Mapping[str, str], why: str) -> None:
    try:
        t.check_settings(image, settings)
    except RunConfigError as e:
        assert why in str(e), (why, str(e))
    else:
        raise AssertionError(f"{settings} taken")


def test_keys_the_image_reads() -> None:
    """A key is taken when the image loads its name (an ELF's segments, a
    raw image whole); one only in an ELF's other bytes (symbols, debug
    strings) is not read at run time; no settings: the image is not read"""
    t = Yp3(Workspace(Path("/nonexistent")))
    with tempfile.TemporaryDirectory() as tmp:
        elf = Path(tmp) / "rockbox.elf"
        elf.write_bytes(one_segment(0x10000000, LOADED) + b"prof\0")
        t.check_settings(elf, {"bluetooth": "off", "speaker": "0", "usb": "storage"})
        refused(t, elf, {"speakr": "0"}, "--set speakr: rockbox.elf reads no such run setting")
        refused(t, elf, {"prof": "1"}, "--set prof: rockbox.elf reads no such")
        raw = Path(tmp) / "rockbox.bin"
        raw.write_bytes(b"\xff" * 8 + LOADED)
        t.check_settings(raw, {"speaker": "0"})
        refused(t, raw, {"vcore": "1"}, "reads no such run setting")
        gone = Path(tmp) / "gone.elf"
        t.check_settings(gone, {})
        refused(t, gone, {"speaker": "0"}, "No such file")


def test_values_the_dev_shell_takes() -> None:
    """A shared dev-shell setting's value outside its set is refused:
    bluetooth=on (the dev config only holds the radio off) says that
    torture takes it; bluetooth=card leaves the card's setting"""
    t = Yp3(Workspace(Path("/nonexistent")))
    with tempfile.TemporaryDirectory() as tmp:
        elf = Path(tmp) / "rockbox.elf"
        elf.write_bytes(one_segment(0x10000000, LOADED))
        t.check_settings(elf, {"bluetooth": "card", "usb": "1"})
        refused(t, elf, {"bluetooth": "on"},
                "--set bluetooth=on: bluetooth takes off|card; torture takes bluetooth=on")
        refused(t, elf, {"usb": "yes"}, "--set usb=yes: usb takes 0|1|storage")
        # soak boots take only what the dev config carries: refused at once
        try:
            SoakSuite(t, elf, False, {"bluetooth": "on"})
        except RunConfigError:
            pass
        else:
            raise AssertionError("soak took bluetooth=on")
        SoakSuite(t, elf, False, {"bluetooth": "off"})
