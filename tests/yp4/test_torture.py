"""The SL6806 players' torture suite offline (targets/yp4/torture.py): the
shared scenarios their builds have, in /yp4dev, the charger held off at each
boot, the settings files over mass storage, the crash records from the SRAM
a watchdog reset keeps. No device is touched.

    .venv/bin/python -m tests yp4
"""

from __future__ import annotations

import struct
import subprocess
import sys
import tempfile
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

from auto_rockbox import engine, media
from auto_rockbox.lock import DeviceLock
from auto_rockbox.shell import Shell
from auto_rockbox.suites import rockbox_torture as rt
from auto_rockbox.suites import torture as gen
from auto_rockbox.target import RunRequest
from auto_rockbox.targets.m7 import M7
from auto_rockbox.targets.yp3.retained import LOG_MAGIC
from auto_rockbox.targets.yp4 import Yp4
from auto_rockbox.targets.yp4 import torture as y4t
from auto_rockbox.workspace import Workspace
from tests import Skip
from tests.torture.fakes import DevShell, fast, mounted_at, step
from tests.ts17.test_torture import SHARED

# no Recording or FM Radio in the build
SL6806 = SHARED - {"record", "recui", "fmui"}
NOT_SL6806 = {"record": "needs recording", "recui": "needs recording", "fmui": "needs fm-radio",
              "sleep": "needs lcd-gate", "amp": "needs amp", "wake": "needs alarm-wake",
              "fm-hour": "needs fm-monitor"}
# commands the SL6806 dev build's shell lacks (apps/dev_shell.c): no clock,
# tuner, recording, Bluetooth or CPU frequency switch
NOT_IN_SHELL = {"date", "radio", "rec", "recscreen", "bt", "cpu"}
PORT = Path(__file__).resolve().parents[3]          # rockbox-yp3, if auto-rockbox sits in it
ELF = PORT / "build/yp4/rockbox.elf"
# .yp3_retained of a YP4 dev build: YP3_DIAG_RETAINED_BYTES (sl6806.h) at the top of SRAM
RETAINED_AT, RETAINED_BYTES = 0x8FEF80, 128 + 4096


class FakeYp4(Yp4):
    """The YP4 with no transport: a launch boots the shell in memory,
    download mode is wherever the shell is not, mass storage puts the card
    in a directory"""

    def __init__(self, ws: Workspace) -> None:
        super().__init__(ws)
        self.requests: list[RunRequest] = []
        self.dev = DevShell("yp4", "1209", "0001", Yp4.dev_dir)
        self.dev.missing = set(NOT_IN_SHELL)
        self.card = ws.root / "card"
        self.storage_boots = 0

    def lock(self) -> DeviceLock:
        return DeviceLock(self.name, file=str(self.ws.root / "device.lock"))

    def before_run(self, req: RunRequest) -> None:
        return None

    def launch(self, req: RunRequest) -> None:
        self.requests.append(req)
        self.dev.boot()

    def shell(self, elf: Path | None = None) -> Shell:
        return self.dev

    @contextmanager
    def mass_storage(self, seconds: int, image: Path | None = None) -> Generator[Path]:
        assert not self.dev.up
        with self.lock():
            self.storage_boots += 1
            yield Path("/dev/null")


class FakeRom:
    """The ROM's SRAM read: RAW at ADDR"""

    def __init__(self, addr: int, raw: bytes) -> None:
        self.addr, self.raw = addr, raw
        self.reads: list[tuple[int, int]] = []

    def read_ram(self, addr: int, n: int) -> bytes:
        self.reads.append((addr, n))
        return self.raw[addr - self.addr:addr - self.addr + n]


def retained(text: str) -> bytes:
    """The retained SRAM (128 B for the fault record, then the 4 KiB dev
    log) with no fault record and a log ring that holds TEXT"""
    raw = b"\0" * 128 + struct.pack("<4I", LOG_MAGIC, len(text), 1, 0) + text.encode()
    return raw + b"\0" * (RETAINED_BYTES - len(raw))


def test_registered_from_the_package() -> None:
    # a fresh interpreter, loading the targets as the command line does (this
    # file's own import of the module would register it either way)
    code = ("import auto_rockbox.targets\n"
            "from auto_rockbox.suites import torture\n"
            "print(torture.suite_class('yp4').__name__, torture.suite_class('m7').__name__)")
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                         check=True).stdout
    assert out.split() == ["Yp4Torture", "Yp4Torture"], out


def test_suite_for_sl6806() -> None:
    for target in (Yp4, M7):
        assert gen.suite_class(target.name) is y4t.Yp4Torture
        s = y4t.Yp4Torture(target(Workspace(Path("/nonexistent"))), Path("x.elf"))
        table = engine.scenarios_for(s)
        assert set(table) == SL6806, set(table) ^ SL6806
        assert all(x.targets is None for x in table.values())
        out = engine.left_out(s)
        assert {n: out[n] for n in NOT_SL6806} == NOT_SL6806
        assert not any(n in table for n in out)
        assert s.main_menu == ("files", "database", "resume", "settings", "playlists",
                               "plugins", "system", "shortcuts")
        req = s.boot_request()
        assert (req.seconds, req.usb, req.settings) == (0, True, {"charge": "off"})
        assert s.card_path("t_sleep.cfg") == "/yp4dev/t_sleep.cfg"
        assert s.tone == "/yp4dev/tone.mp3"
        nobar = rt.CFGS["t_nobar.cfg"] + "sbs: /yp4dev/t_fill.sbs\n"
        assert s.cfgs() == rt.CFGS | rt.FILL_SBS | {"t_nobar.cfg": nobar}  # no charge limit


def test_sl6806_known_limits() -> None:
    """WavPack 24/96 is the one known limit: every Ogg page size plays"""
    s = y4t.Yp4Torture(Yp4(Workspace(Path("/nonexistent"))), Path("x.elf"))
    assert [n for n, _ in media.CODECTEST if s.known_limit(n)] == ["wv_24_96.wv"]


def test_sl6806_expected_messages() -> None:
    """A database selection past the playlist's size is expected in dbdeep;
    the YP3's heap refusals are not expected anywhere"""
    s = y4t.Yp4Torture(Yp4(Workspace(Path("/nonexistent"))), Path("x.elf"))
    big = "Selection too big, 400 random tracks will be selected"
    assert rt.message_problems([("splash", big)], s.expected_msgs.get("dbdeep")) == []
    assert rt.message_problems([("splash", big)], s.expected_msgs.get("db"))
    for name in ("db", "dbdeep", "theme", "codecs"):
        heap = "Not enough memory for the database menus. Try a lighter theme."
        assert rt.message_problems([("splash", heap)], s.expected_msgs.get(name))


def test_sl6806_start() -> None:
    """The settings files and the tone into /yp4dev over mass storage, then
    the boot with the shell and the charger held off, and steps"""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        p = FakeYp4(Workspace(root))
        s = y4t.Yp4Torture(p, root / "rockbox.elf", seed=1)
        with (fast(p.dev.clock), mounted_at(p.card),
              mock.patch.object(y4t, "wait_rom", lambda *a, **k: None if p.dev.up else object())):
            s.start(root)
            try:
                assert p.storage_boots == 1
                assert sorted(f.name for f in (p.card / "yp4dev").iterdir()) == \
                    sorted([*rt.CFGS, *rt.FILL_SBS, "tone.mp3"])
                (req,) = p.requests
                assert req.settings == {"charge": "off"} and req.usb and req.seconds == 0
                assert {"dryoff", "cfg /yp4dev/t_default.cfg", f"play {rt.PROBE}"} <= \
                    set(p.dev.sent)
                assert s.library_track(album=True) is None      # yp4dev/ is no album
                assert step(s, "meta") == []
                assert step(s, "rtc") == []                     # no clock: skipped
                assert s.wait_host(1) is False                  # the shell is up
            finally:
                s.close()


def test_sl6806_retained() -> None:
    """The retained SRAM where the last launch's build has it; the dev log
    decoded from it"""
    p = Yp4(Workspace(Path("/nonexistent")))
    rom = FakeRom(RETAINED_AT, retained("power_off() (dry run): back to the host\n"))
    p._elf, p._retained = Path("x.elf"), (RETAINED_AT, RETAINED_BYTES)
    with mock.patch.object(Yp4, "_transport", rom):
        assert p.read_log() == "power_off() (dry run): back to the host\n"
        assert p.read_retained(Path("x.elf"))[128:132] == struct.pack("<I", LOG_MAGIC)
    assert rom.reads == [(RETAINED_AT, RETAINED_BYTES)] * 2


def test_sl6806_crash_records() -> None:
    """A crash's records as the YP3's (fault, threads, dev log), read from
    the image's retained SRAM, and a menu power-off's return expected"""
    if not ELF.is_file():
        raise Skip(f"no {ELF}")
    p = Yp4(Workspace(Path("/nonexistent")))
    s = y4t.Yp4Torture(p, ELF)
    raw = retained("hang: spinning\npower_off() (dry run): back to the host\n")
    with mock.patch.object(Yp4, "read_retained", return_value=raw) as read:
        records = s.records()
    read.assert_called_once_with(ELF)
    assert [t for t, _ in records] == ["fault", "threads", "dev log (tail)"]
    assert dict(records)["fault"] == "no fault record"
    assert s.expected_return(records) == "SHUTDOWN (menu power-off, expected)"
    assert s.crash_re.search("HANG: heartbeat 12 s old, watchdog feeds stopped")
