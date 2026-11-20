"""The TS28's torture suite offline: the TS17's scenarios, its speaker's and its
alarm wake's, in its own dev folder, Bluetooth off at boot. No device is touched."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from unittest import mock

from auto_rockbox import engine
from auto_rockbox.suites import rockbox_torture as rt
from auto_rockbox.suites import torture as gen
from auto_rockbox.targets.ts28 import Ts28
from auto_rockbox.targets.ts28.torture import Ts28Torture
from auto_rockbox.workspace import Workspace
from tests.ts17.test_torture import LARK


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
    # AMP, ALARM_WAKE, HOME_ANYWHERE
    assert set(engine.scenarios_for(s)) == LARK | {"amp", "wake", "homeonce", "homedeep"}
    assert s.boot_request().settings == {"bluetooth": "off"}


def test_ts28_card_paths() -> None:
    s = Ts28Torture(Ts28(Workspace(Path("/nonexistent"))), Path("x.elf"))
    assert s.card_path("t_sleep.cfg") == "/ts28test/t_sleep.cfg"
    assert s.tone == "/ts28test/tone.mp3"
    assert set(s.cfgs()) == set(rt.CFGS)


def test_ts28_keys() -> None:
    """The scenarios' pad keys as the TS28's; waits and touches as they are"""
    s = Ts28Torture(Ts28(Workspace(Path("/nonexistent"))), Path("x.elf"))
    assert s.player_keys("UL 500 U S+ D++ SU* @1:2>3:4+ 300 L R+ S") == \
        "B+ 500 V M v++ SV* @1:2>3:4+ 300 B S S"
    assert set(s.player_keys(" ".join(rt.MONKEY_KEYS + rt.CRAWL_KEYS)).replace(" ", "")) \
        <= set("BSMVvP0123456789+*~")
    assert s.player_keys("R L R+ U S UL 300", playing=True) == "V v V V+ S B+ 300"


def test_ts28_amp_read() -> None:
    """amp_on: GPIO54's output level, bit 22 of the second bank's"""
    s = Ts28Torture(Ts28(Workspace(Path("/nonexistent"))), Path("x.elf"))
    for word, on in ((0x00400000, True), (0xffbfffff, False)):
        with mock.patch.object(Ts28Torture, "sh", return_value=[f"40068204: {word:08x}"]) as sh:
            assert s.amp_on() is on
        sh.assert_called_once_with("r32 0x40068204")
