"""The TS28's torture suite offline: the TS17's scenarios, in its own dev
folder, Bluetooth off at boot. No device is touched."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from auto_rockbox import engine
from auto_rockbox.suites import rockbox_torture as rt
from auto_rockbox.suites import torture as gen
from auto_rockbox.targets.ts28 import Ts28
from auto_rockbox.targets.ts28.torture import Ts28Torture
from auto_rockbox.workspace import Workspace
from tests.ts17.test_torture import SHARED


def test_registered_from_the_package() -> None:
    # a fresh interpreter, loading the targets as the command line does (this
    # file's own import of Ts28Torture would register it either way)
    code = ("import auto_rockbox.targets\n"
            "from auto_rockbox.suites import torture\n"
            "print(torture.suite_class('ts28').__name__)")
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                         check=True).stdout
    assert out.strip() == "Ts28Torture", out


def test_suite_for_ts28() -> None:
    assert gen.suite_class("ts28") is Ts28Torture
    s = Ts28Torture(Ts28(Workspace(Path("/nonexistent"))), Path("x.elf"))
    assert set(engine.scenarios_for(s)) == SHARED
    assert s.boot_request().settings == {"bluetooth": "off"}


def test_ts28_card_paths() -> None:
    s = Ts28Torture(Ts28(Workspace(Path("/nonexistent"))), Path("x.elf"))
    assert s.card_path("t_sleep.cfg") == "/ts28test/t_sleep.cfg"
    assert s.tone == "/ts28test/tone.mp3"
    assert set(s.cfgs()) == set(rt.CFGS)
