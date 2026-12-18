"""The torture suite offline: scenario registration, the shared dev shell's
replies and health lines (real ones, from the players' logs and yp3dev's
torture runs), the ledger, and runs through the engine against players whose
dev shell lives in memory (tests/torture/fakes.py): a generic one that
crashes, hangs and powers off on cue, and a Rockbox player with
RockboxTorture's defaults. No device is touched; sleeps take no time."""

from __future__ import annotations

import copy
import importlib.util
import json
import random
import re
import tempfile
import threading
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any
from unittest import mock

from PIL import Image, ImageDraw

from auto_rockbox import engine
from auto_rockbox.btpeer import RADIO, RADIO_USE, analysis
from auto_rockbox.btpeer.hidkeys import keys_for
from auto_rockbox.lock import SharedLock, lease, leased_to
from auto_rockbox.suites import rockbox_torture as rt
from auto_rockbox.suites import torture as gen
from auto_rockbox.target import RunConfigError
from auto_rockbox.workspace import Workspace
from tests import Skip
from tests.host.test_elf import one_segment

from .fakes import (
    PC,
    PLAYER,
    STATUS_STOPPED,
    DevShell,
    FakePcLink,
    FakePlayer,
    FakeTorture,
    SimPlayer,
    SimSuite,
    lock_dir,
    rockbox_run,
    sim_run,
    step,
    step_outcome,
    tone_wav,
)

PORT = Path(__file__).resolve().parents[3]          # rockbox-yp3, if auto-rockbox sits in it
LEDGER = PORT / "docs/torture-runs.csv"

# Every player's scenarios, and those that need a feature of the player's build
SHARED_WEIGHTS = {"codecs": 12, "skips": 6, "plugins": 6, "fs": 4, "db": 4, "usb": 2,
                  "usbconfig": 1,
                  "pluginsweep": 0, "themesweep": 0, "linein-hour": 0, "codectest": 0, "endseek": 4,
                  "monkey": 8, "menus": 6, "dbdeep": 4, "crawl": 16, "recui": 4,
                  "fmui": 4, "rockgpt": 2, "backonce": 6, "backdeep": 4,
                  "longplay": 4, "record": 8, "sdodd": 4, "meta": 4, "theme": 4, "codecmix": 8,
                  "shuffle": 8, "folders": 4, "decode": 10, "linein": 4, "video": 4, "mpeg": 2,
                  "missing": 2, "heapfloor": 2, "volume": 2, "lcdfill": 2, "hang": 1, "dac": 1,
                  "rtc": 1, "albumart": 2, "aaheap": 0, "backdrop": 2,
                  "scale": 0, "scalestop": 0, "rfascale": 0, "bigdir": 0, "metronome": 0}
FEATURE_WEIGHTS = {"sleep": 4}
BT_WEIGHTS = {"bt-onoff": 3, "bt-pcdisc": 2, "bt-pcpower": 0, "bt-avrcp": 2, "bt-churn": 2,
              "bt-rate": 2, "bt-disturb": 2, "bt-reboot": 1, "bt-busy": 2, "bt-forget": 1,
              "bt-capture": 2}
BUMBLE_WEIGHTS = {"bt-headset": 2}
HID_WEIGHTS = {"bt-hid": 2}             # with Bumble and a build with Bluetooth HID

# ---------------------------------------------------------------- samples

# `health` on a build with the activity fields, music paused; an older build
HEALTH = ("health up 1001 s audio 3 elapsed 36076/179252 underruns 0/0 stalls 0 maxstall 0 "
          "ui_late 0 ui_age 6 free 18912 cpu 64 act 1 plugin - db 0")
HEALTH_OLD = ("health up 10 s audio 0 elapsed 0/0 underruns 0/0 stalls 0 maxstall 0 ui_late 0 "
              "ui_age 7 free 114428 cpu 64")
STATUS_PLAYING = ("audio 1 elapsed 2469/249444 ms 44100 Hz buffered 40968/40968 periods 0 "
                  "file /Eminem/Recovery [Clean Version]/I'm Not Afraid.mp3")
STATUS_STARTING = "audio 6 elapsed 0/0 ms 0 Hz buffered 0/40968 periods 1149 file -"
MSGS = ["msg 19 decode ea613a3d 161280 /Joel Nielsen - BMS - On a Rail 1.mp3",
        "msg 20 splash Bookmark Empty", "msgs next 21"]
BATTERY = "battery 4293 mV 100% charging=0 power=1"
BT_STATUS = ["bt stack: status 3 sink 1, irq stack used 968 of 2048",
             'bt connected 0: AA:BB:CC:DD:EE:10 cod 000000 "test-pc"']
MENUTREE = ["mt 8.2 F Running Time", "mt 8.3 F Legal Notices", "mt 8.4 F Debug (Keep Out!)",
            "mt 9 V Shortcuts", "menutree: 4 nodes"]
LS_ROOT = ["ls /:", "  Bowling for Soup/ 0", "  Whistle Remix.mp3 11221382",
           "  codectest/ 0", "  yp3dev/ 0"]
# The Video Player's dev stats (apps/plugins/videoplayer/stats.c)
VIDEO_END = ["pics end=20 shown=499 drop=0 late=0/6 dec=19.7/20 lcd=0.0 idle=50",
             "sound end=20 under=0/0 low=139/185 cpu=0 read=10/0 lat=0+0"]


# ---------------------------------------------------------------- tests

def test_registered_for_every_rockbox_player() -> None:
    """The shared scenarios for any player's RockboxTorture, with no target;
    those that need a feature only with it, the bt-* ones only with the
    player's address; none for a suite that is not a RockboxTorture"""
    ws = Workspace(Path("/nonexistent"))
    table = engine.scenarios_for(FakeTorture(FakePlayer(ws), Path("x.elf")))
    assert {n: s.weight for n, s in table.items()} == SHARED_WEIGHTS
    assert all(s.targets is None and rt.ROCKBOX in s.needs for s in table.values())
    with mock.patch.object(FakeTorture, "features", frozenset({rt.LCD_GATE})):
        table = engine.scenarios_for(FakeTorture(FakePlayer(ws), Path("x.elf")))
    assert {n: s.weight for n, s in table.items()} == SHARED_WEIGHTS | FEATURE_WEIGHTS
    assert (table["menus"].needs, table["sleep"].needs) == (
        {rt.ROCKBOX}, {rt.ROCKBOX, rt.LCD_GATE})
    # this PC as the headset only with the player's address configured
    bt = Workspace(Path("/nonexistent"),
                   {"targets": {"rbfake": {"bt_address": "aa:bb:cc:dd:ee:ff"}}})
    suite = FakeTorture(FakePlayer(bt), Path("x.elf"))
    table = engine.scenarios_for(suite)
    assert {n: s.weight for n, s in table.items()} == SHARED_WEIGHTS | BT_WEIGHTS
    assert all(table[n].needs == {rt.ROCKBOX, rt.BT_PC} for n in BT_WEIGHTS)
    assert suite.pc and suite.pc.player == "AA:BB:CC:DD:EE:FF" and suite.pc.sink == "arb_null"
    # and the adapter lent to a Bumble peer, with Bumble and the adapter's transport
    # (the adapter's lease, which each takes, in a lock directory of the test's)
    bt = Workspace(Path("/nonexistent"), {"targets": {"rbfake": {"bt_address": PLAYER}},
                                          "bluetooth": {"adapter": "usb:10d7:b012"}})
    with tempfile.TemporaryDirectory() as locks, lock_dir(Path(locks)):
        for have, extra in ((False, {}), (True, BUMBLE_WEIGHTS)):
            with mock.patch.object(rt, "have_bumble", return_value=have):
                suite = FakeTorture(FakePlayer(bt), Path("x.elf"))
            table = engine.scenarios_for(suite)
            suite.plan(set(table))
            assert {n: s.weight for n, s in table.items()} == SHARED_WEIGHTS | BT_WEIGHTS | extra
            assert (suite.radio is not None) == have
            if suite.radio:
                suite.radio.__exit__(None, None, None)
        assert all(table[n].needs == {rt.ROCKBOX, rt.BT_PC, rt.BT_BUMBLE}
                   for n in BUMBLE_WEIGHTS)
        with mock.patch.object(rt, "have_bumble", return_value=True), \
                mock.patch.object(FakeTorture, "features", frozenset({rt.BT_HID})):
            suite = FakeTorture(FakePlayer(bt), Path("x.elf"))
        table = engine.scenarios_for(suite)
        assert {n: s.weight for n, s in table.items()} == \
            SHARED_WEIGHTS | BT_WEIGHTS | BUMBLE_WEIGHTS | HID_WEIGHTS
        suite.plan(set(table))
        assert suite.radio is not None
        suite.radio.__exit__(None, None, None)
    assert table["bt-hid"].needs == {rt.ROCKBOX, rt.BT_PC, rt.BT_BUMBLE, rt.BT_HID}
    # an address in [bluetooth] is the host commands' default, not a player's
    host = Workspace(Path("/nonexistent"), {"bluetooth": {"player": PLAYER}})
    assert FakeTorture(FakePlayer(host), Path("x.elf")).pc is None
    assert gen.suite_class("rbfake") is FakeTorture
    sim = engine.scenarios_for(SimSuite(SimPlayer(ws), Path("x.elf")))
    assert all(n.startswith("sim-") for n in sim)


def test_health_lines() -> None:
    h = gen.parse_health(["ok?", HEALTH], ("plugin",))
    assert h is not None
    assert (h.num("audio"), h.pair("elapsed"), h.num("underruns"), h.num("free")) == \
        (3, (36076, 179252), 0, 18912)
    assert (h.num("act"), h.text("plugin"), h.num("db")) == (1, "-", 0)
    old = gen.parse_health([HEALTH_OLD], ("plugin",))
    assert old is not None and (old.num("act", -1), old.text("plugin"), old.num("ui_age")) == \
        (-1, "-", 7)
    assert gen.parse_health(["health: busy", STATUS_PLAYING]) is None


def test_status_and_messages() -> None:
    assert rt.parse_status([STATUS_STOPPED]) == rt.Status(0, 0, 0, 0, "-")
    s = rt.parse_status(["bt: media 689 pkts bp 53 behind 0 ms waits 0 restarts 0 bufs 6/9",
                         STATUS_PLAYING])
    assert (s.audio, s.elapsed, s.length, s.hz) == (1, 2469, 249444, 44100)
    assert s.path == "/Eminem/Recovery [Clean Version]/I'm Not Afraid.mp3"
    assert rt.parse_status([STATUS_STARTING]).audio == 6
    assert rt.parse_status([]).audio == -1
    nxt, msgs = rt.parse_msgs(["msgs lost 3", *MSGS])
    assert nxt == 21 and msgs == [
        ("lost", "3"), ("decode", "ea613a3d 161280 /Joel Nielsen - BMS - On a Rail 1.mp3"),
        ("splash", "Bookmark Empty")]
    assert rt.parse_msgs(["err unknown command"]) == (None, [])


def test_progress_across_a_track_change() -> None:
    a = rt.Status(1, 19797, 20021, 48000, "/stress/a.m4a")
    assert rt.progress_ms(a, rt.Status(1, 3193, 20006, 48000, "/stress/b.opus")) == 3417
    assert rt.progress_ms(a, rt.Status(1, 900, 20021, 48000, "/stress/a.m4a")) == 1124
    assert rt.progress_ms(a, rt.Status(1, 19800, 20021, 48000, "/stress/a.m4a")) == 3


def test_message_judging() -> None:
    assert rt.message_problems([("splash", "Bookmark Empty"), ("splash", "No files")]) == []
    assert rt.message_problems([("splash", "No file")]) == ['splash "No file"']
    prompt = ("yesno", "Not enough memory for / the database")
    assert rt.message_problems([prompt], re.compile("(?i)not enough memory")) == []
    assert rt.message_problems([prompt]) == ['yesno "Not enough memory for / the database"']
    # random keys' empty folder name (torture 18 step 107), not a failing mkdir
    empty = ("splash", "Create Directory Failed (-1)")
    mkdir = ("splash", "Create Directory Failed (-20)")
    monkey = rt.SHARED_EXPECTED_MSGS["monkey"]
    assert rt.message_problems([empty, mkdir], None, monkey) == [f'splash "{mkdir[1]}"']
    assert rt.message_problems([empty]) == [f'splash "{empty[1]}"']
    # a plugin known to fail without its data, and the splash that says why
    dict_rock = [("splash", "Failed to open index"),
                 ("plugin", "/.rockbox/rocks/apps/dict.rock returned error")]
    assert rt.message_problems(dict_rock) == []
    # Alarm Clock with no track to resume (TS17 torture ts17-ak-t2 step 84)
    alarm = [("splash", "No track to resume! Play or pause one first."),
             ("plugin", "/.rockbox/rocks/apps/alarmclock.rock returned error"),
             ("splash", "Plugin returned error")]
    assert rt.message_problems(alarm) == []
    other = [("plugin", "/.rockbox/rocks/games/rockblox.rock returned error")]
    assert rt.message_problems(other) == [f'plugin "{other[0][1]}"']
    leak = [("plugin", "/.rockbox/rocks/apps/foo.rock leaks file handles")]
    assert len(rt.message_problems(leak)) == 1
    # hashes, video stats and lost counts are judged elsewhere
    assert rt.message_problems([("decode", "deadbeef 1 /failed.mp3"), ("lost", "2")]) == []
    # but a loss may have held a plugin's "returned error": said with the rest
    assert rt.message_problems([("lost", "4"), ("splash", "Plugin returned error")]) == [
        'splash "Plugin returned error"', "4 messages lost before these"]


def test_clock_watch() -> None:
    c = rt.ClockWatch()
    assert c.due(0) and c.add(0, 5.0, booted=True) is None         # the first: the base
    assert not c.due(100)
    assert c.add(3600, 5.3, booted=False) is None                  # 0.3 s in 1 h: in budget
    assert c.add(7200, 9.0, booted=False) == "clock off by +4 s after 2.0 h (+556 ppm)"
    assert c.add(7800, 9.0 + 3600, booted=False) is None           # a clock set
    assert c.sets == 1
    assert c.add(8400, 3609.0, booted=True) is None                # a boot that kept it
    assert c.add(9000, 3570.0, booted=True) == "clock off by -39 s after 0.3 h (across a boot)"
    assert c.line() == "Clock against this PC: +0 s over 0.0 h, 1 clock sets"


def test_decode_hashes_and_video() -> None:
    d = rt.DecodeHashes()
    assert d.add("ea613a3d 161280 /a b.mp3") is None
    assert d.add("ea613a3d 161280 /a b.mp3") is None
    assert d.add("ea613a3d 200000 /a b.mp3") is None          # another length: another key
    assert d.add("00000000 161280 /a b.mp3") == \
        "decode hash 00000000 differs from ea613a3d (/a b.mp3, 161280 frames)"
    assert d.line() == ("Decode hashes: 4 plays of 2 (file, frames), 1 played more than once, "
                        "1 differences")
    v = rt.VideoStats()
    assert v.add("pics t=10 shown=248 drop=0 late=0/6 dec=19.9/20 lcd=0.0 idle=50") is None
    assert [v.add(x) for x in VIDEO_END] == [None, None]
    assert v.add("pics end=20 shown=400 drop=99 late=3/40 dec=19.7/20 lcd=0.0 idle=10") == \
        "video dropped 99 of 499 pictures"
    assert v.add("sound end=20 under=2/80 low=139/185 cpu=0 read=31/0 lat=0+0") == \
        "video underruns 2/80 (count/ms)"
    assert v.add("cpu1 stopped (fault pc 0080abcd)") == "video: cpu1 stopped (fault pc 0080abcd)"
    assert v.line() == ("Video: 2 plays, 99 of 998 pictures dropped, 3 late (worst 40 ms), idle "
                        "10..50%; sound underruns 2, slowest read 31 ms")


def test_other_replies() -> None:
    assert rt.parse_battery(["bt: x", BATTERY]) == (4293, 100, False)
    assert rt.parse_battery(["battery 4121 mV 69% charging=1 power=1"]) == (4121, 69, True)
    assert rt.ls_entries(LS_ROOT) == ["Bowling for Soup/", "Whistle Remix.mp3", "codectest/",
                                      "yp3dev/"]
    assert rt.ls_entries(["  sd: read error 5 0"]) == []          # a log line in between
    assert [(n.path, n.kind, n.name) for n in rt.parse_menutree(MENUTREE)] == [
        ("8.2", "F", "Running Time"), ("8.3", "F", "Legal Notices"),
        ("8.4", "F", "Debug (Keep Out!)"), ("9", "V", "Shortcuts")]
    assert rt.parse_sel(["sel 5/10 draw 166 | Rockbox | FM Radio"]) == \
        rt.Sel(5, 10, 166, "FM Radio", "Rockbox")
    assert rt.parse_sel(["sel 2/10 draw 9 | Rockbox |"]) == rt.Sel(2, 10, 9, "", "Rockbox")
    assert rt.parse_sel(["sel 0/2 draw 1151 list 2001f3a0 | Car Adapter Mode | No"]) == \
        rt.Sel(0, 2, 1151, "No", "Car Adapter Mode", 0x2001f3a0)
    assert rt.parse_sel(["sel 9/40 draw 12 list 2001f3a0 at 431 hidden | flick | Row 09"]) == \
        rt.Sel(9, 40, 12, "Row 09", "flick", 0x2001f3a0, 431, True)
    assert rt.parse_sel(["sel 2/40 draw 3 list 2001f3a0 at 0 | flick | Row 02"]) == \
        rt.Sel(2, 40, 3, "Row 02", "flick", 0x2001f3a0, 0, False)
    assert rt.parse_sel(["err unknown command"]) is None
    assert rt.parse_bt_status(BT_STATUS) == rt.BtState(3, 1, 968, 2048, "AA:BB:CC:DD:EE:10")
    off = rt.parse_bt_status(["bt stack: status 1 sink 0, irq stack used 1208 of 2048"])
    assert off == rt.BtState(1, 0, 1208, 2048, None)
    assert rt.parse_bt_status(["err unknown command"]) is None
    assert rt.r32_words(["40080068: 10000003", "bt: 12345678: 1"]) == [0x10000003]


def test_no_folder_skip() -> None:
    assert rt.no_folder_skip(["R", "R+", "L", "300", "L+", "S", "R+"]) == \
        ["R", "1500", "R+", "L", "300", "1500", "L+", "S", "R+"]



def test_main_menu_says_what_the_build_has() -> None:
    """A build whose main menu has no Recording or FM Radio (no
    HAVE_RECORDING, no tuner: the SL6806's) runs no recording or radio
    scenario, and says why"""
    ws = Workspace(Path("/nonexistent"))
    menu = tuple(i for i in rt.MAIN_MENU if i not in ("recording", "fm"))
    with mock.patch.object(FakeTorture, "main_menu", menu):
        s = FakeTorture(FakePlayer(ws), Path("x.elf"))
    assert set(SHARED_WEIGHTS) - set(engine.scenarios_for(s)) == {"record", "recui", "fmui"}
    out = engine.left_out(s)
    assert (out["record"], out["recui"], out["fmui"]) == (
        "needs recording", "needs recording", "needs fm-radio")
    with mock.patch.object(FakeTorture, "main_menu", rt.MAIN_MENU[:5]):     # up to Recording
        s = FakeTorture(FakePlayer(ws), Path("x.elf"))
    assert set(SHARED_WEIGHTS) - set(engine.scenarios_for(s)) == {"fmui"}


def test_skips_what_the_player_lacks() -> None:
    """video without the Video Player on the card, folders without a seek
    hold on Now Playing (the TS28's volume keys): skipped, nothing played"""
    with tempfile.TemporaryDirectory() as tmp, rockbox_run(Path(tmp)) as (p, s, _):
        answer = p.dev.answer

        def ls(line: str) -> list[str]:
            if line == f"ls {rt.VIDEO_DIR}":
                return [f"ls {rt.VIDEO_DIR}:", "  clip.avi 1000"]
            if line == f"ls {rt.ROCKS}/viewers":
                return [f"ls {rt.ROCKS}/viewers:", "  mpegplayer.rock 1000"]
            return answer(line)
        sent = len(p.dev.sent)
        with mock.patch.object(p.dev, "answer", ls):
            out = step_outcome(s, "video")
        assert out.note == f"skipped: no {rt.VIDEO_PLAYER}: not built for this player"
        with mock.patch.object(FakeTorture, "playing_key_map", {"R": "V", "R+": "V"}):
            out = step_outcome(s, "folders")
        assert out.note == "skipped: Now Playing has no seek hold: no folder skip by keys"
        assert not any(c.startswith(("run ", "play ")) for c in p.dev.sent[sent:])


LONG = "flac_16_44_named_so_long_that_the_decode_message_keeps_its_end.flac"
CODECTEST_CASES = {"flac_16_44.flac": "plays", LONG: "plays", "mp3_320.mp3": "underruns",
                   "speex_q10.spx": "short", "opus_510.opus": "plays",
                   "opus_510_1s.opus": "refused", "wma_320.wma": "plays", "readme.txt": "plays"}


def test_codectest() -> None:
    """codectest plays every /codectest file Rockbox plays, in order: one that
    is no known limit fails without its DECODE_FRAMES hash (the message's
    path may be its last 60 characters) or with an underrun; a known limit
    is reported, "now plays" when it played whole, and what it says is no
    failure"""
    with (tempfile.TemporaryDirectory() as tmp, rockbox_run(Path(tmp)) as (p, s, _),
          mock.patch.object(FakeTorture, "slow_codecs", ("opus_510",))):
        answer = p.dev.answer

        def player(line: str) -> list[str]:
            if line == f"ls {rt.CODECTEST}":
                return [f"ls {rt.CODECTEST}:", *(f"  {f} 1000" for f in CODECTEST_CASES)]
            out = answer(line)
            path = line.removeprefix("play ")
            case = CODECTEST_CASES.get(path.removeprefix(f"{rt.CODECTEST}/"))
            if not line.startswith("play ") or case is None:
                return out
            if case == "refused":
                p.dev.audio, p.dev.path = 0, "-"
                p.dev.msgs.append("splash Not enough memory to play")
                p.dev.log.append("codec header error")
            else:
                frames = 81234 if case == "short" else rt.DECODE_FRAMES
                p.dev.msgs.append(f"decode 1234abcd {frames} {path[-60:]}")
                p.dev.underruns += case == "underruns"
            return out

        sent = len(p.dev.sent)
        with mock.patch.object(p.dev, "answer", player):
            out = step_outcome(s, "codectest")
        plays = [c.removeprefix(f"play {rt.CODECTEST}/") for c in p.dev.sent[sent:]
                 if c.startswith("play ")]
    assert plays == sorted(set(CODECTEST_CASES) - {"wma_320.wma", "readme.txt"}), plays
    assert out.problems == [
        "mp3_320.mp3: FAIL: decode 1234abcd 200000 frames, underruns +1",
        "speex_q10.spx: FAIL: decode 1234abcd 81234 frames (not 200000), underruns +0"], \
        out.problems
    assert out.note == "6 files, 2 failed, 2 known limits (now play: opus_510.opus)", out.note
    assert "\n".join([
        "\ncodectest, a line per file:",
        "flac_16_44.flac: ok: decode 1234abcd 200000 frames, underruns +0",
        f"{LONG}: ok: decode 1234abcd 200000 frames, underruns +0",
        "mp3_320.mp3: FAIL: decode 1234abcd 200000 frames, underruns +1",
        "opus_510.opus: known limit, now plays: decode 1234abcd 200000 frames, underruns +0",
        'opus_510_1s.opus: known limit: no decode, silent (audio 0 at 0 ms), underruns +0; '
        'splash "Not enough memory to play"; log: codec header error',
        "speex_q10.spx: FAIL: decode 1234abcd 81234 frames (not 200000), underruns +0",
        "", "After the step:"]) in out.output, out.output[-1500:]


def test_video_stroke_out() -> None:
    """With the edges' strokes (and a build whose plugins take them), video
    leaves the clip by one in some steps: the Home stroke must give the main
    menu, the Back stroke the browser; a plugin that stays fails"""
    with tempfile.TemporaryDirectory() as tmp, rockbox_run(Path(tmp)) as (p, s, _):
        s.features |= GESTURES
        answer = p.dev.answer
        takes = {"strokes": True}

        def reply(line: str) -> list[str]:
            if line == f"ls {rt.VIDEO_DIR}":
                return [f"ls {rt.VIDEO_DIR}:", "  clip.avi 1000"]
            if line == f"ls {rt.ROCKS}/viewers":
                return [f"ls {rt.ROCKS}/viewers:", "  videoplayer.rock 1000"]
            if line == "sel":
                return ["sel 0/2 draw 7 | video | clip"]
            if line == "keys S 2500" and p.dev.act == rt.ACT_MAINMENU:
                p.dev.act = rt.ACT_FILEBROWSER
                return []
            if line == "keys S":
                p.dev.act = rt.ACT_PLUGIN
                return []
            if line.startswith("keys S+"):
                p.dev.act = rt.ACT_MAINMENU     # the menu's Quit
                return []
            for stroke, act in ((STROKES[0], rt.ACT_MAINMENU), (STROKES[1], rt.ACT_FILEBROWSER)):
                if line == f"keys {stroke} {rt.SWIPE_WAIT_MS}" and takes["strokes"]:
                    p.dev.act = act
                    return []
            return answer(line)
        with mock.patch.object(p.dev, "answer", reply), \
                mock.patch.object(rt, "image_has", return_value=True), \
                mock.patch.object(rt, "VIDEO_STROKE_P", 1.0), \
                mock.patch.object(FakeTorture, "home_swipe", STROKES[0]), \
                mock.patch.object(FakeTorture, "back_swipe", STROKES[1]), \
                mock.patch.object(FakeTorture, "screen", return_value="shot.png"):
            notes = set()
            for seed in range(1, 9):
                out = step_outcome(s, "video", seed)
                assert out.problems == [], out.problems
                notes.add(out.note.split("left by the ")[-1])
            # (a step whose random keys quit it first leaves by no stroke)
            assert {"Home stroke", "Back stroke"} <= notes, notes
            takes["strokes"] = False
            outs = [step_outcome(s, "video", seed) for seed in range(1, 9)]
            assert any(any("stroke: still in the plugin" in q for q in o.problems)
                       for o in outs), [o.problems for o in outs]


def test_video_opens_from_the_browser() -> None:
    """the clip opened as a user does: home (leaving a browser would save its
    file over it), `browse` sets where Files opens, Files from the main menu;
    Files that doesn't open, or a browser that doesn't list it (its type not
    the Video Player's), fails the step and opens nothing; listed, Select
    opens it, and the menu's Quit leaves it"""
    with tempfile.TemporaryDirectory() as tmp, rockbox_run(Path(tmp)) as (p, s, _):
        answer = p.dev.answer
        shown = {"item": "other clip", "files": False}

        def reply(line: str) -> list[str]:
            if line == f"ls {rt.VIDEO_DIR}":
                return [f"ls {rt.VIDEO_DIR}:", "  clip.avi 1000"]
            if line == f"ls {rt.ROCKS}/viewers":
                return [f"ls {rt.ROCKS}/viewers:", "  videoplayer.rock 1000"]
            if line == "sel":
                return [f"sel 0/2 draw 7 | video | {shown['item']}"]
            if line == "keys S 2500" and p.dev.act == rt.ACT_MAINMENU and shown["files"]:
                p.dev.act = rt.ACT_FILEBROWSER  # Files, the main menu's first item
                return []
            if line == "keys S" and shown["item"] == "clip":
                p.dev.act = rt.ACT_PLUGIN
                return []
            if line.startswith("keys S+"):
                p.dev.act = rt.ACT_MAINMENU     # the menu's Quit
                return []
            return answer(line)
        sent = len(p.dev.sent)
        with mock.patch.object(p.dev, "answer", reply):
            out = step_outcome(s, "video")
            assert out.problems[0].startswith("Files did not open for clip.avi"), out.problems
            assert "keys S" not in p.dev.sent[sent:]
            shown["files"] = True
            sent = len(p.dev.sent)
            out = step_outcome(s, "video")
            assert out.problems == ["the browser doesn't list clip.avi (on 'other clip'): its "
                                    "type isn't the Video Player's in viewers.config"]
            assert "keys S" not in p.dev.sent[sent:]
            shown["item"] = "clip"
            sent = len(p.dev.sent)
            out = step_outcome(s, "video")
        assert out.problems == [], out.problems
        cmds = p.dev.sent[sent:]
        browse = cmds.index(f"browse {rt.VIDEO_DIR}/clip.avi")
        assert cmds.index("keys UL 500 UL 500") < browse < cmds.index("keys S 2500")
        assert "keys S" in cmds
        assert not any(c.startswith("run ") for c in cmds)


def test_mpeg_opens_from_the_browser() -> None:
    """mpeg: the MPEG file opened from the browser as video's are, then left
    by VIDEO_EXIT; a Select that opens no plugin (its stream_init failed)
    fails; no MPEG file or no MPEG player: skipped"""
    with tempfile.TemporaryDirectory() as tmp, rockbox_run(Path(tmp)) as (p, s, _):
        answer = p.dev.answer
        files = ["clip.avi", "01_mpeg1.mpg"]
        have = {"rock": "mpegplayer.rock", "opens": "yes"}

        def reply(line: str) -> list[str]:
            if line == f"ls {rt.VIDEO_DIR}":
                return [f"ls {rt.VIDEO_DIR}:", *(f"  {f} 1000" for f in files)]
            if line == f"ls {rt.ROCKS}/viewers":
                return [f"ls {rt.ROCKS}/viewers:", f"  {have['rock']} 1000"]
            if line == "keys S 2500" and p.dev.act == rt.ACT_MAINMENU:
                p.dev.act = rt.ACT_FILEBROWSER  # Files, the main menu's first item
                return []
            if line == "keys S" and p.dev.act == rt.ACT_FILEBROWSER and have["opens"]:
                p.dev.act = rt.ACT_PLUGIN
                return []
            if line.startswith("keys S+"):
                p.dev.act = rt.ACT_MAINMENU     # the menu's Quit
                return []
            return answer(line)
        with mock.patch.object(p.dev, "answer", reply):
            sent = len(p.dev.sent)
            out = step_outcome(s, "mpeg")
            assert out.problems == [], out.problems
            cmds = p.dev.sent[sent:]
            assert cmds.index(f"browse {rt.VIDEO_DIR}/01_mpeg1.mpg") < cmds.index("keys S")
            have["opens"] = ""
            out = step_outcome(s, "mpeg")
            assert out.problems == ["Select on 01_mpeg1.mpg in the browser opened no plugin"], \
                out.problems
            have["rock"] = "videoplayer.rock"
            assert step_outcome(s, "mpeg").note.startswith("skipped: no ")
            files.remove("01_mpeg1.mpg")
            assert step_outcome(s, "mpeg").note == f"skipped: no MPEG files in {rt.VIDEO_DIR}"


def test_mpegstroke() -> None:
    """mpegstroke: mpeg's step left by the Home or the Back stroke, which
    must give the main menu or the browser; a plugin that stays fails"""
    with tempfile.TemporaryDirectory() as tmp, rockbox_run(Path(tmp)) as (p, s, _):
        s.features |= GESTURES
        answer = p.dev.answer
        takes = {"strokes": True}

        def reply(line: str) -> list[str]:
            if line == f"ls {rt.VIDEO_DIR}":
                return [f"ls {rt.VIDEO_DIR}:", "  01_mpeg1.mpg 1000"]
            if line == f"ls {rt.ROCKS}/viewers":
                return [f"ls {rt.ROCKS}/viewers:", "  mpegplayer.rock 1000"]
            if line == "keys S 2500" and p.dev.act == rt.ACT_MAINMENU:
                p.dev.act = rt.ACT_FILEBROWSER
                return []
            if line == "keys S" and p.dev.act == rt.ACT_FILEBROWSER:
                p.dev.act = rt.ACT_PLUGIN
                return []
            for stroke, act in ((STROKES[0], rt.ACT_MAINMENU), (STROKES[1], rt.ACT_FILEBROWSER)):
                if line == f"keys {stroke} {rt.SWIPE_WAIT_MS}" and takes["strokes"]:
                    p.dev.act = act
                    return []
            return answer(line)
        with mock.patch.object(p.dev, "answer", reply), \
                mock.patch.object(FakeTorture, "home_swipe", STROKES[0]), \
                mock.patch.object(FakeTorture, "back_swipe", STROKES[1]), \
                mock.patch.object(FakeTorture, "screen", return_value="shot.png"):
            outs = [step_outcome(s, "mpegstroke", seed) for seed in range(1, 9)]
            assert all(o.problems == [] for o in outs), [o.problems for o in outs]
            assert {o.note.split("left by the ")[-1] for o in outs} == \
                {"Home stroke", "Back stroke"}, [o.note for o in outs]
            takes["strokes"] = False
            out = step_outcome(s, "mpegstroke")
            assert any("stroke: still in the plugin" in q for q in out.problems), out.problems


def test_same_item() -> None:
    """a setting's tree name carries its config name; a shown value matches"""
    assert rt.same_item("Precut", "Precut eq precut", "S")
    assert not rt.same_item("Precut", "Precut eq precut", "F")
    assert not rt.same_item("Pre", "Precut eq precut", "S")
    assert rt.same_item("Bluetooth: Off", "Bluetooth: On")


def test_home_after_escape() -> None:
    """Home alone follows each escape: Backs that leave a plugin at its
    yes/no or in a menu get no keys that Select there"""
    with tempfile.TemporaryDirectory() as tmp, rockbox_run(Path(tmp)) as (p, s, _):
        answer = p.dev.answer
        p.dev.act = rt.ACT_PLUGIN

        def reply(line: str) -> list[str]:
            if p.dev.act == rt.ACT_PLUGIN and line.startswith("keys "):
                if line.startswith(f"keys {rt.HOME_FIRST_KEYS[1]}"):
                    p.dev.act = 6           # Back left it at its "Save Changes?"
                return []                   # it ignores Home
            return answer(line)
        sent = len(p.dev.sent)
        with mock.patch.object(p.dev, "answer", reply):
            assert s.home()
        keys = [c for c in p.dev.sent[sent:] if c.startswith("keys ")]
        assert keys == ["keys UL 500 UL 500", f"keys {rt.HOME_FIRST_KEYS[1]}UL 500 UL 500",
                        "keys UL 500 UL 500"], keys


def test_home_leaves_the_video_player_by_its_exit() -> None:
    """Home from the Video Player (random keys in Files opened a video):
    its own exit first, Home after; the Backs and exits of HOME_FIRST_KEYS
    wander in its menu"""
    with tempfile.TemporaryDirectory() as tmp, rockbox_run(Path(tmp)) as (p, s, _):
        answer = p.dev.answer
        p.dev.act, p.dev.plugin = rt.ACT_PLUGIN, "videoplayer.rock"
        turned = {"up": False}

        def reply(line: str) -> list[str]:
            if p.dev.act == rt.ACT_PLUGIN and line.startswith("keys "):
                if line == "keys S" and turned["up"]:
                    p.dev.act, p.dev.plugin = rt.ACT_FILEBROWSER, "-"   # Quit
                turned["up"] = line == "keys R"     # Up, as a clockwise turn has it
                return []
            return answer(line)
        sent = len(p.dev.sent)
        with mock.patch.object(p.dev, "answer", reply):
            assert s.home()
        keys = [c[5:] for c in p.dev.sent[sent:] if c.startswith("keys ")]
        word = rt.VIDEO_EXIT.split()
        assert keys == [*word[:word.index("R") + 2], "UL 500 UL 500"], keys


def homeonce_case(opened: int, home_works: bool) -> tuple[list[str], list[str]]:
    """homeonce's problems and commands: the walk opens activity OPENED,
    where one Home works or is ignored"""
    with tempfile.TemporaryDirectory() as tmp, rockbox_run(Path(tmp)) as (p, s, _):
        assert "homeonce" not in engine.scenarios_for(s)        # only with HOME_ANYWHERE
        s.features |= {rt.HOME_ANYWHERE}
        s.tree = rt.parse_menutree(MENUTREE)
        answer = p.dev.answer

        def reply(line: str) -> list[str]:
            if line.startswith("keys S "):
                p.dev.act = opened              # the walk's last Select
                return []
            if line == "keys UL 1500" and not home_works:
                return []                       # the screen ignores Home
            return answer(line)
        sent = len(p.dev.sent)
        with mock.patch.object(p.dev, "answer", reply), \
                mock.patch.object(FakeTorture, "screen", return_value="shot.png"):
            problems = step(s, "homeonce")
        return problems, p.dev.sent[sent:]


def test_homeonce() -> None:
    """homeonce (builds with HOME_ANYWHERE only): the item opened, one Home
    must give the main menu; a screen that only goes back fails, a plugin is
    left out, and the settings are put back either way"""
    for opened, home_works, problem in ((6, True, ""), (6, False, "one Home left act 6"),
                                        (rt.ACT_PLUGIN, False, "")):
        problems, cmds = homeonce_case(opened, home_works)
        assert any(problem in q for q in problems) if problem else problems == [], problems
        assert ("keys UL 1500" in cmds) == (opened != rt.ACT_PLUGIN)
        assert any(c.startswith("keys S ") for c in cmds)
        assert any(c.startswith("cfg ") and c.endswith("t_base.cfg") for c in cmds)


def ui_idle_case(busy: bool) -> list[str]:
    """ui_idle's commands on a UI that misses its ping (BUSY) or not"""
    with tempfile.TemporaryDirectory() as tmp, rockbox_run(Path(tmp)) as (p, s, _):
        answer = p.dev.answer

        def reply(line: str) -> list[str]:
            if line == "health" and busy:
                return [HEALTH.replace("ui_age 6", "ui_age 99")]
            return answer(line)
        sent = len(p.dev.sent)
        with mock.patch.object(p.dev, "answer", reply):
            s.ui_idle(3)
        return p.dev.sent[sent:]


def test_ui_idle_traces_a_hang() -> None:
    """a UI that answers its ping again is waited for; one still busy at the
    limit gets `threads` (where every thread waits) into the step's output"""
    assert "threads" not in ui_idle_case(False)
    assert "threads" in ui_idle_case(True)


MAIN_NAMES = ("Files", "Database", "", "Settings", "Recording", "FM Radio", "Playlists",
              "Plugins", "System", "Shortcuts")


def main_menu_case(hidden: tuple[str, ...], restores: bool = True
                   ) -> tuple[engine.Outcome, list[str]]:
    """A monkey step whose random keys hid HIDDEN in the main menu (as
    Settings > Main Menu does); t_menu.cfg brings them back if RESTORES"""
    def tree(names: tuple[str, ...]) -> list[str]:
        return [f"mt {i} V {n}" for i, n in enumerate(names)]
    with tempfile.TemporaryDirectory() as tmp, rockbox_run(Path(tmp)) as (p, s, _):
        s.tree = rt.parse_menutree(tree(MAIN_NAMES))
        shown: dict[str, tuple[str, ...]] = {"names": MAIN_NAMES}
        answer = p.dev.answer

        def reply(line: str) -> list[str]:
            if line.startswith("keys ") and "S+" in line.split():
                shown["names"] = tuple(n for n in MAIN_NAMES if n not in hidden)
            if line == "menutree":
                return tree(shown["names"])
            if line.startswith("cfg ") and line.endswith("/t_menu.cfg") and restores:
                shown["names"] = MAIN_NAMES
            if line == "sel" and p.dev.act == rt.ACT_MAINMENU:
                return [f"sel 0/{len(shown['names'])} draw 9 list 0100d384 | Rockbox | Files"]
            return answer(line)
        sent = len(p.dev.sent)
        with mock.patch.object(p.dev, "answer", reply), \
                mock.patch.object(rt, "MONKEY_KEYS", ["S+"]), \
                mock.patch.object(rt, "MONKEY_WEIGHTS", [1]):
            outcome = step_outcome(s, "monkey")
        return outcome, p.dev.sent[sent:]


def test_main_menu_check() -> None:
    """after random keys (monkey, plugins): a main menu that lost items gets
    its default order back (t_menu.cfg, loaded off the main menu so its list
    is built again by Home) with a note; one as booted is left alone; one
    that stays short fails"""
    outcome, cmds = main_menu_case(())
    assert outcome.problems == [] and "main menu" not in outcome.note, outcome
    assert not any(c.endswith("/t_menu.cfg") for c in cmds), cmds
    outcome, cmds = main_menu_case(("Recording", "FM Radio"))
    assert outcome.problems == [], outcome
    assert "the main menu had 8 items" in outcome.note, outcome
    load = next(i for i, c in enumerate(cmds) if c.endswith("/t_menu.cfg"))
    assert "keys S 2500" in cmds[:load] and "keys UL 500 UL 500" in cmds[load:], cmds
    outcome, _ = main_menu_case(("Recording",), restores=False)
    assert outcome.problems == ["the main menu has 9 items after t_menu.cfg, not 10"], outcome


def monkey_case(home_works: bool) -> tuple[engine.Outcome, list[str]]:
    """A monkey step whose random keys left a menu's keyboard open, which
    Back does not leave (it deletes a letter); Home closes it if HOME_WORKS"""
    menu = rt.ACT_NAMES.index("context menu")  # the keyboard has no activity of its own
    with tempfile.TemporaryDirectory() as tmp, rockbox_run(Path(tmp)) as (p, s, _):
        answer = p.dev.answer

        def reply(line: str) -> list[str]:
            if line.startswith("keys S+"):    # the random keys
                p.dev.act = menu
                return []
            if p.dev.act == menu and line.startswith("keys ") and \
                    ("UL" not in line.split() or not home_works):
                return []                       # Back deleted letters; no Home
            return answer(line)
        sent = len(p.dev.sent)
        with mock.patch.object(p.dev, "answer", reply), \
                mock.patch.object(rt, "MONKEY_KEYS", ["S+"]), \
                mock.patch.object(rt, "MONKEY_WEIGHTS", [1]), \
                mock.patch.object(s, "boot"):
            outcome = step_outcome(s, "monkey")
        return outcome, p.dev.sent[sent:]


def test_monkey_ends_home() -> None:
    """the monkey backs out, then goes Home: the next step's shell screens
    open over what Back left (night1215 631: a keyboard; homedeep 635's
    Home stopped at it); no way Home fails"""
    outcome, cmds = monkey_case(True)
    assert outcome.problems == [], outcome
    assert cmds.index("keys L L L L L") < cmds.index("keys UL 500 UL 500"), cmds
    outcome, _ = monkey_case(False)
    assert outcome.problems == ["no Home after the random keys: booted again"], outcome


DEBUG_LIST = ("View OS stacks", "View battery", "Screendump", "View buffering thread")


def homedeep_case(where: str, home_works: bool, debug: tuple[str, ...] = DEBUG_LIST,
                  fm_prompt: bool = False) -> tuple[list[str], list[str]]:
    """homedeep's problems and commands for WHERE, where the one Home works
    or only closes the menu; Debug's list DEBUG; the radio asks to
    autoscan first (FM_PROMPT: no presets)"""
    with tempfile.TemporaryDirectory() as tmp, rockbox_run(Path(tmp)) as (p, s, _):
        assert "homedeep" not in engine.scenarios_for(s)        # only with HOME_ANYWHERE
        s.features |= {rt.HOME_ANYWHERE}
        s.tree = rt.parse_menutree(["mt 8 V System", "mt 8.0 F Rockbox Info", "mt 8.1 F Credits",
                                    "mt 10 F Select directories to scan", *MENUTREE])
        answer = p.dev.answer
        opens = {"keys S 2500": rt.ACT_FM if where == "fm" else rt.ACT_RECORDING,
                 "keys S 1200 S 2500": rt.ACT_VIEWER,
                 # System's screen (its activity), or a plugin
                 "keys S 3000": rt.ACT_PLUGIN if where in ("credits", "legal", "dirs") else 16}
        at = {"debug": -1}                      # Debug's list: its selection once open

        def reply(line: str) -> list[str]:
            if where in rt.HOMEDEEP_DEBUG and line == "keys S 3000" and at["debug"] < 0:
                at["debug"] = 0                 # Debug's list opened
            elif line == "sel" and at["debug"] >= 0:
                return [f"sel {at['debug']}/{len(debug)} draw 9 | Debug | {debug[at['debug']]}"]
            elif line == "keys D 150" and at["debug"] >= 0:
                at["debug"] = (at["debug"] + 1) % len(debug)
                return []
            if line in opens:
                p.dev.act = opens[line]         # the screen opened
                if fm_prompt and p.dev.act == rt.ACT_FM:
                    p.dev.msgs.append("yesno No settings found. Autoscan?")
                return []
            if line == "keys UL 1500" and not home_works:
                return []                       # Home only closed the menu
            return answer(line)
        sent = len(p.dev.sent)
        with mock.patch.object(p.dev, "answer", reply), \
                mock.patch.object(rt, "HOMEDEEP", (where,)), \
                mock.patch.object(FakeTorture, "screen", return_value="shot.png"):
            problems = step(s, "homedeep")
        return problems, p.dev.sent[sent:]


def lcdfill_case(keeps: bool, photo: bytes | None, playing: bool = False
                 ) -> tuple[list[str], list[str], bool]:
    """lcdfill's problems, commands and whether a step file holds PHOTO: a
    framebuffer that keeps each fill, or one the UI draws over; a webcam
    publisher's next frame PHOTO, or none; music PLAYING before it"""
    with tempfile.TemporaryDirectory() as tmp, rockbox_run(Path(tmp)) as (p, s, _):
        w, h = s.target.lcd.width, s.target.lcd.height
        state = {"px": 0x0000}
        dev_answer = p.dev.answer

        def reply(line: str) -> list[str]:
            if m := re.fullmatch(r"fill (\d+) (\d+) (\d+)", line):
                r, g, b = map(int, m.groups())
                if keeps:
                    state["px"] = (r >> 3) << 11 | (g >> 2) << 5 | b >> 3
                return []
            if m := re.fullmatch(r"shot(?: (\d+) (\d+))?", line):
                a, b = (int(m[1]), int(m[2])) if m[1] else (0, h - 1)
                return [f"fb {y} " + f"{state['px']:04x}" * w for y in range(a, b + 1)]
            return dev_answer(line)

        def fresh(latest: Path, frames: int = 2, timeout: float = 0) -> bytes:
            if photo is None:
                raise rt.webcam.FocusError(f"no publisher frames in {latest}")
            return photo

        def answer(line: str) -> list[str]:
            if line.startswith("cfg ") and line.endswith("t_nobar.cfg") and p.dev.audio:
                raise AssertionError("a theme setting applied while playing")
            return reply(line)
        p.dev.audio = 1 if playing else 0
        cmds = len(p.dev.sent)
        with mock.patch.object(p.dev, "answer", answer), \
                mock.patch.object(rt.webcam, "fresh_frame", fresh):
            problems = step(s, "lcdfill")
        kept = any(f.read_bytes() == photo for f in Path(tmp).rglob("*-lcdfill-panel.png"))
        return problems, p.dev.sent[cmds:], kept


def test_lcdfill() -> None:
    """lcdfill: a framebuffer that keeps the fill passes; one the UI draws
    over fails after FILL_TRIES more fills, naming the read's picture and a
    photo of the panel taken after one more fill (or why there is none);
    playback stopped before the status bar's .cfg (a theme setting stops
    it, redrawing over the fill); the default look back either way"""
    problems, cmds, _ = lcdfill_case(True, None)
    assert problems == [], problems
    assert sum(c.startswith("fill ") for c in cmds) == 1
    problems, cmds, kept = lcdfill_case(False, b"\x89PNG photo")
    assert kept and len(problems) == 1 and "after 4 fills" in problems[0], problems
    assert re.search(r"001-lcdfill-fill\.png; the panel after another: 001-lcdfill-panel\.png",
                     problems[0]), problems
    assert sum(c.startswith("fill ") for c in cmds) == rt.FILL_TRIES + 2, cmds
    assert any(c.endswith("t_default.cfg") for c in cmds)
    problems, _, _ = lcdfill_case(False, None)
    assert "no photo: no publisher frames" in problems[0], problems
    problems, cmds, _ = lcdfill_case(True, None, playing=True)
    assert problems == [] and cmds.index("stop") < next(
        i for i, c in enumerate(cmds) if c.endswith("t_nobar.cfg")), (problems, cmds)


def test_homedeep() -> None:
    """homedeep (builds with HOME_ANYWHERE only): the screen opened (and its
    menu, but the viewer's and System's screens' own Home), one Home must
    give the main menu; System's screens are walked to by their names"""
    for where in rt.HOMEDEEP:
        for home_works in (True, False):
            problems, cmds = homedeep_case(where, home_works)
            if home_works:
                assert problems == [], (where, problems)
            else:
                assert any(f"{where}: one Home left act" in q for q in problems), problems
            assert "keys UL 1500" in cmds
            # M: the radio's or recording menu; Now Playing's context menu,
            # and a track's
            listed = where in rt.HOMEDEEP_NAMED or where in rt.HOMEDEEP_DEBUG
            menus = 2 if where == "track" else 0 if listed else 1
            assert cmds.count("keys S+ 1500") == menus, (where, cmds)
            assert ("wps" in cmds) == (where in ("viewer", "track"))
            # System > the screen: Down to System, Select, Down to it, Select;
            # Debug's: then Down its list to the name, Select
            opened = 2 if where in rt.HOMEDEEP_DEBUG else 1 if listed else 0
            assert cmds.count("keys S 3000") == opened, (where, cmds)
            if item := rt.HOMEDEEP_DEBUG.get(where):
                assert cmds.count("keys D 150") == DEBUG_LIST.index(item), (where, cmds)
    # the radio with no presets asks to autoscan first: declined, then its menu
    problems, cmds = homedeep_case("fm", True, fm_prompt=True)
    assert problems == [] and cmds.index("keys L 800") < cmds.index("keys S+ 1500"), cmds
    assert "keys L 800" not in homedeep_case("fm", True)[1]
    # a player without the screen: skipped, nothing opened in Debug
    problems, cmds = homedeep_case("battery", True, debug=("View OS stacks", "Screendump"))
    assert problems == [] and cmds.count("keys S 3000") == 1, (problems, cmds)


@dataclass
class Item:
    """A menu item in MenuUI: what its Select opens (a list of ITEMS, a
    screen of its own that draws no list, the keyboard or the recording
    screen, also screens of their own, nothing, a plugin, "toggle": its
    value changed in place, an item shown after it, or "reopen": its list
    with its first item opened on it, as the playlist catalog reopens the
    playlist viewed last). SETTING: the config
    name of the setting its choices set, or that its screen of its own sets
    as it is touched."""
    name: str
    opens: str = "list"
    items: list[Item] = field(default_factory=list)
    setting: str = ""


MENUS = Item("Rockbox", items=[
    Item("Files", items=[Item("Music", "nothing")]),
    Item("Settings", items=[
        Item("Sound Settings", items=[
            Item("Graphical EQ", "own", setting="eq filter 0"),
            Item("Precut", items=[Item("0 dB", "nothing")], setting="eq precut")]),
        Item("General Settings", items=[Item("Display", items=[Item("Brightness", items=[
            Item("10", "nothing")], setting="brightness")])]),
        Item("Shuffle Now", "nothing"),
        Item("Bluetooth: Off", "toggle"),
        Item("Time & Date", items=[Item("Time Format", items=[Item("24 Hour", "nothing")]),
                                   Item("Set Time/Date", "own")]),
        Item("Save .cfg File", "keyboard"),
        Item("Calibrate", "own")]),
    Item("System", items=[
        Item("Rockbox Info", items=[Item("Version", "nothing")]),
        Item("Credits", "plugin"),
        Item("Debug (Keep Out!)", items=[
            Item("View OS stacks", "own"),
            Item("View battery", items=[Item("3.9 V", "nothing")])])]),
    Item("Recording", "recording"),
    Item("Playlists", "reopen", items=[Item("Stress test", items=[Item("1. a", "nothing")])])])
# MENUS as `menutree` names it (a setting's config name after its own; no
# further into a function item's own list)
MENUS_TREE = {"0": "V Files", "1": "V Settings", "1.0": "M Sound Settings",
              "1.0.0": "F Graphical EQ", "1.0.1": "S Precut eq precut",
              "1.1": "M General Settings", "1.1.0": "M Display",
              "1.1.0.0": "S Brightness brightness", "1.2": "F Shuffle Now",
              "1.3": "F Bluetooth: Off", "1.4": "F Time & Date", "1.5": "F Save .cfg File",
              "1.6": "F Calibrate",
              "2": "V System", "2.0": "F Rockbox Info", "2.1": "F Credits",
              "2.2": "F Debug (Keep Out!)", "3": "V Recording", "4": "V Playlists"}
# home, back and pull on the fake's 128x160 panel
STROKES = ("@64:150>64:20", "@5:80>120:80", "@64:2>64:120")
WPS_BACK = "B"      # Now Playing's Browse, a key


def menus_tree(*paths: str) -> list[rt.MenuNode]:
    """The menu tree with PATHS only (a scenario picks among them)"""
    return rt.parse_menutree([f"mt {p} {MENUS_TREE[p]}" for p in paths])


class MenuUI:
    """MENUS as `keys`, `sel`, `set` and `health` see them: Down moves the
    selection, Select opens the selected item, Back (Left, Left held, the
    back stroke) closes the top screen, Home (UL, the home stroke) gives
    the main menu, its first item selected (drawn slowly too with
    SLOW_HOME, else nothing), and the pull stroke Now Playing
    while music plays (but in the keyboard). A Back in a list goes one level
    up (BACK "up"), two ("skip") or nowhere ("stay"); a screen of its own
    takes a Left tap as a value step with OWN_TAP (a pad's EQ). With SLIPS,
    as before gesture-fixes, screens of their own take the home and back
    strokes as their own touches (the EQ sets its band, the keyboard types:
    they stay) and ignore the pull; with TAPS a setting's choices take the
    back stroke as a tap on the selected choice (set, and closed as by
    Back). The pulled Now Playing comes OVER the screen, which Browse (the
    back stroke, WPS_BACK) shows again, its list drawn (the home stroke is
    Home there too); not OVER,
    the screens unwind to it and Browse gives the main menu. `sel` names
    the list on top; a screen of its own leaves its opener's there. The
    recording screen stops playback, and so does a theme switched (`cfg`),
    which ends Now Playing as Browse does."""

    def __init__(self, dev: DevShell, back: str = "up", own_tap: bool = False,
                 strokes: tuple[str, str, str] = STROKES, *, slips: bool = False,
                 taps: bool = False, over: bool = True, slow_home: bool = False) -> None:
        self.dev, self.back, self.own_tap = dev, back, own_tap
        self.home_stroke, self.back_stroke, self.pull_stroke = strokes
        self.slips, self.taps, self.over = slips, taps, over
        self.slow_home = slow_home
        self.root = copy.deepcopy(MENUS)
        self.stack: list[list[Any]] = [[self.root, 0]]     # [list, selected index]
        self.own: Item | None = None
        self.plugin = self.wps = False
        self.draws = 0
        self.settings = {"eq precut": "-10", "brightness": "8",
                         **dict.fromkeys(rt.EQ_FILTERS, "2, 32, 7, 0")}

    def press(self, k: str) -> None:
        lst, at = self.stack[-1]
        if self.wps and k in (self.back_stroke, WPS_BACK):
            self.leave_wps()
        elif k == self.pull_stroke:
            if self.dev.audio in (1, 3) and not self.plugin and not (
                    self.own and (self.own.opens == "keyboard" or self.slips)):
                if not self.over:
                    self.stack, self.own = [[self.root, 0]], None
                    self.draws += 1
                self.wps = True
        elif self.slips and self.own and k in (self.home_stroke, self.back_stroke):
            if self.own.setting:
                self.settings[self.own.setting] = "slipped"
        elif self.taps and k == self.back_stroke and not self.own and lst.setting:
            self.settings[lst.setting] = lst.items[at].name
            del self.stack[-1]
            self.draws += 1
        elif k in ("UL", self.home_stroke) or (self.slow_home and k == self.home_stroke + "+"):
            self.stack, self.own, self.plugin, self.wps = [[self.root, 0]], None, False, False
            self.draws += 1
        elif k in ("L", "L*", self.back_stroke):
            if self.own and not (k == "L" and self.own_tap):
                self.own = None
                self.draws += 1
            elif self.own and self.own.opens == "recording":
                self.draws += 1             # the tap steps its gain: its list drawn again
            elif not self.own and self.back != "stay":
                del self.stack[max(1, len(self.stack) - (2 if self.back == "skip" else 1)):]
                self.draws += 1
        elif self.own or self.plugin or self.wps:
            pass
        elif k in ("D", "U"):
            self.stack[-1][1] = (at + (1 if k == "D" else -1)) % len(lst.items)
            self.draws += 1
        elif k == "S":
            item = lst.items[at]
            if item.opens == "list":
                self.stack.append([item, 0])
            elif item.opens in ("own", "keyboard", "recording"):
                self.own = item
                if item.opens == "recording":
                    self.dev.audio, self.dev.path = 0, "-"
            elif item.opens == "reopen":
                self.stack += [[item, 0], [item.items[0], 0]]
            elif item.opens == "toggle":
                item.name = item.name.replace("Off", "On")
                lst.items.insert(at + 1, Item("Bluetooth Devices", "nothing"))
            self.plugin = item.opens == "plugin"
            self.draws += item.opens in ("list", "nothing", "toggle", "reopen")

    def leave_wps(self) -> None:
        self.wps = False
        if not self.over:
            self.stack, self.own = [[self.root, 0]], None
        self.draws += self.own is None      # the screen's list drawn again

    def reply(self, line: str) -> list[str]:
        if line.startswith("cfg ") and (line[4:] in rt.THEMES or line.endswith("/t_default.cfg")):
            self.dev.audio = 0
            if self.wps:
                self.leave_wps()
            return ["ok"]
        if line.startswith("keys "):
            for k in line.split()[1:]:
                if not k.isdigit():
                    self.press(k)
            return []
        if line == "sel":
            lst, at = self.stack[-1]
            return [f"sel {at}/{len(lst.items)} draw {self.draws} | {lst.name} | "
                    f"{lst.items[at].name}"]
        if line.startswith("set ") and (setting := line[4:]) in self.settings:
            return [f"{setting}: {self.settings[setting]}"]
        recording = self.own is not None and self.own.opens == "recording"
        self.dev.act = (rt.ACT_PLUGIN if self.plugin else rt.ACT_WPS if self.wps
                        else rt.ACT_RECORDING if recording
                        else 6 if self.own or len(self.stack) > 1 else rt.ACT_MAINMENU)
        return DevShell.answer(self.dev, line)


def menu_step(name: str, tree: list[rt.MenuNode], seed: int = 1,
              features: frozenset[str] = frozenset(), *, back: str = "up",
              own_tap: bool = False, strokes: tuple[str, str, str] = STROKES,
              slips: bool = False, taps: bool = False, over: bool = True,
              slow_home: bool = False) -> tuple[list[str], str, list[str]]:
    """Scenario NAME's problems, note and commands, with the menu tree TREE
    over MenuUI (BACK, OWN_TAP, STROKES, SLIPS, TAPS, OVER, SLOW_HOME: its options) on
    a player with FEATURES too and the strokes STROKES and WPS_BACK"""
    with tempfile.TemporaryDirectory() as tmp, rockbox_run(Path(tmp)) as (p, s, _):
        s.features |= features
        s.tree = tree
        model = MenuUI(p.dev, back, own_tap, strokes, slips=slips, taps=taps, over=over,
                       slow_home=slow_home)
        sent = len(p.dev.sent)
        with mock.patch.object(p.dev, "answer", model.reply), \
                mock.patch.object(FakeTorture, "home_swipe", STROKES[0]), \
                mock.patch.object(FakeTorture, "back_swipe", STROKES[1]), \
                mock.patch.object(FakeTorture, "pull_swipe", STROKES[2]), \
                mock.patch.object(FakeTorture, "wps_back_key", WPS_BACK), \
                mock.patch.object(FakeTorture, "screen", return_value="shot.png"):
            out = step_outcome(s, name, seed)
        return out.problems, out.note, p.dev.sent[sent:]


def test_back_and_swipe_scenarios_registered() -> None:
    """backonce and backdeep for every player; the swipes only for a build
    with the edges' swipes (homeswipe with HOME_ANYWHERE too), whose card
    gets the Screen Transitions .cfgs"""
    ws = Workspace(Path("/nonexistent"))
    plain = FakeTorture(FakePlayer(ws), Path("x.elf"))
    all_swipes = {"homeswipe", "backswipe", "pullswipe", "pullreturn", "flick"}
    assert {"backonce", "backdeep"} <= set(engine.scenarios_for(plain))
    assert not all_swipes & set(engine.scenarios_for(plain))
    assert not set(rt.GESTURE_CFGS) & set(plain.cfgs())
    for have, swipes in (({rt.TOUCH_GESTURES}, {"backswipe", "pullswipe", "pullreturn", "flick"}),
                         ({rt.TOUCH_GESTURES, rt.HOME_ANYWHERE}, all_swipes)):
        with mock.patch.object(FakeTorture, "features", frozenset(have)):
            s = FakeTorture(FakePlayer(ws), Path("x.elf"))
        assert all_swipes & set(engine.scenarios_for(s)) == swipes
        assert set(rt.GESTURE_CFGS) <= set(s.cfgs())


def test_backonce() -> None:
    """backonce: the item opened, one Back must give its list with it
    selected; a Back that skipped a level or did nothing fails; a screen of
    its own that takes a Left tap as a value step gets a held Left, unless
    the player's hold is its tap, and the recording screen, whose list the
    tap draws again, the held Left alone; a plugin and an item that opened nothing
    are left out; the settings are put back every time"""
    precut, eq = menus_tree("1.0.1"), menus_tree("1.0.0")
    cases = [(precut, "up", False, "", "Back by Left"),
             (precut, "skip", False, "'Sound Settings' selected after it, not 'Precut", ""),
             (precut, "stay", False, "no list drawn after it", ""),
             (eq, "up", False, "", "Back by Left"),
             (eq, "up", True, "", "Back by Left, then Left held"),
             (menus_tree("3"), "up", True, "", "Back by Left held"),
             (menus_tree("1.2"), "up", False, "", "left out: it opened nothing"),
             (menus_tree("1.3"), "up", False, "", "left out: it opened nothing"),
             (menus_tree("2.1"), "up", False, "", "left out: a plugin"),
             (menus_tree("4"), "up", False, "",
              "Back by Left, then Left (it had reopened a place inside it)")]
    for tree, back, own_tap, problem, note in cases:
        problems, text, cmds = menu_step("backonce", tree, back=back, own_tap=own_tap)
        assert any(problem in q for q in problems) if problem else problems == [], (back, problems)
        assert note in text, (text, note)
        assert ("keys L 1500" in cmds) == ("left out" not in text
                                           and not text.endswith("by Left held")), cmds
        assert ("keys L* 1500" in cmds) == text.endswith("Left held"), cmds
        assert [c for c in cmds if c.startswith("cfg ")][-1] == "cfg /rbtest/t_base.cfg", cmds
    # a player whose held Left is its tap has one Back: the EQ ignored it
    with mock.patch.object(FakeTorture, "key_map", {"L*": "L"}):
        problems, _, cmds = menu_step("backonce", eq, own_tap=True)
    assert "keys L 1500" in cmds and "keys L* 1500" not in cmds
    assert any("no list drawn after it" in q for q in problems), problems


def test_backdeep() -> None:
    """backdeep: Back after Back to the main menu, each one level up with
    the item it was opened from selected; a skipped level fails; an item
    that opened nothing starts from its own list; Debug's screens are
    opened from Debug's list"""
    sound = menus_tree("1", "1.0")
    problems, text, cmds = menu_step("backdeep", sound)
    assert problems == [] and text.endswith(", 2 Backs"), (problems, text)
    assert cmds.count("keys L 1500") == 2
    problems, _, _ = menu_step("backdeep", sound, back="skip")
    assert any("Back 1 (Left): 'Settings' selected after it, not 'Sound Settings'" in q
               for q in problems), problems
    problems, text, cmds = menu_step("backdeep", menus_tree("1", "1.2"))
    assert problems == [] and "it opened nothing, 1 Backs" in text, (problems, text)
    # a Debug screen (the seed's first choice), three levels down
    picks = ("tree", "tree", "battery")
    seed = next(i for i in range(50) if random.Random(i).choice(picks) == "battery")
    with mock.patch.object(rt, "HOMEDEEP_DEBUG", {"battery": "View battery"}):
        problems, text, cmds = menu_step("backdeep", menus_tree("2", "2.2"), seed)
    assert problems == [] and "Debug (Keep Out!) > View battery" in text, (problems, text)
    assert text.endswith(", 3 Backs") and cmds.count("keys L 1500") == 3, (text, cmds)


GESTURES = frozenset({rt.TOUCH_GESTURES, rt.HOME_ANYWHERE})
SWIPES = ("homeswipe", "backswipe", "pullswipe")       # in STROKES' order


def test_homeswipe_slow_drag() -> None:
    """homeswipe on a list: in some seeds the home stroke drawn slowly
    first (its key script held a second), which must leave the list there;
    a build where it goes Home fails"""
    slow = f"keys {STROKES[0]}+ {rt.SWIPE_WAIT_MS}"
    seeds = []
    for seed in range(1, 17):
        problems, text, cmds = menu_step("homeswipe", menus_tree("1.0.1"), seed, GESTURES)
        assert problems == [], (seed, problems)
        if slow in cmds:
            assert "a slow drag up first (stayed)" in text, text
            assert cmds.index(slow) < cmds.index(f"keys {STROKES[0]} {rt.SWIPE_WAIT_MS}")
            seeds.append(seed)
    assert seeds and len(seeds) < 16, seeds
    problems, _, _ = menu_step("homeswipe", menus_tree("1.0.1"), seeds[0], GESTURES,
                               slow_home=True)
    assert any("the slow drag up from the bottom went Home" in q for q in problems), problems


def test_swipes() -> None:
    """homeswipe, backswipe and pullswipe: the target's stroke for Home,
    Back or Now Playing, with Screen Transitions on or off at random (the
    step says which, the settings put back after); a stroke the screen
    ignored fails; a list and a screen of its own are judged alike"""
    modes = set()
    for seed in range(1, 9):
        problems, text, cmds = menu_step("homeswipe", menus_tree("1.0.1"), seed, GESTURES)
        drawn = text.startswith("drawn (Screen Transitions on)")
        modes.add(drawn)
        assert problems == [] and f"keys {STROKES[0]} {rt.SWIPE_WAIT_MS}" in cmds, (problems, cmds)
        anim = [c for c in cmds if c.endswith(("t_anim.cfg", "t_noanim.cfg"))]
        assert anim == [f"cfg /rbtest/{'t_anim' if drawn else 't_noanim'}.cfg"], anim
        assert [c for c in cmds if c.startswith("cfg ")][-1] == "cfg /rbtest/t_base.cfg", cmds
    assert modes == {True, False}
    problems, _, _ = menu_step("homeswipe", menus_tree("1.0.1"), features=GESTURES,
                               strokes=("", *STROKES[1:]))
    assert any("the swipe up left act 6" in q for q in problems), problems
    problems, _, _ = menu_step("backswipe", menus_tree("1.0.1"), features=GESTURES,
                               strokes=(STROKES[0], "", STROKES[2]))
    assert any("swiped back: no list drawn after it" in q for q in problems), problems
    problems, _, _ = menu_step("pullswipe", menus_tree("1.0.1"), features=GESTURES,
                               strokes=(*STROKES[:2], ""))
    assert any("the pull down left act 6" in q for q in problems), problems
    # a list, the EQ, the keyboard: each gesture taken (but the keyboard's pull)
    for path in ("1.0.1", "1.0.0", "1.5"):
        for name, stroke in zip(SWIPES, STROKES, strict=True):
            if (name, path) == ("pullswipe", "1.5"):
                continue                # test_swipes_left_out
            problems, text, cmds = menu_step(name, menus_tree(path), features=GESTURES)
            assert problems == [] and "left out" not in text, (name, path, problems, text)
            assert f"keys {stroke} {rt.SWIPE_WAIT_MS}" in cmds, cmds


def test_swipes_left_out() -> None:
    """The swipes leave out the recording screen (its edges are its own) and
    a plugin; the pull the keyboard too (it does nothing there), and is
    skipped with nothing playing; no stroke is sent then"""
    cases = [(name, "3", "left out: the recording screen") for name in SWIPES]
    cases += [(name, "2.1", "left out: a plugin") for name in SWIPES]
    cases += [("pullswipe", "1.5", "left out: the keyboard, where a pull does nothing")]
    for name, path, note in cases:
        problems, text, cmds = menu_step(name, menus_tree(path), features=GESTURES)
        assert problems == [] and note in text, (name, path, problems, text)
        assert not any(s in c for c in cmds for s in STROKES), cmds
    with mock.patch.object(FakeTorture, "library_track", return_value=None):
        problems, text, cmds = menu_step("pullswipe", menus_tree("1.0.1"), features=GESTURES)
    assert problems == [] and text.startswith("skipped: ") and text.endswith(": nothing playing")
    assert not any(STROKES[2] in c for c in cmds)
    assert [c for c in cmds if c.startswith("cfg ")][-1] == "cfg /rbtest/t_base.cfg", cmds


def test_swipes_before_gesture_fixes() -> None:
    """Screens of their own that took the strokes as their own touches (the
    keyboard typed, the EQ set its band; both stayed) and ignored the pull
    fail every swipe; the EQ's band set by the Back fails it twice"""
    for path in ("1.0.0", "1.5"):
        problems, _, _ = menu_step("homeswipe", menus_tree(path), features=GESTURES, slips=True)
        assert any("the swipe up left act 6" in q for q in problems), (path, problems)
        problems, _, _ = menu_step("backswipe", menus_tree(path), features=GESTURES, slips=True)
        assert any("swiped back: no list drawn after it" in q for q in problems), problems
        assert any("it set eq filter 0 from '2, 32, 7, 0' to 'slipped'" in q
                   for q in problems) == (path == "1.0.0"), (path, problems)
    problems, _, _ = menu_step("pullswipe", menus_tree("1.0.0"), features=GESTURES, slips=True)
    assert any("the pull down left act 6" in q for q in problems), problems


def test_backswipe_settings() -> None:
    """backswipe reads the settings the screen sets as it is touched before
    and after the stroke (`set NAME`): a setting's choices that took the
    stroke as a tap on a choice closed as on Back, but set it, and fail; a
    screen that sets nothing reads none"""
    problems, _, cmds = menu_step("backswipe", menus_tree("1.0.1"), features=GESTURES)
    reads = [i for i, c in enumerate(cmds) if c == "set eq precut"]
    stroke = cmds.index(f"keys {STROKES[1]} {rt.SWIPE_WAIT_MS}")
    assert problems == [] and len(reads) == 2 and reads[0] < stroke < reads[1], (problems, cmds)
    problems, _, _ = menu_step("backswipe", menus_tree("1.0.1"), features=GESTURES, taps=True)
    assert len(problems) == 1 and problems[0].endswith(
        "swiped back: it set eq precut from '-10' to '0 dB'"), problems
    problems, _, cmds = menu_step("backswipe", menus_tree("1.0.0"), features=GESTURES)
    assert problems == [] and [c for c in cmds if c.startswith("set ")] == \
        [f"set {f}" for f in rt.EQ_FILTERS] * 2, cmds
    problems, _, cmds = menu_step("backswipe", menus_tree("1.5"), features=GESTURES)
    assert problems == [] and not any(c.startswith("set ") for c in cmds), cmds


def test_touched_settings() -> None:
    """A setting's config name is its menu tree name after the text its list
    shows; a screen of its own's by its item's name; none otherwise"""
    def opened(shown: str) -> rt.Opened:
        sel = rt.Sel(1, 3, 10, shown, "Sound Settings")
        return rt.Opened(6, sel, rt.Sel(0, 2, 11, "0 dB", shown))
    assert rt.touched_settings("Precut eq precut", "S", opened("Precut")) == ("eq precut",)
    assert rt.touched_settings("Prevent Track Skipping prevent track skip", "S",
                               opened("Prevent Track Skipping")) == ("prevent track skip",)
    assert rt.touched_settings("Precut eq precut", "S", opened("Pre")) == ()
    assert rt.touched_settings("Graphical EQ", "F", opened("Graphical EQ")) == rt.EQ_FILTERS
    assert rt.touched_settings("Foreground Colour", "F", opened("Foreground Colour")) == \
        ("foreground color",)
    assert rt.touched_settings("Rockbox Info", "F", opened("Rockbox Info")) == ()
    assert rt.parse_setting(["eq precut: -10", "ok"], "eq precut") == "-10"
    assert rt.parse_setting(["foreground color: FFFFFF"], "foreground color") == "FFFFFF"
    assert rt.parse_setting(["err set"], "eq precut") is None


def test_swipes_inner_screen() -> None:
    """In some steps the swipes open a screen inside a function item's own
    list, which the menu tree doesn't hold (Time & Date > Set Time/Date):
    Back lands on that list with it selected; Home and the pull leave it"""
    with mock.patch.object(rt, "SWIPE_INNER_P", 1.0):
        for name, stroke in zip(SWIPES, STROKES, strict=True):
            problems, text, cmds = menu_step(name, menus_tree("1.4"), features=GESTURES)
            assert problems == [] and "1.4 F Time & Date > Set Time/Date: act 6" in text, \
                (name, problems, text)
            assert f"keys {stroke} {rt.SWIPE_WAIT_MS}" in cmds, cmds
        with mock.patch.object(rt, "SWIPE_INNER", {"Time & Date": "Set Alarm"}):
            problems, text, _ = menu_step("backswipe", menus_tree("1.4"), features=GESTURES)
        assert problems == [] and text.endswith("no Set Alarm in Time & Date's list"), text
    with mock.patch.object(rt, "SWIPE_INNER_P", 0.0):
        problems, text, _ = menu_step("backswipe", menus_tree("1.4"), features=GESTURES)
    assert problems == [] and text.endswith("1.4 F Time & Date: act 6"), text


def test_pullreturn() -> None:
    """pullreturn: Now Playing pulled over a list or a screen of its own,
    left by the Back key, the back stroke or a theme switched in it (each
    in some seed, the step says which), gives the screen back as it
    was; a build whose Now Playing unwinds the screens fails"""
    ways = set()
    with mock.patch.object(rt, "image_has", return_value=True):
        for path in ("1.0.1", "1.0.0", "1.4", "0"):
            for seed in range(1, 7):
                problems, text, cmds = menu_step("pullreturn", menus_tree(path), seed, GESTURES)
                assert problems == [] and "left out" not in text, (path, problems, text)
                pull = cmds.index(f"keys {STROKES[2]} {rt.SWIPE_WAIT_MS}")
                way = re.search(r"Now Playing left by (.*?)(?: \((.*)\))?$", text)
                assert way, text
                ways.add(way[1])
                if way[2]:      # the theme's .cfg
                    assert cmds[pull + 1:].count(f"cfg {way[2]}") == 1, cmds
                    continue
                keys = {"the Back key": WPS_BACK, "the back stroke": STROKES[1]}[way[1]]
                assert cmds[pull + 1:].count(f"keys {keys} {rt.SWIPE_WAIT_MS}") == 1, cmds
        assert ways == {"the Back key", "the back stroke", "a theme switched in it"}
        for path in ("1.0.1", "1.0.0"):
            problems, _, _ = menu_step("pullreturn", menus_tree(path), features=GESTURES,
                                       over=False)
            assert any("act 1 after it, not 6 as before the pull" in q for q in problems), \
                problems
        problems, _, _ = menu_step("pullreturn", menus_tree("1.0.1"), features=GESTURES,
                                   strokes=(*STROKES[:2], ""))
        assert any("the pull down left act 6" in q for q in problems), problems


def test_pullreturn_short() -> None:
    """pullreturn with the panel's dpi known: some steps let the pull go
    short (a stroke a quarter past the scroll threshold, held a second),
    and the screen must stay as it was; one that gives Now Playing fails"""
    short = "@64:2>64:22+"      # 1.25 thresholds of 2.5 mm at 160 dpi
    with mock.patch.object(rt, "image_has", return_value=True), \
            mock.patch.object(FakeTorture, "lcd_dpi", 160):
        texts = [menu_step("pullreturn", menus_tree("1.0.1"), seed, GESTURES)
                 for seed in range(1, 13)]
        shorts = [(problems, cmds) for problems, text, cmds in texts if "pulled short" in text]
        assert shorts and len(shorts) < len(texts), [text for _, text, _ in texts]
        for problems, cmds in shorts:
            assert problems == [] and f"keys {short} {rt.SWIPE_WAIT_MS}" in cmds, (problems, cmds)
        with mock.patch.object(rt, "short_pull", return_value=STROKES[2]):
            failed = [problems for seed in range(1, 13)
                      for problems, text, _ in [menu_step("pullreturn", menus_tree("1.0.1"),
                                                          seed, GESTURES)]
                      if "pulled short" in text]
        assert failed and all(any("after it, not" in q for q in f) for f in failed), failed


def clutch_step(seed: int, moves: bool = False) -> tuple[list[str], str, list[str]]:
    """pullclutch's problems, note and commands on a fake whose file browser
    lists 40 files, scrolled to 53 px by the drag (no row selected); the
    pull given up or taken and left again leaves it so, or with MOVES
    re-centred on its selection (the bug of 12/16)"""
    with tempfile.TemporaryDirectory() as tmp, rockbox_run(Path(tmp)) as (p, s, _):
        answer = p.dev.answer
        view = ["0", ""]

        def reply(line: str) -> list[str]:
            if line == f"ls {rt.CODECTEST}":
                return [f"ls {rt.CODECTEST}:", "  ./ 0", "  ../ 0",
                        *(f"  f{i:02d}.flac 1000" for i in range(40))]
            if line == "keys S 2500" and p.dev.act == rt.ACT_MAINMENU:
                p.dev.act = rt.ACT_FILEBROWSER
                return []
            if line == "keys @64:120>64:67+ 3000":
                view[:] = ["53", " hidden"]
                return []
            if line == f"keys {STROKES[2]} {rt.SWIPE_WAIT_MS}":
                p.dev.act = rt.ACT_WPS
                return []
            if line in (f"keys {WPS_BACK} {rt.SWIPE_WAIT_MS}",
                        f"keys {STROKES[1]} {rt.SWIPE_WAIT_MS}",
                        f"keys @64:2>64:80>64:2+ {rt.SWIPE_WAIT_MS}"):
                p.dev.act = rt.ACT_FILEBROWSER
                if moves:
                    view[:] = ["48", ""]
                return []
            if line == "sel":
                return [f"sel 4/40 draw 7 list 2001f3a0 at {view[0]}{view[1]} | {rt.CODECTEST} "
                        f"| f04.flac"]
            return answer(line)
        s.features |= {rt.TOUCH_GESTURES}
        p.dev.audio = 1
        sent = len(p.dev.sent)
        with mock.patch.object(p.dev, "answer", reply), \
                mock.patch.object(rt, "image_has", return_value=True), \
                mock.patch.object(FakeTorture, "back_swipe", STROKES[1]), \
                mock.patch.object(FakeTorture, "pull_swipe", STROKES[2]), \
                mock.patch.object(FakeTorture, "wps_back_key", WPS_BACK), \
                mock.patch.object(FakeTorture, "screen", return_value="shot.png"):
            out = step_outcome(s, "pullclutch", seed)
        return out.problems, out.note, p.dev.sent[sent:]


def test_pullclutch() -> None:
    """pullclutch: Files on a long folder, scrolled by a slow drag, then the
    pull given up (down and back up in one stroke) or taken and left by the
    Back key or the back stroke; the list as it was passes, one scrolled
    elsewhere or with its selection shown fails"""
    ways = set()
    for seed in range(1, 10):
        problems, text, cmds = clutch_step(seed)
        assert problems == [], (seed, problems)
        assert "keys @64:120>64:67+ 3000" in cmds, cmds
        ways.add(text.rsplit("the pull ", 1)[1])
        if text.endswith("given up"):
            assert f"keys @64:2>64:80>64:2+ {rt.SWIPE_WAIT_MS}" in cmds, cmds
        problems, _, _ = clutch_step(seed, moves=True)
        assert any("the list at 48 px, 'f04.flac' selected, not at 53 px, no row selected"
                   in q for q in problems), problems
    assert ways == {"given up", "taken, then the Back key", "taken, then the back stroke"}


def flick_step(fling: int | None, coast: str | None, dpi: int | None = None,
               spring: bool = False, codecs: int = 40) -> tuple[list[str], str, list[str]]:
    """flick's problems, note and commands, the log after its stroke holding
    "fling FLING px/s" and COAST (each left out when None), a spring with
    SPRING, on a build with touchscreen_fling and the LCD_DPI DPI, CODECS
    files in the codectest folder (FLICK_DIR's folders made by mkfiles)"""
    with tempfile.TemporaryDirectory() as tmp, rockbox_run(Path(tmp)) as (p, s, _):
        answer = p.dev.answer
        ring = ["old"]
        made: list[str] = []

        def reply(line: str) -> list[str]:
            if line == f"ls {rt.CODECTEST}":
                return [f"ls {rt.CODECTEST}:", "  ./ 0", "  ../ 0",
                        *(f"  f{i:02d}.flac 1000" for i in range(codecs))]
            if line == f"ls {rt.FLICK_DIR}":
                return [f"ls {rt.FLICK_DIR}:", *(["  ./ 0", "  ../ 0"] if made else []),
                        *(f"  {d}/ 0" for d in made)]
            if line.startswith(f"mkfiles {rt.FLICK_DIR}/"):
                made.append(line.split()[1].rsplit("/", 1)[1])
                return []
            if line == "keys S 2500" and p.dev.act == rt.ACT_MAINMENU:
                p.dev.act = rt.ACT_FILEBROWSER  # Files, the main menu's first item
                return []
            if line == "log":
                return list(ring)
            if line.startswith("keys @"):
                ring.extend([*([f"fling {fling} px/s"] if fling is not None else []),
                             *(["spring -20 px, -300 px/s: 9 px out, back in 400 ms, 20 frames"]
                               if spring else []),
                             *([coast] if coast else [])])
                return []
            return answer(line)
        s.features |= {rt.TOUCH_GESTURES}
        sent = len(p.dev.sent)
        with mock.patch.object(p.dev, "answer", reply), \
                mock.patch.object(rt, "image_has", return_value=True), \
                mock.patch.object(FakeTorture, "lcd_dpi", dpi), \
                mock.patch.object(FakeTorture, "screen", return_value="shot.png"):
            out = step_outcome(s, "flick")
        return out.problems, out.note, p.dev.sent[sent:]


def test_flick() -> None:
    """flick: Files on the codectest folder, a stroke 3/8 of the panel up
    from 3/4 down in 120 ms (on the fake's 128x160: 60 px, 500 px/s); the
    driver's estimate within 20% of it, the coast on the curve (S = v T /
    D) and, with LCD_DPI, as far as Android's at least; an end's spring
    leaves the coast unjudged; nothing logged fails"""
    problems, text, cmds = flick_step(-480, "coast -480 px/s: 76 px in 374 ms, 23 frames", 160)
    assert problems == [], problems
    assert "keys @64:120>64:60~ 3000" in cmds and f"browse {rt.CODECTEST}/f00.flac" in cmds
    assert text == ("60 px up in 120 ms (500 px/s), estimated 480 px/s; coast 76 px in "
                    "374 ms"), text
    problems, _, _ = flick_step(-300, "coast -300 px/s: 50 px in 393 ms, 20 frames")
    assert any("the estimate is off the stroke's speed" in q for q in problems), problems
    problems, _, _ = flick_step(-480, "coast -480 px/s: 200 px in 374 ms, 23 frames")
    assert any("off the fling curve (v T / D = 76 px)" in q for q in problems), problems
    problems, _, _ = flick_step(-480, "coast -480 px/s: 40 px in 197 ms, 12 frames", 160)
    assert any("shorter than Android's 54 px at 160 dpi" in q for q in problems), problems
    problems, text, _ = flick_step(-480, "coast -480 px/s: 40 px in 197 ms, 12 frames")
    assert problems == [], problems     # no LCD_DPI: no floor
    problems, text, _ = flick_step(-480, "coast -480 px/s: 10 px in 50 ms, 3 frames",
                                   spring=True)
    assert problems == [] and text.endswith("sprung at an end (unjudged)"), (problems, text)
    problems, _, _ = flick_step(None, None)
    assert any("no fling logged" in q for q in problems), problems
    problems, _, _ = flick_step(-480, None)
    assert any("no coast logged" in q for q in problems), problems


def test_flick_folder() -> None:
    """flick where the codectest folder is short (the TS28's 21 codecs, the
    night of 12/12 skipped it): FLICK_DIR made of empty folders, Files
    opened on its first"""
    problems, _, cmds = flick_step(-480, "coast -480 px/s: 76 px in 374 ms, 23 frames",
                                   codecs=21)
    assert problems == [], problems
    assert f"mkfiles {rt.FLICK_DIR} 0" in cmds and f"mkfiles {rt.FLICK_DIR}/row39 0" in cmds
    assert f"browse {rt.FLICK_DIR}/row00" in cmds, cmds


def test_log_after() -> None:
    """the ring's lines after the last of the earlier read's last line"""
    assert rt.log_after(["a", "b"], ["a", "b", "c", "b", "d"]) == ["d"]
    assert rt.log_after(["x"], ["a", "b"]) == ["a", "b"]
    assert rt.log_after([], ["a"]) == ["a"]


def test_pullreturn_left_out() -> None:
    """pullreturn skips a build without root_menu_now_playing_over (no ELF
    here: no symbol) and leaves out the keyboard, Calibrate, the recording
    screen and a plugin, pulling nothing"""
    problems, text, cmds = menu_step("pullreturn", menus_tree("1.0.1"), features=GESTURES)
    assert problems == [] and text.startswith("skipped: the build has no "
                                              "root_menu_now_playing_over"), text
    assert not any(c.startswith("keys") for c in cmds), cmds
    with mock.patch.object(rt, "image_has", return_value=True) as has:
        for path, note in (("1.5", "the keyboard"), ("1.6", "Calibrate, whose touches are raw"),
                           ("3", "the recording screen"), ("2.1", "a plugin")):
            problems, text, cmds = menu_step("pullreturn", menus_tree(path), features=GESTURES)
            assert problems == [] and f"left out: {note}" in text, (path, problems, text)
            assert not any(STROKES[2] in c for c in cmds), cmds
    assert has.call_args.args[1] == rt.PULL_OVER_SYMBOL


def test_same_screen() -> None:
    """The screen after a pulled Now Playing: its list with the same item
    selected (a value shown may change), drawn again; a screen of its own's
    opener untouched"""
    before = rt.Sel(2, 5, 40, "Running Time: 1:02:03", "System")
    assert rt.same_screen(before, rt.Sel(2, 5, 42, "Running Time: 1:02:09", "System"), False) == ""
    assert rt.same_screen(before, rt.Sel(2, 5, 40, before.item, "System"), True) == ""
    assert rt.same_screen(before, before, False) == "its list not drawn again"
    assert rt.same_screen(before, rt.Sel(2, 5, 41, before.item, "System"), True) == \
        "a list drawn where its screen of its own was"
    assert "not 'System' with" in rt.same_screen(before, rt.Sel(0, 9, 41, "Files", "Rockbox"),
                                                 False)
    assert rt.same_screen(before, rt.Sel(3, 5, 41, "Credits", "System"), False)


def rockgpt_case(touch: bool, replies: bool = True, chips: bool = True, left_open: bool = False
                 ) -> tuple[list[str], list[str]]:
    """rockgpt's problems and commands on a player with keys or a touchscreen:
    its screen with three chips or none, then a reply's sparkle or none. A
    held key (its menu's Quit) quits it. LEFT_OPEN: the text viewer still
    runs from the step before, and `run` starts nothing over it."""
    with tempfile.TemporaryDirectory() as tmp, rockbox_run(Path(tmp)) as (p, s, _):
        if left_open:
            p.dev.plugin, p.dev.act = "text_viewer.rock", rt.ACT_PLUGIN
        w, h = s.target.lcd.width, s.target.lcd.height
        empty = Image.new("RGB", (w, h), (24, 24, 28))
        for y in (60, 80, 100) if chips else ():
            ImageDraw.Draw(empty).rectangle((w // 2 - 30, y, w // 2 + 30, y + 11),
                                            fill=rt.rgb565(*rt.ROCKGPT_CHIP))
        # a key below them, two steps off the chips' colour: not a chip
        ImageDraw.Draw(empty).rectangle((w // 2 - 6, 130, w // 2 + 6, 141),
                                        fill=rt.rgb565(62, 62, 74))
        answer = empty.copy()
        if replies:
            ImageDraw.Draw(answer).rectangle((1, 40, 7, 46), fill=rt.rgb565(*rt.ROCKGPT_SPARK))
        sent = {"keys S", f"keys @{w // 2}:106"}
        state = {"asked": False, "running": False}
        dev_answer = p.dev.answer

        def reply(line: str) -> list[str]:
            if line == f"ls {rt.ROCKS}/apps":
                return [f"ls {rt.ROCKS}/apps:", "  rockgpt.rock 38212", "  rockgpt.llm 982016"]
            if line == f"run {rt.ROCKGPT}":
                if p.dev.plugin != "-":
                    return []       # nothing starts over a running plugin
                p.dev.act, state["running"] = rt.ACT_PLUGIN, True
                return []
            if state["running"] and p.dev.act == rt.ACT_PLUGIN and line in sent:
                state["asked"] = True
            elif state["running"] and p.dev.act == rt.ACT_PLUGIN and re.match(r"keys .*[*+]", line):
                p.dev.act, state["running"] = 1, False
            return dev_answer(line)

        def shot(send: object, lcd: object) -> tuple[Image.Image, list[int]]:
            return (answer if state["asked"] else empty), []
        caps = s.target.capabilities | ({"touch"} if touch else set())
        cmds = len(p.dev.sent)
        with mock.patch.object(p.dev, "answer", reply), mock.patch.object(rt, "screenshot", shot), \
                mock.patch.object(type(s.target), "capabilities", caps):
            problems = step(s, "rockgpt")
        return problems, p.dev.sent[cmds:]


def test_rockgpt() -> None:
    """rockgpt: the last chip found on the screen, tapped there on a
    touchscreen, or one reached with Ups and Select on keys; the bot's
    sparkle, then out by the player's keys, lit throughout (t_lit.cfg
    before it runs, t_wake.cfg once it closed: it drops the shell's UI
    event, night1215 552). No chips, or no sparkle, is a failure."""
    for touch in (False, True):
        problems, cmds = rockgpt_case(touch)
        assert problems == [], (touch, problems)
        keys = [c for c in cmds if c.startswith("keys")]
        want = ["keys @64:106"] if touch else ["keys U"] * 5 + ["keys S"]
        assert keys[:len(want)] == want and len(keys) > len(want), keys     # then the exits
        assert "stop" in cmds and f"run {rt.ROCKGPT}" in cmds
        cfgs = [(i, c.rsplit("/", 1)[-1]) for i, c in enumerate(cmds) if c.startswith("cfg ")]
        run = cmds.index(f"run {rt.ROCKGPT}")
        # lit while it answers, then the usual timeouts
        assert [c for i, c in cfgs if i < run] == ["t_lit.cfg"], cmds
        assert [c for i, c in cfgs if i > run] == ["t_wake.cfg"], cmds
        assert cfgs[-1][0] > max(i for i, c in enumerate(cmds) if c.startswith("keys")), cmds
    problems, _ = rockgpt_case(True, replies=False)
    assert any("no reply within" in q for q in problems), problems
    problems, cmds = rockgpt_case(False, chips=False)
    assert any("no suggestion chips" in q for q in problems), problems
    assert not any(c in ("keys U", "keys S") for c in cmds[:5])
    # a plugin the step before left open is left first
    problems, cmds = rockgpt_case(False, left_open=True)
    assert problems == [], problems
    run = cmds.index(f"run {rt.ROCKGPT}")
    assert any(c.startswith("keys") for c in cmds[:run]), cmds


def test_rockgpt_replied() -> None:
    """The bot's turn: its sparkle, or, once a long reply scrolled that away,
    dim lines in its column above the message box. Dim text in the message
    box or below it (placeholder, disclaimer) is not the bot's, and a screen
    with no message box (loading) never counts."""
    w, h = 128, 160

    def screen(*rects: tuple[tuple[int, int, int, int], tuple[int, int, int]]) -> Image.Image:
        im = Image.new("RGB", (w, h), rt.rgb565(24, 24, 28))
        for box, rgb in rects:
            ImageDraw.Draw(im).rectangle(box, fill=rt.rgb565(*rgb))
        return im
    message_box = ((3, 112, 124, 124), rt.ROCKGPT_INPUT)
    placeholder = ((8, 116, 60, 120), rt.ROCKGPT_DIM)
    chip = ((40, 60, 88, 70), rt.ROCKGPT_CHIP)
    action_row = ((12, 95, 18, 101), rt.ROCKGPT_DIM)
    assert not rt.rockgpt_replied(screen(chip, message_box, placeholder))
    assert rt.rockgpt_replied(screen(((1, 40, 7, 46), rt.ROCKGPT_SPARK), message_box))
    assert rt.rockgpt_replied(screen(action_row, message_box, placeholder))
    assert not rt.rockgpt_replied(screen(((12, 130, 60, 136), rt.ROCKGPT_DIM), message_box))
    assert not rt.rockgpt_replied(screen(action_row))       # no message box: not the chat


def test_coverage_file_per_player() -> None:
    ws = Workspace(Path("/w"), {"paths": {"build": "out"}})
    assert rt.coverage_file(FakePlayer(ws)) == Path("/w/out/menu-coverage-rbfake.json")
    ws = Workspace(Path("/w"), {"targets": {"rbfake": {"menu_coverage": "m.json"}}})
    assert rt.coverage_file(FakePlayer(ws)) == Path("/w/m.json")


def test_free_drift() -> None:
    d = gen.FreeDrift(budget=16 * 1024, window=8)
    assert [d.add(100000) for _ in range(8)] == [None] * 8
    assert d.add(60000) is None                  # one dip: the window's ceiling holds
    assert [d.add(90000) for _ in range(7)] == [None] * 7      # within the budget
    lows = [d.add(80000) for _ in range(8)]
    assert lows[:7] == [None] * 7
    assert lows[7] == ("free memory: ceiling 80000 B, 20000 B down over 24 settled readings "
                       "since the boot")
    assert [d.add(80000) for _ in range(8)] == [None] * 8      # measured from there on
    # the playback buffer held (a target that keeps it after a stop): free is
    # what it left, and a leak shrinks it; its readings are a state of their own
    assert [d.add(4000, 2400000) for _ in range(8)] == [None] * 8
    assert [d.add(80000) for _ in range(8)] == [None] * 8      # released again
    assert [d.add(4000, 2380000) for _ in range(7)] == [None] * 7
    assert d.add(4000, 2380000) == ("free memory and the held playback buffer: ceiling "
                                    "2384000 B, 20000 B down over 16 settled readings "
                                    "since the boot")
    d.reset()
    assert not d.reference and not d.readings
    # a skin loaded (health's skins): its heap is a new level, not a leak
    assert [d.add(100000, 0, 2) for _ in range(8)] == [None] * 8
    assert [d.add(40000, 0, 3) for _ in range(16)] == [None] * 16
    assert d.reference == {False: 40000}


def test_ledger() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "docs" / "ledger.csv"
        row = gen.LedgerRow("20261105-101500", 1.234, 40, 2, 1, 7, "codecs fs")
        gen.ledger_append(path, row)
        gen.ledger_append(path, row)
        assert path.read_text().splitlines()[0] == gen.LEDGER_HEAD
        assert gen.ledger_rows(path) == [gen.LedgerRow("20261105-101500", 1.23, 40, 2, 1, 7,
                                                       "codecs fs")] * 2
    assert gen.ledger_totals([]) == ["no torture runs in the ledger"]


def test_real_ledger() -> None:
    """yp3dev's ledger reads as the suite writes it (a note after the
    scenarios has commas of its own)"""
    if not LEDGER.exists():
        raise Skip(f"no {LEDGER}")
    lines = LEDGER.read_text().splitlines()
    assert lines[0] == gen.LEDGER_HEAD
    rows = gen.ledger_rows(LEDGER)
    assert len(rows) == len([x for x in lines[1:] if x])
    assert [r.csv().split(",", 1)[0] for r in rows] == [x.split(",", 1)[0] for x in lines[1:] if x]
    totals = gen.ledger_totals(rows)
    assert totals[0].startswith(f"{len(rows)} torture runs on hardware")


def test_night_settings() -> None:
    """--set goes into every boot's run request, over the suite's own; a
    night run's speaker=0 (the image holds the amplifier off) leaves out
    amp, which needs the speaker on, and wake, whose alarm boot has no
    run settings"""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / "rockbox.elf").write_bytes(one_segment(0x10000000, b"speaker\0"))  # reads it
        p, _, _ = sim_run(root, ["sim-ok", "sim-crash"], 6, settings={"speaker": "0"})
        assert len(p.launches) >= 2 and all(r.settings.get("speaker") == "0"
                                            for r in p.launches)
    ws = Workspace(Path("/nonexistent"))
    with mock.patch.object(FakeTorture, "features", frozenset({rt.AMP, rt.ALARM_WAKE})):
        day = engine.scenarios_for(FakeTorture(FakePlayer(ws), Path("x.elf")))
        night = engine.scenarios_for(FakeTorture(FakePlayer(ws), Path("x.elf"),
                                                 settings={"speaker": "0"}))
    assert {"amp", "wake"} <= set(day) and not {"amp", "wake"} & set(night)
    # bluetooth=off holds the radio off: no PC link, so no bt-* step (one
    # would turn the radio on), and the report says why
    bt = Workspace(Path("/nonexistent"), {"targets": {"rbfake": {"bt_address": PLAYER}}})
    on = FakeTorture(FakePlayer(bt), Path("x.elf"))
    off = FakeTorture(FakePlayer(bt), Path("x.elf"), settings={"bluetooth": "off"})
    assert on.pc and set(BT_WEIGHTS) <= set(engine.scenarios_for(on))
    assert off.pc is None and not set(BT_WEIGHTS) & set(engine.scenarios_for(off))
    assert "bt-* steps left out: the run's --set bluetooth=off" in off.report_lines()
    assert not any("bluetooth=off" in ln for ln in on.report_lines())


def test_bluetooth_on() -> None:
    """--set bluetooth=on, which the dev config cannot carry: the boots get
    bluetooth=card (no override), t_default.cfg turns the radio on at each
    boot, after the card's own setting is read, and that goes back at the
    end; a build that reads no bluetooth setting is refused before the run"""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / "rockbox.elf").write_bytes(one_segment(0x10000000, b"bluetooth\0"))
        with rockbox_run(root, settings={"bluetooth": "on"}) as (p, s, _):
            assert s.bt_forced and s.run_settings == {"bluetooth": "card"}
            assert p.requests[0].settings["bluetooth"] == "card"
            default = p.card / "rbtest" / "t_default.cfg"
            assert default.read_text().endswith("bluetooth: on\n")
            sent = [ln.split(" > ", 1)[1] for ln in s.transcript if " > " in ln]
            assert sent.index("set bluetooth") < sent.index("cfg /rbtest/t_default.cfg")
            assert s.bt_card == p.dev.settings["bluetooth"] == "on"     # the fake card's
            s.wrap_up()                         # on already: nothing to put back
            assert not any(ln.endswith("> set bluetooth: on") for ln in s.transcript)
            s.bt_card = "off"                   # a card with the radio off
            s.wrap_up()
            assert any(ln.endswith("> set bluetooth: off") for ln in s.transcript)
            assert p.dev.settings["bluetooth"] == "off"
        (root / "rockbox.elf").write_bytes(one_segment(0x10000000, b"speaker\0"))
        try:
            with rockbox_run(root, settings={"bluetooth": "on"}):
                pass
        except RunConfigError as e:
            assert "bluetooth: rockbox.elf reads no such run setting" in str(e), e
        else:
            raise AssertionError("a build without Bluetooth took bluetooth=on")


def test_on_the_meter() -> None:
    """A player whose USB port is the FNB58's leaves out the USB cycles (usb,
    usbconfig's session, bt-disturb's) and says so in the report; on its own
    port it keeps them"""
    pin = {"targets": {FakePlayer.name: {"usb_port": "5-3.2"}}}
    own = FakeTorture(FakePlayer(Workspace(Path("/nonexistent"), pin)), Path("x.elf"))
    metered = FakeTorture(FakePlayer(Workspace(Path("/nonexistent"),
                                               pin | {"fnb58": {"port": "5-3.2"}})),
                          Path("x.elf"))
    assert {"usb", "usbconfig"} <= set(engine.scenarios_for(own)) and not own.on_meter
    assert not {"usb", "usbconfig"} & set(engine.scenarios_for(metered))
    assert rt.USB_CYCLE not in metered.features
    assert any("On the FNB58 (USB port 5-3.2)" in ln for ln in metered.report_lines())


def test_simulated_run() -> None:
    """Steps through the engine: problems, a crash, a hang, a power-off the
    player expects, each collected and the player booted again; the report
    and the ledger line"""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        only = ["sim-ok", "sim-fail", "sim-glitch", "sim-crash", "sim-hang", "sim-poweroff"]
        p, s, steps = sim_run(root, only, 24)
        assert len(steps) == 24
        by = {n: [x for x in steps if x.name == n] for n in only}
        assert all(by.values()), {n: len(v) for n, v in by.items()}
        assert all(x.ok for x in by["sim-ok"] + by["sim-poweroff"])
        assert all(x.problems == ["a problem of its own"] for x in by["sim-fail"])
        assert all(x.problems == ["underruns +1"] for x in by["sim-glitch"])
        crashed = by["sim-crash"] + by["sim-hang"]
        assert all(x.problems[0] == "LOST" for x in crashed)
        out = root / "run"
        crash_files = sorted(out.glob("crash-*.txt"))
        assert len(crash_files) == len(crashed) + len(by["sim-poweroff"])
        texts = [f.read_text() for f in crash_files]
        assert sum("== crash: *PANIC* Stkov main" in t for t in texts) == len(by["sim-crash"])
        assert sum(t.startswith("no reply to: hang") for t in texts) == len(by["sim-hang"])
        assert sum(t.startswith("power-off (expected): shell gone during: poweroff")
                   for t in texts) == len(by["sim-poweroff"])
        assert all("== commands" in t and "== dev log (tail)" in t for t in texts)
        assert "'half a li'" in next(t for t in texts if "PANIC" in t)
        # a boot for the run, one after each return
        assert len(p.launches) == 1 + len(crash_files)
        assert all(r.seconds == 0 and r.usb for r in p.launches)
        assert (s.crashes, s.returns) == (len(crashed), len(by["sim-poweroff"]))
        report = (out / "report.md").read_text()
        assert f"crashes/hangs: {len(crashed)}, expected returns: {len(by['sim-poweroff'])}" \
            in report
        assert f"| sim-glitch | {len(by['sim-glitch'])} | {len(by['sim-glitch'])} |" in report
        (row,) = gen.ledger_rows(root / "ledger.csv")
        assert (row.steps, row.failures, row.crashes, row.seed) == \
            (24, sum(not x.ok for x in steps), len(crashed), 3)
        assert row.scenarios == " ".join(sorted(only))


def test_weight_zero() -> None:
    """A weight of 0 leaves a scenario out of the steps and of the run's
    first line"""
    lines: list[str] = []
    with tempfile.TemporaryDirectory() as tmp:
        _, _, steps = sim_run(Path(tmp), ["sim-ok", "sim-fail"], 8, weights={"sim-fail": 0},
                              echo=lines.append)
    assert [x.name for x in steps] == ["sim-ok"] * 8
    assert lines[0].endswith(", scenarios sim-ok")


def test_only_runs_one_off_by_default() -> None:
    """--only naming a scenario of weight 0 runs it; --weights 0 still
    leaves it out"""
    with tempfile.TemporaryDirectory() as tmp:
        _, _, steps = sim_run(Path(tmp), ["sim-off"], 4)
    assert [x.name for x in steps] == ["sim-off"] * 4
    with tempfile.TemporaryDirectory() as tmp:
        _, _, steps = sim_run(Path(tmp), ["sim-ok", "sim-off"], 4, weights={"sim-off": 0})
    assert [x.name for x in steps] == ["sim-ok"] * 4


def test_simulated_leak() -> None:
    """Free memory read after settled steps: a slow leak fails the step where
    the ceiling falls past the budget, once"""
    with tempfile.TemporaryDirectory() as tmp:
        _, _, steps = sim_run(Path(tmp), ["sim-leak"], 16)
    failed = [x for x in steps if not x.ok]
    # 3000 B a step: the first 8 readings make the reference (97000); the
    # ceiling of the last 8 (79000 at reading 14) is the first over 16 KiB below
    assert [x.step for x in failed] == [14]
    assert failed[0].problems[0].startswith("free memory: ceiling 79000 B, 18000 B down")


def test_keys_fit_the_shell_line() -> None:
    with tempfile.TemporaryDirectory() as tmp, rockbox_run(Path(tmp)) as (p, s, _):
        script = " ".join(random.Random(4).choices(rt.MONKEY_KEYS, rt.MONKEY_WEIGHTS, k=60))
        p.dev.sent.clear()
        s.keys(script)
        assert len(p.dev.sent) > 1 and all(x.startswith("keys ") for x in p.dev.sent)
        assert " ".join(x.removeprefix("keys ") for x in p.dev.sent) == script


class SelList:
    """A menu as `sel` and `keys` see it: Downs and Ups move the selection
    (wrapping) unless the UI drops them (the Nth presses in DROP, counted
    from 1), Select opens the next level with its first item selected"""

    def __init__(self, drop: set[int], start: int = 0, count: int = 10,
                 names: list[str] | None = None) -> None:
        self.drop, self.at, self.count = drop, start, count
        self.names = names or [f"item {i}" for i in range(count)]
        self.presses = self.draws = 0
        self.selected: list[int] = []

    def sh(self, line: str, timeout: float = 120.0) -> list[str]:
        if line == "health":
            return ["health up 30 s audio 0 elapsed 0/0 underruns 0/0 stalls 0 maxstall 0 "
                    "ui_late 0 ui_age 6 free 18912 cpu 64 act 3 plugin - db 0"]
        assert line == "sel", line
        return [f"sel {self.at}/{self.count} draw {self.draws} | Menu | {self.names[self.at]}"]

    def keys(self, script: str) -> None:
        for k in script.split():
            if k in ("D", "U"):
                self.presses += 1
                if self.presses not in self.drop:
                    self.at = (self.at + (1 if k == "D" else -1)) % self.count
                    self.draws += 1
            elif k == "S":
                self.selected.append(self.at)
                self.at = 0
                self.draws += 1


def test_walk_confirms_each_level() -> None:
    """A Down the UI dropped is pressed again before Select; a main menu
    entry starts wherever the selection was; a build without `sel` gets the
    keys blind"""
    with tempfile.TemporaryDirectory() as tmp, rockbox_run(Path(tmp)) as (p, s, _):
        s.tree = []
        ui = SelList(drop={2, 4})
        with mock.patch.object(s, "sh", ui.sh), mock.patch.object(s, "keys", ui.keys):
            s.walk_to("3.2.0.1", 2000)
        assert ui.selected == [3, 2, 0, 1]
        ui = SelList(drop=set(), start=2)
        with mock.patch.object(s, "sh", ui.sh), mock.patch.object(s, "keys", ui.keys), \
                mock.patch.object(s, "home", return_value=True):
            s.menu("recording")
        assert ui.selected == [s.main_menu.index("recording")]
        sent = len(p.dev.sent)
        s.walk_to("1.0", 2000)
        assert [x for x in p.dev.sent[sent:] if x.startswith(("keys", "sel"))] == \
            ["keys D 150", "sel", "keys S 1500", "sel", "keys S 2000"]


def test_walk_finds_an_item_the_tree_left_out() -> None:
    """The tree has no File View (its callback hides it outside Settings):
    the walk to System at tree index 3 finds it one further down; an item
    whose name is in no list gets a note and its index"""
    names = ["While Playing Screen", "Playlists", "File View", "Database", "Display", "System"]
    with tempfile.TemporaryDirectory() as tmp, rockbox_run(Path(tmp)) as (_, s, _):
        tree = [n for n in names if n != "File View"]
        s.tree = [rt.MenuNode("0", "M", "Settings")] + [
            rt.MenuNode(f"0.{i}", "M", n) for i, n in enumerate(tree)]
        ui = SelList(drop=set(), count=len(names), names=names)
        with mock.patch.object(s, "sh", ui.sh), mock.patch.object(s, "keys", ui.keys):
            s.walk_to("0.4", 2000)
            assert ui.selected == [0, names.index("System")]
            s.tree[-1] = rt.MenuNode("0.4", "M", "Bluetooth: Off")
            s.walk_to("0.4", 2000)
        assert ui.selected[2:] == [0, 4]
        assert "'Bluetooth: Off' (menu tree 0.4) is not in the list" in s.notes[-1]


def test_database_refusals_are_not_failures() -> None:
    """Database stays shut when music holds the memory: the low memory
    yesno, or the commit tagcache delays to the next boot; anything else
    that leaves the main menu is a failure"""
    cases = [([("yesno", "Not enough memory for the database. Continue?")], "not enough memory"),
             ([("splash", rt.DB_COMMIT_DELAYED)], "waits for a reboot"),
             ([("splash", "No files")], None)]
    for msgs, why in cases:
        with tempfile.TemporaryDirectory() as tmp, rockbox_run(Path(tmp)) as (_, s, _), \
                mock.patch.object(s, "music"), mock.patch.object(s, "home", return_value=True), \
                mock.patch.object(s, "menu", return_value=rt.ACT_MAINMENU), \
                mock.patch.object(s, "msgs", return_value=msgs), \
                mock.patch.object(s, "menu_fail") as fail:
            got = rt.dbdeep(s)
            if why:
                assert got and why in got and not fail.called
            else:
                assert got is None and "gave activity" in fail.call_args.args[0]


def test_plugin_keys_stop_when_the_plugin_quits() -> None:
    """Random keys go to the plugin only: none after it quit"""
    with tempfile.TemporaryDirectory() as tmp, rockbox_run(Path(tmp)) as (p, s, _):
        sent = len(p.dev.sent)
        with mock.patch.object(s, "in_plugin", side_effect=[True, True, False]):
            s.plugin_keys(["L", "S", "D", "S"])
        assert [x for x in p.dev.sent[sent:] if x.startswith("keys")] == ["keys L", "keys S"]


def test_close_plugin_stops_mid_chord() -> None:
    """An exit chord that quits the plugin halfway: the rest of it is not
    sent (it would work the main menu), nor any later exit"""
    with tempfile.TemporaryDirectory() as tmp, rockbox_run(Path(tmp)) as (p, s, _):
        sent = len(p.dev.sent)
        first = rt.PLUGIN_EXITS[0].split()
        quits_after = len(first) + 1
        with mock.patch.object(s, "in_plugin",
                               side_effect=[True] * quits_after + [False]):
            assert s.close_plugin()
        keys = [x for x in p.dev.sent[sent:] if x.startswith("keys")]
        assert keys == [f"keys {k}" for k in (first + rt.PLUGIN_EXITS[1].split())[:quits_after]]


def test_close_plugin_tries_the_exits_twice() -> None:
    """A plugin that one exit moves to a screen an earlier exit leaves: the
    second pass gets it out; one that no exit leaves gets every exit twice"""
    exits = [k for script in rt.PLUGIN_EXITS for k in script.split()]
    with tempfile.TemporaryDirectory() as tmp, rockbox_run(Path(tmp)) as (p, s, _):
        sent = len(p.dev.sent)
        quits_after = len(exits) + 3
        with mock.patch.object(s, "in_plugin", side_effect=[True] * quits_after + [False]):
            assert s.close_plugin()
        keys = [x for x in p.dev.sent[sent:] if x.startswith("keys")]
        assert keys == [f"keys {k}" for k in (exits * 2)[:quits_after]]
        sent = len(p.dev.sent)
        with mock.patch.object(s, "in_plugin", return_value=True):
            assert not s.close_plugin()
        keys = [x for x in p.dev.sent[sent:] if x.startswith("keys")]
        assert keys == [f"keys {k}" for k in exits * 2]


def test_a_known_exit_refusal_is_not_a_failure() -> None:
    """Sudoku with a conflict on its board keeps every exit and says so: a
    note and a reboot; without the splash, or another plugin, a failure"""
    cases = [("games/sudoku.rock", [("splash", "Illegal move!")], False),
             ("games/sudoku.rock", [], True),
             ("games/bubbles.rock", [("splash", "Illegal move!")], True)]
    for plugin, msgs, fails in cases:
        with tempfile.TemporaryDirectory() as tmp, rockbox_run(Path(tmp)) as (_, s, _), \
                mock.patch.object(rt.time, "sleep"), mock.patch.object(s, "plugin_keys"), \
                mock.patch.object(s, "close_plugin", return_value=False), \
                mock.patch.object(s, "msgs", return_value=msgs), \
                mock.patch.object(s, "screen", return_value="shot.png"), \
                mock.patch.object(s, "boot") as boot, mock.patch.object(s, "fail") as fail:
            assert rt.try_plugin(s, plugin) == plugin
            assert fail.called == fails and boot.called
            assert fails or "refused to quit" in s.notes[-1]


def test_a_known_plugin_splash_is_expected_for_its_step() -> None:
    """Key Remap's "Error Saving" for its empty keymap is expected in the
    step that runs it; from another plugin it is a problem"""
    saving = [("splash", "Error Saving")]
    for plugin, expected in [("apps/keyremap.rock", True), ("apps/text_editor.rock", False)]:
        with tempfile.TemporaryDirectory() as tmp, rockbox_run(Path(tmp)) as (_, s, _), \
                mock.patch.object(rt.time, "sleep"), mock.patch.object(s, "plugin_keys"), \
                mock.patch.object(s, "close_plugin", return_value=True):
            assert rt.try_plugin(s, plugin) == plugin
            problems = rt.message_problems(saving, *s.step_expected)
            assert problems == ([] if expected else ['splash "Error Saving"'])


def test_library_track_backs_out_of_dead_ends() -> None:
    """A stock card's folders hold no music: the walk backs out of them and
    finds the album; no library at all: None, within LIBRARY_LS listings"""
    def card(tree: dict[str, list[str]]) -> Callable[..., list[str]]:
        def sh(line: str, **_: object) -> list[str]:
            listed.append(line)
            folder = line.removeprefix("ls ")
            return [f"ls {folder}:", *(f"  {e} 0" for e in tree.get(folder, []))]
        return sh

    stock = {"/": ["Picture/", "Video/", "Recordings/", "codectest/", "rbtest/", "Artist/",
                   "Single.mp3"],
             "/Picture": ["./", "../", "001.jpg"], "/Video": ["clip.avi", "Old/"],
             "/Video/Old": ["a.avi"], "/Recordings": [], "/codectest": ["mp3_320.mp3"],
             "/rbtest": ["tone.mp3"], "/Artist": ["Notes/", "Album/"],
             "/Artist/Notes": ["x.txt"], "/Artist/Album": ["01 song.flac", "cover.jpg"]}
    listed: list[str] = []
    with tempfile.TemporaryDirectory() as tmp, rockbox_run(Path(tmp)) as (_, s, _):
        with mock.patch.object(s, "sh", card(stock)):
            for seed in range(20):
                s.rng = random.Random(seed)
                assert s.library_track(album=True) == "/Artist/Album/01 song.flac", seed
                assert s.library_track() == "/Single.mp3", seed
        assert "ls /codectest" not in listed and "ls /rbtest" not in listed
        assert "ls /Video/Old" in listed                    # a dead end two folders down
        bare = {"/": [f"D{i}/" for i in range(30)], **{f"/D{i}": ["x/", "y/"] for i in range(30)}}
        listed.clear()
        with mock.patch.object(s, "sh", card(bare)):
            assert s.library_track() is None
        assert len(listed) == rt.LIBRARY_LS


def test_card_files_put_back() -> None:
    """Random keys that delete the run's folder (Files: "Delete?", yes,
    night1215 638): its settings files and the tone (made again) go back on
    the card over mass storage, then a boot, with a note; a step without
    such a delete leaves the card alone"""
    with tempfile.TemporaryDirectory() as tmp, rockbox_run(Path(tmp)) as (p, s, _):
        folder = p.card / s.card_dir.lstrip("/")

        def tone(out: Path) -> list[Path]:
            (out / "tone.mp3").write_bytes(b"ID3")
            return [out / "tone.wav", out / "tone.mp3"]
        with mock.patch.object(rt.media, "tone", tone):
            stored = len(p.storage_boots)
            assert step_outcome(s, "monkey").problems == []
            assert len(p.storage_boots) == stored             # nothing deleted
            for f in folder.iterdir():
                f.unlink()
            folder.rmdir()
            p.dev.msgs += [f"yesno Delete? / {s.card_dir}", f"splash Deleting... {s.card_dir}"]
            boots = len(p.requests)
            out = step_outcome(s, "monkey")
        assert out.problems == [], out
        assert f'"Deleting... {s.card_dir}": the run\'s files put back' in out.note, out
        assert (folder / "tone.mp3").read_bytes() == b"ID3"
        assert (folder / "t_wake.cfg").read_text() == rt.CFGS["t_wake.cfg"]
        assert len(p.storage_boots) == stored + 1 and len(p.requests) == boots + 1


def test_boot_and_steps() -> None:
    """A new player's suite with RockboxTorture's defaults: the settings files
    on its card over mass storage once, before the boot with the shell;
    steps, and what every step is checked for"""
    with tempfile.TemporaryDirectory() as tmp, rockbox_run(Path(tmp)) as (p, s, _):
        assert p.storage_boots == [Path(tmp) / "rockbox.elf"]
        assert sorted(f.name for f in (p.card / "rbtest").iterdir()) == \
            sorted([*rt.CFGS, "tone.mp3"])
        assert (p.card / "rbtest" / "t_wake.cfg").read_text() == rt.CFGS["t_wake.cfg"]
        # the lcdfill skin where Rockbox opens skins, and t_nobar.cfg naming it
        ((sbs, text),) = rt.FILL_SBS.items()
        assert (p.card / sbs.lstrip("/")).read_text() == text
        assert f"sbs: {sbs}\n" in (p.card / "rbtest" / "t_nobar.cfg").read_text()
        (req,) = p.requests
        assert (req.seconds, req.usb, req.settings) == (0, True, {})
        assert f"play {rt.PROBE}" in p.dev.sent
        # no charge limit for a player without one
        assert (p.card / "rbtest" / "t_default.cfg").read_text() == rt.CFGS["t_default.cfg"]
        # the run's light look from the boot on, before crawl saves its settings
        assert "cfg /rbtest/t_default.cfg" in p.dev.sent
        assert (s.tone, s.theme_cfgs[-1]) == ("/rbtest/tone.mp3", "/rbtest/t_default.cfg")
        assert s.library_track(album=True) is None      # codectest/ and rbtest/ are no albums
        for name in ("codecs", "decode", "meta", "fs"):
            assert step(s, name) == [], name
        assert any(x.startswith("mkcheck /torture") for x in p.dev.sent)
        # what every step is checked for
        p.dev.msgs.append("splash Error accessing playlist control file")
        o = step_outcome(s, "meta")
        assert o.problems == ['messages: splash "Error accessing playlist control file"']
        # the step file has the messages judged
        after = o.output.split("\nAfter the step:\n", 1)[1]
        assert "msg 1 splash Error accessing playlist control file" in after
        p.dev.msgs.append("decode ea613a3d 161280 /codectest/mp3_320.mp3")
        assert step(s, "meta") == []
        p.dev.msgs.append("decode 0badf00d 161280 /codectest/mp3_320.mp3")
        assert step(s, "meta") == ["messages: decode hash 0badf00d differs from ea613a3d "
                                   "(/codectest/mp3_320.mp3, 161280 frames)"]
        p.dev.charging, p.dev.level = True, 85          # no charge limit: a reading only
        assert step(s, "meta") == []
        p.dev.glitch_on = "mkfiles"
        assert step(s, "fs") == ["underruns +1"]
        p.dev.glitch_on = ""
        # a play of a missing file stops; one that sits in "playing" fails
        assert step(s, "missing") == []
        p.dev.stuck_on_missing = True
        (problem,) = step(s, "missing")
        assert problem.startswith("still playing (/rbtest/missing-") and "a missing file" in problem
        p.dev.stuck_on_missing = False
        assert s.tally == {"codecs": [1, 0, 0], "decode": [1, 0, 0], "meta": [5, 2, 0],
                           "fs": [2, 1, 0], "missing": [2, 1, 0]}
        # the recording screen left up by the last step's keys (it holds the
        # audio, and Left there is the gain): Home leaves it before a play
        p.dev.act = 3
        sent = len(p.dev.sent)
        assert step(s, "codecs") == []
        assert p.dev.act == 1 and any("UL" in x for x in p.dev.sent[sent:])
        # a recording from the microphone: the shared shell tunes only with its screen
        step(s, "record", seed=3)
        assert any(x.startswith("rec ") and " mic mono " in x for x in p.dev.sent)
        assert not any(x.startswith("fm") for x in p.dev.sent)


def test_wait_within() -> None:
    """A playing check ends 5 s before the track does, counted from where it
    is: a 20 s file read ~1 s in (TS17 torture 15 step 115)"""
    with tempfile.TemporaryDirectory() as tmp, rockbox_run(Path(tmp), "") as (_, s, _):
        with mock.patch.object(s, "playing", return_value=rt.Status(1, 975, 20023, 44100, "x")):
            assert abs(s.wait_within(18) - 14.048) < 1e-9
            assert s.wait_within(8) == 8
        with mock.patch.object(s, "playing", return_value=rt.Status(1, 0, 0, 0, "x")):
            assert s.wait_within(18) == 18                  # no length yet


def test_sink_left_on_bluetooth() -> None:
    """A step that leaves the output on Bluetooth with no device linked
    fails, and the output goes back to the built-in one"""
    with tempfile.TemporaryDirectory() as tmp, rockbox_run(Path(tmp), "") as (p, s, _):
        assert step(s, "meta") == []                    # linked to this PC: fine
        p.dev.bt_addr, p.dev.sink = None, 1
        assert step(s, "meta") == ["output left on Bluetooth with no device linked "
                                   "(set back to the built-in one)"]
        assert p.dev.sink == 0
        assert step(s, "meta") == []


def test_bt_setup_after_a_run_cut_short() -> None:
    """The first bt step after a run was cut short in a Bumble step: the
    adapter reclaimed, and the player, which kept this PC's key that BlueZ
    forgot, paired again at once (no connects that cannot get through)"""
    with tempfile.TemporaryDirectory() as tmp, rockbox_run(Path(tmp), "") as (p, s, pc):
        assert pc is not None
        s.bt_known, pc.knows, pc.reclaimed = False, False, 0     # a new run
        p.dev.drop()
        sent = len(p.dev.sent)
        assert step(s, "bt-churn") == []
        assert pc.reclaimed == 1 and pc.agents == 1 and pc.knows and p.dev.bt_addr == PC
        connects = [x for x in p.dev.sent[sent:] if x.startswith("bt stack connect")]
        assert len(connects) == 2, connects         # the pairing's, churn's own
        # the music repeats while the step works the stream, and not after
        new = p.dev.sent[sent:]
        on, off = new.index("repeat 1"), len(new) - 1 - new[::-1].index("repeat 0")
        at = [i for i, x in enumerate(new) if x.startswith("bt stack connect")]
        assert on < at[-1] < off, new


def test_bt_setup_adapter_not_answering() -> None:
    """An adapter that does not answer at setup (busy with other players'
    links) skips the bt steps for BT_RETRY_S, not for the rest of the run;
    the report counts them as skipped"""
    with tempfile.TemporaryDirectory() as tmp, rockbox_run(Path(tmp), "") as (p, s, pc):
        assert pc is not None
        s.bt_known, pc.reclaimed, pc.unanswered = False, 0, 1
        for _ in range(2):
            out = step_outcome(s, "bt-churn")
            assert out.problems == [] and out.skipped
            assert out.note.startswith("skipped: BlueZ has no adapter") and "15 min" in out.note
        assert pc.reclaimed == 1                    # not tried again within the wait
        p.dev.clock.now += rt.BT_RETRY_S
        assert step(s, "bt-churn") == []
        assert pc.reclaimed == 2 and s.bt_off == ""
        assert s.tally["bt-churn"] == [3, 0, 2]
        assert "| bt-churn | 3 | 0 | 2 |" in (s.out / "report.md").read_text()


def test_bt_churn_keys_only_while_playing() -> None:
    """bt-churn sends Now Playing's keys only while something plays or is
    paused: stopped, they would work the file browser (and opened a video)"""
    with tempfile.TemporaryDirectory() as tmp, rockbox_run(Path(tmp), "") as (p, s, pc):
        assert pc is not None
        audio: list[int] = []           # the audio status at each churn key
        answer = p.dev.answer

        def watch(line: str) -> list[str]:
            if line.startswith("keys") and line not in ("keys UL 500", "keys UL 500 UL 500"):
                audio.append(p.dev.audio)
            return answer(line)
        with mock.patch.object(p.dev, "answer", watch):
            for seed in range(1, 9):
                assert step(s, "bt-churn", seed) == [], seed
        assert audio and 0 not in audio, audio


def test_bt_forget_and_pair_again() -> None:
    """bt-forget: the player forgets this PC and pairs again through the
    agent; a setup that finds both keys gone (a Bumble peer's step cut
    short) pairs through it too"""
    with tempfile.TemporaryDirectory() as tmp, rockbox_run(Path(tmp), "") as (p, s, pc):
        assert pc is not None
        assert step(s, "bt-forget") == []
        assert f"bt stack forget {PC}" in p.dev.sent and pc.agents == 1
        assert p.dev.bt_paired and p.dev.bt_addr == PC
        p.dev.bt_paired, pc.knows = False, False
        p.dev.drop()
        assert step(s, "bt-churn") == []
        assert pc.agents == 2 and p.dev.bt_addr == PC
        # nothing answers its page: the setup fails, both sides tried, and
        # again after a USB reset of this PC's adapter
        p.dev.bt_paired, pc.knows = False, False
        p.dev.drop()
        with mock.patch.object(FakePcLink, "answers", return_value=False):
            problems = step(s, "bt-churn")
        assert len(problems) == 1 and problems[0].startswith(
            "bt setup: no connection from either side within 25 s"), problems
        assert "paired False" in problems[0] and pc.agents == 6 and pc.usb_resets == 1
        (fail, _) = sorted(Path(tmp).glob("*-bt-fail*.txt"), key=lambda f: len(f.name))
        text = fail.read_text()
        assert "--- bluetoothctl connect" in text and "--- sh log" in text
        assert "lmp" not in text and "link table" not in text   # a player's own traces only


def test_bt_setup_usb_reset() -> None:
    """Links that come up with no data, this PC's adapter's fault
    (2026-11-05): the setup USB-resets the adapter once, and the player
    then connects"""
    with tempfile.TemporaryDirectory() as tmp, rockbox_run(Path(tmp), "") as (p, s, pc):
        assert pc is not None
        p.dev.drop()
        pc.dead = True
        assert step(s, "bt-churn") == []
        assert pc.usb_resets == 1 and p.dev.bt_addr == PC


def test_bt_capture() -> None:
    """bt-capture: the tone's loud part as this PC records it"""
    def record(gap: tuple[float, float] | None) -> Callable[[Path, str, float], None]:
        def fake(wav: Path, sink: str, seconds: float) -> None:
            assert sink == "arb_null" and rt.CAPTURE_S[0] <= seconds <= rt.CAPTURE_S[1]
            tone_wav(wav, seconds, gap)
        return fake

    with tempfile.TemporaryDirectory() as tmp, rockbox_run(Path(tmp), "") as (p, s, _):
        with mock.patch.object(rt.pcsink, "record", record(None)):
            assert step(s, "bt-capture") == []
        assert "play /rbtest/tone.mp3" in p.dev.sent
        with mock.patch.object(rt.pcsink, "record", record((2.0, 0.03))):
            problems = step(s, "bt-capture")
        assert len(problems) == 1 and "1 dropouts (s, ms): [(2.0, 29)]" in problems[0], problems


def test_bt_rate() -> None:
    """bt-rate: the 48 kHz files queued on the built-in output while the
    link is down must play on when it comes back (the stream at 44.1 kHz on
    a build without `status full`'s freq), then a 44.1 kHz file plays"""
    with tempfile.TemporaryDirectory() as tmp, rockbox_run(Path(tmp), "") as (p, s, _):
        sent = len(p.dev.sent)
        assert step(s, "bt-rate") == []
        plays = [x for x in p.dev.sent[sent:] if x.startswith("play /stress/")]
        assert len(plays) == 2, plays
        assert sorted(plays[0][5:].split(";")) == ["/stress/flac_16_48.flac",
                                                   "/stress/mp3_cbr192_48k.mp3"]
        assert plays[1] in ("play /stress/wav_16_44.wav", "play /stress/aiff_16_44.aiff")
        assert p.dev.bt_addr == PC
        # a build that remade the buffer under them: playback stopped
        p.dev.stops_on_rate = True
        problems = step(s, "bt-rate")
        assert len(problems) == 1 and problems[0].endswith(
            "audio 0 after the output moved to the headset"), problems


def test_bt_busy() -> None:
    """bt-busy: the headset comes and goes in the recording screen and in a
    game, which drop the stack's audio event; the output follows once they
    are left. A stack that posts the event once leaves it behind."""
    with tempfile.TemporaryDirectory() as tmp, rockbox_run(Path(tmp), "") as (p, s, _):
        def recording(_: str) -> int:
            p.dev.act = 3
            return 3

        with mock.patch.object(s, "menu", side_effect=recording):
            notes = []
            for seed in range(12):
                outcome = step_outcome(s, "bt-busy", seed)
                assert outcome.problems == [], outcome
                notes.append(outcome.note)
                assert (p.dev.act, p.dev.bt_addr, p.dev.sink) == (1, PC, 1)
            assert {n.split(":")[1] for n in notes} == {
                f" the headset {case} in {screen}" for case in ("comes", "goes")
                for screen in ("the recording screen", "a game")}, notes
            assert all(": sink 0 in it, 1 0 s after" in n or ": sink 1 in it, 0 0 s after" in n
                       for n in notes), notes
            assert f"run {rt.BUSY_GAME}" in p.dev.sent
            p.dev.bt_repeats = False
            problems = [x for seed in range(6) for x in step(s, "bt-busy", seed)]
            assert any(x.endswith("the output still on sink 0 4 s after the screen")
                       for x in problems), problems


def test_bt_resume_leaves_recording() -> None:
    """A streaming check first leaves a recording screen that browsing
    reached (torture 17 step 75), then plays from the library"""
    with tempfile.TemporaryDirectory() as tmp, rockbox_run(Path(tmp), "") as (p, s, _):
        p.dev.act, p.dev.audio = 3, 0
        s.bt_resume()
        assert (p.dev.act, p.dev.audio) == (1, 1)


def test_capture_problems() -> None:
    good = analysis.WavAnalysis(44100, 2, 5.0, [1000.2, 1499.0], [(1.0, 4.0)], [])
    assert rt.capture_problems(good) == []
    mono = analysis.WavAnalysis(44100, 2, 2.5, [1000.0, None], [(1.0, 12.0)], [])
    assert rt.capture_problems(mono) == [
        "channel 1: tone None Hz, want 1500", "only 2.5 s recorded",
        "1 dropouts (s, ms): [(1.0, 12)]"]


def test_hid_keys() -> None:
    assert set(rt.HID_KEYS) <= set(keys_for("keyboard"))
    assert set(rt.HID_KEYS + rt.HID_DS4_KEYS) <= set(keys_for("ds4"))
    assert "a" not in rt.HID_KEYS + rt.HID_DS4_KEYS


def test_bt_headset() -> None:
    """bt-headset: the adapter lent (both keys gone), the cycles judged from
    cycles.txt, the adapter back with BlueZ and the player paired again"""
    if importlib.util.find_spec("bumble") is None:
        raise Skip("needs Bumble (uv sync --extra bt)")
    from auto_rockbox.btpeer import pcheadset  # noqa: PLC0415 (Bumble)

    def cycles(opts: rt.HeadsetOptions, *, limit: float, echo: bool) -> None:
        assert opts.adapter == "usb:10d7:b012" and opts.player == PLAYER and not echo
        assert not p.dev.bt_paired and not pc.knows and p.dev.bt_addr is None
        assert limit == opts.cycles * rt.HEADSET_CYCLE_S + rt.HEADSET_SPARE_S
        opts.out.mkdir()
        lines = [f"2026-11-05 12:00:0{n} cycle {n}: ok; page:0.5 media:2.1"
                 for n in range(1, opts.cycles)]
        lines.append(f"2026-11-05 12:00:09 cycle {opts.cycles}: stall at media; page:0.5; "
                     "vanished")
        (opts.out / "cycles.txt").write_text("\n".join(lines) + "\n")
        p.dev.mirrored += ["bt: connected, handle 11", "bt: disconnected: 08"]
        p.dev.stalls += 1                   # playback, until the vanished link's timeout
        while p.dev.mirrored:               # the mirror reads them meanwhile
            threading.Event().wait(0.01)

    with (tempfile.TemporaryDirectory() as tmp,
          rockbox_run(Path(tmp), "usb:10d7:b012") as (p, s, link),
          mock.patch.object(pcheadset, "main", cycles)):
        assert link is not None
        pc = link
        problems = step(s, "bt-headset")       # the vanished cycle's stall is no problem
        assert len(problems) == 1 and problems[0].endswith(
            " ok, 1 lost: cycle 7: stall at media; page:0.5; vanished"), problems
        # reclaimed by the run's first bt step and after the peer
        assert pc.reclaimed == 2 and pc.agents == 1 and p.dev.bt_paired and p.dev.bt_addr == PC
        # the player rescans before it pages this PC again
        last = max(i for i, x in enumerate(p.dev.sent) if x == f"bt stack connect {PC}")
        assert "bt stack scan" in p.dev.sent[:last]
        assert "repeat 1" in p.dev.sent and "repeat 0" in p.dev.sent
        assert [x.split(" | ", 1)[1] for x in s.transcript if " | " in x] == [
            "bt: connected, handle 11", "bt: disconnected: 08"]


def test_bt_headset_adapter_lost() -> None:
    """bt-headset when this PC's adapter stops mid-cycle (Bumble lost its USB
    transport): the cycles end there, the step passes and says so, and the
    adapter gets a USB reset before BlueZ takes it back"""
    if importlib.util.find_spec("bumble") is None:
        raise Skip("needs Bumble (uv sync --extra bt)")
    from auto_rockbox.btpeer import pcheadset  # noqa: PLC0415 (Bumble)

    def cycles(opts: rt.HeadsetOptions, *, limit: float, echo: bool) -> None:
        assert opts.cycles > 3
        opts.out.mkdir()
        (opts.out / "cycles.txt").write_text(
            "2026-12-11 00:32:09 cycle 1: ok; connected:3.1 media:7.3\n"
            "2026-12-11 00:33:00 cycle 2: ok; paged by the player:0.0 media:0.4 vanished:5.4\n"
            f"2026-12-11 00:33:56 cycle 3: {pcheadset.ADAPTER_LOST}; "
            "paged by the player:0.0 started:0.2; disconnected 0x00\n")

    with (tempfile.TemporaryDirectory() as tmp,
          rockbox_run(Path(tmp), "usb:10d7:b012") as (p, s, link),
          mock.patch.object(pcheadset, "main", cycles)):
        assert link is not None
        out = step_outcome(s, "bt-headset", seed=3)
        assert out.problems == []
        assert out.note.endswith(f" ok, 1 lost; cycle 3: {pcheadset.ADAPTER_LOST}, "
                                 "the cycles end there"), out.note
        assert re.search(r": 2 of \d ok", out.note), out.note
        assert link.usb_resets == 1 and p.dev.bt_paired


def use_lock_free(exclusive: bool) -> bool:
    """Whether another process could take the adapter's use lock now"""
    probe = SharedLock(RADIO_USE)
    try:
        return probe.take(exclusive)
    finally:
        probe.release()


def test_adapter_lease() -> None:
    """One run per PC may lend its adapter to Bumble: the one that gets the
    lease keeps bt-headset and bt-hid and names its player until it ends;
    one made meanwhile leaves them out, keeps the other bt-* scenarios and
    says whose the adapter is. A run that can draw neither takes no lease."""
    def suite(root: Path, player: str, names: set[str] | None = None) -> FakeTorture:
        conf = {"targets": {"rbfake": {"bt_address": PLAYER, "player": player}},
                "bluetooth": {"adapter": "usb:10d7:b012"}}
        t = FakeTorture(FakePlayer(Workspace(root, conf)), Path("x.elf"))
        t.plan(set(engine.scenarios_for(t)) if names is None else names)
        return t

    with (tempfile.TemporaryDirectory() as tmp, lock_dir(Path(tmp)),
          mock.patch.object(rt, "have_bumble", return_value=True),
          mock.patch.object(FakeTorture, "features", frozenset({rt.BT_HID})),
          mock.patch.object(rt.PcLink, "power"), mock.patch.object(rt.PcLink, "stop_routing")):
        idle = suite(Path(tmp), "yp4", {"bt-rate", "usb"})    # --only/weights: no Bumble
        assert idle.radio is None and leased_to(RADIO) is None and not idle.radio_to
        first = suite(Path(tmp), "yp3-s")
        assert {"bt-headset", "bt-hid"} <= set(engine.scenarios_for(first))
        assert leased_to(RADIO) == "yp3-s"
        assert not any("Bumble" in x for x in first.report_lines())
        second = suite(Path(tmp), "yp3-a")
        table = engine.scenarios_for(second)
        assert not {"bt-headset", "bt-hid"} & set(table) and set(BT_WEIGHTS) <= set(table)
        assert rt.BT_BUMBLE not in second.features and second.radio is None
        assert ("Bumble steps left out: this PC's adapter is leased to yp3-s"
                in second.report_lines())
        first.release()                 # the run's end
        assert leased_to(RADIO) is None
        # a lease that names no player
        with lease(RADIO):
            third = suite(Path(tmp), "yp3-a")
        assert ("Bumble steps left out: this PC's adapter is leased to another run"
                in third.report_lines())


def test_bt_lend_spares_other_runs() -> None:
    """Every run with bt-* scenarios holds the adapter's use lock shared; a
    Bumble step takes it exclusive, without waiting: while another run's
    links use the adapter the step skips (no failure, the player's link to
    this PC untouched); with none it lends, and holds it shared again once
    BlueZ has the adapter back"""
    if importlib.util.find_spec("bumble") is None:
        raise Skip("needs Bumble (uv sync --extra bt)")
    from auto_rockbox.btpeer import pcheadset  # noqa: PLC0415 (Bumble)
    lent: list[bool] = []

    def cycles(opts: rt.HeadsetOptions, *, limit: float, echo: bool) -> None:
        lent.append(not use_lock_free(exclusive=False))     # exclusive meanwhile
        opts.out.mkdir()
        (opts.out / "cycles.txt").write_text("".join(
            f"2026-12-11 00:3{i}:00 cycle {i}: ok; connected:3.1 media:7.3\n"
            for i in range(1, opts.cycles + 1)))

    with (tempfile.TemporaryDirectory() as tmp,
          rockbox_run(Path(tmp), "usb:10d7:b012") as (p, s, link),
          mock.patch.object(pcheadset, "main", cycles)):
        assert link is not None
        assert use_lock_free(exclusive=False) and not use_lock_free(exclusive=True)
        other = SharedLock(RADIO_USE)
        assert other.take(exclusive=False)          # another run's links
        out = step_outcome(s, "bt-headset")
        assert out.skipped and out.problems == [] and not lent, out
        assert out.note == "skipped: another run's links use this PC's adapter (BlueZ)"
        assert p.dev.bt_addr == PC and link.knows   # the link left alone
        other.release()
        assert not use_lock_free(exclusive=True)    # the failed conversion's hold, again
        out = step_outcome(s, "bt-headset")
        assert lent == [True] and out.problems == [] and not out.skipped, out
        assert use_lock_free(exclusive=False) and not use_lock_free(exclusive=True)
        assert p.dev.bt_addr == PC and p.dev.bt_paired


def test_bt_waits_out_another_runs_lend() -> None:
    """A run whose start finds the adapter lent by another run waits for it;
    still lent BT_USE_WAIT_S later, its bt-* steps skip for the run"""
    with tempfile.TemporaryDirectory() as tmp:
        with lock_dir(Path(tmp)):
            lender = SharedLock(RADIO_USE)
            assert lender.take(exclusive=True)
        try:
            with rockbox_run(Path(tmp), "") as (_, s, _):
                reason = "this PC's adapter is lent to a Bumble peer of another run"
                assert s.bt_off == reason
                out = step_outcome(s, "bt-onoff")
                assert out.skipped and out.note == f"skipped: {reason}" and out.problems == []
        finally:
            lender.release()


def test_linein_waits_out_the_auto_connect() -> None:
    """Bluetooth on with no link yet (a boot just before): the auto-connect's
    link comes up before the tone, which then plays to the built-in output"""
    with tempfile.TemporaryDirectory() as tmp, rockbox_run(Path(tmp), "") as (p, s, pc):
        assert pc is not None
        capture = Path(tmp) / "linein"
        capture.mkdir()
        (capture / "latest.json").write_text("{}")
        p.dev.drop()
        polls, bt = 0, p.dev.bt

        def auto_connect(line: str) -> list[str]:
            nonlocal polls
            if line == "status" and p.dev.bt_addr is None:
                polls += 1
                if polls == 3:
                    p.dev.bt_addr, p.dev.sink = PC, 1
            return bt(line)
        sent = len(p.dev.sent)
        with (mock.patch.object(p.dev, "bt", auto_connect),
              mock.patch.object(rt.linein, "directory", return_value=capture),
              mock.patch.object(rt.linein, "tone_check",
                                return_value=rt.linein.ToneCheck(heard=[], need=0))):
            assert step(s, "linein") == []
        cmds = p.dev.sent[sent:]
        play = next(i for i, x in enumerate(cmds) if x.startswith("play"))
        assert "bt stack sink builtin" in cmds[:play] and "bt stack sink bt" in cmds[play:]


def test_amp() -> None:
    """The speaker's amplifier, with the setting on and the volume at its
    floor: on while playing and just after the stop, off 5.5 s later passes;
    off at once, or on while idle, fails. The setting (saved at once) and
    the volume are put back either way."""
    said = "amplifier: playing True, just stopped {}, 5.5 s later {}"
    for reads, problems in (([True, True, False], []),
                            ([True, False, False], [said.format(False, False)]),
                            ([True, True, True], [said.format(True, True)])):
        with tempfile.TemporaryDirectory() as tmp, rockbox_run(Path(tmp)) as (p, s, _):
            assert "amp" not in engine.scenarios_for(s)         # only with AMP
            s.features |= {rt.AMP}
            sent = len(p.dev.sent)
            with mock.patch.object(FakeTorture, "amp_on", side_effect=reads, autospec=True):
                assert step(s, "amp") == problems
            cmds = p.dev.sent[sent:]
            on, play = cmds.index(f"cfg {s.card_path('t_spkon.cfg')}"), cmds.index(f"play {s.tone}")
            assert cmds.index(f"vol {rt.VOLUME_FLOOR_DB}") < on < play
            assert cmds.index(f"cfg {s.card_path('t_spkauto.cfg')}") > play
            assert cmds.index("set speaker mode: auto") > play
            assert cmds.index(f"vol {rt.VOLUME_DB}", play) > play


def test_volume_setting() -> None:
    """[targets.NAME] volume_db replaces VOLUME_DB, the default"""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        s = FakeTorture(FakePlayer(Workspace(root)), root / "rockbox.elf")
        assert s.volume_db == rt.VOLUME_DB
        ws = Workspace(root, {"targets": {"rbfake": {"volume_db": -8}}})
        assert FakeTorture(FakePlayer(ws), root / "rockbox.elf").volume_db == -8


def test_fm_hour() -> None:
    """fm-hour: the radio screen on a station for an hour of windows; the
    capture counting on passes (its dry spells noted), overruns or a stopped
    capture fail; Home leaves the screen and the volume goes back either way"""
    windows = rt.HOUR_S // rt.HOUR_WINDOW_S
    for fault, problem, dry in (("", "", 0), ("dry", "", windows),
                                ("over", "window 1: capture overruns +3", 0),
                                ("frozen", "window 1: the capture not running", 0)):
        with tempfile.TemporaryDirectory() as tmp, rockbox_run(Path(tmp)) as (p, s, _):
            assert "fm-hour" not in engine.scenarios_for(s)     # only with FM_MONITOR
            s.features |= {rt.FM_MONITOR}
            p.dev.fm_fault = fault
            sent = len(p.dev.sent)
            out = step_outcome(s, "fm-hour")
            cmds = p.dev.sent[sent:]
            radio = next(i for i, c in enumerate(cmds) if c.startswith("radio "))
            assert int(cmds[radio].split()[1]) in rt.FM_KHZ
            assert cmds.index("vol 0") < radio < cmds.index(f"vol {rt.VOLUME_DB}", radio)
            assert p.dev.act == 1                               # Home left the screen
            if problem:
                assert len(out.problems) == 1 and problem in out.problems[0], out.problems
            else:
                assert out.problems == []
                assert out.note.endswith(f"{windows} windows of {rt.HOUR_WINDOW_S} s, "
                                         f"ran dry {dry} times")


def test_wake() -> None:
    """wake: skipped for an image that stays on after a cold boot; else a
    real power-off with the alarm set, the return expected when the log
    names the alarm's wake, the player booted again, the clock read just
    before; one that stays on fails"""
    with tempfile.TemporaryDirectory() as tmp, rockbox_run(Path(tmp)) as (p, s, _):
        assert "wake" not in engine.scenarios_for(s)        # only with ALARM_WAKE
        s.features |= {rt.ALARM_WAKE}
        out = step_outcome(s, "wake")
        assert out.problems == [] and out.note.startswith("skipped: the image stays on")
        assert "poweroff" not in p.dev.sent
        with mock.patch.object(FakeTorture, "cold_return_s", return_value=90):
            boots, sent = len(p.requests), len(p.dev.sent)
            out = step_outcome(s, "wake")
            assert out.problems == [] and "woken by the alarm (expected)" in out.note
            assert len(p.requests) == boots + 1
            cmds = p.dev.sent[sent:]
            off = cmds.index("poweroff")
            assert cmds[off - 2:off] == ["dryoff 0", f"alarm {rt.WAKE_ALARM_MIN}"]
            assert "date" in cmds[:off - 2]       # the clock read just before
            p.dev.stays_on = True
            assert step(s, "wake") == [f"still on {rt.WAKE_OFF_S} s after `poweroff`"]


def test_links_dropped_before_returns() -> None:
    """A player linked to this PC is disconnected from it before a step
    sends it back to the host (wake's power-off), before `!rom`, and after
    a lost reply: a link left to die blocked a shared adapter ~18 min"""
    with tempfile.TemporaryDirectory() as tmp, rockbox_run(Path(tmp), "") as (p, s, _):
        s.features |= {rt.ALARM_WAKE}

        def disconnect(_self: object) -> None:
            p.dev.sent.append("<bluetoothctl disconnect>")
        with mock.patch.object(FakeTorture, "cold_return_s", return_value=90), \
                mock.patch.object(FakePcLink, "connected", return_value=True), \
                mock.patch.object(FakePcLink, "disconnect", disconnect):
            sent = len(p.dev.sent)
            out = step_outcome(s, "wake")
            assert "woken by the alarm (expected)" in out.note, out
            cmds = p.dev.sent[sent:]
            off = cmds.index("poweroff")
            assert "<bluetoothctl disconnect>" in cmds[:off], cmds
            assert "<bluetoothctl disconnect>" in cmds[off:], cmds    # the lost reply's
            sent = len(p.dev.sent)
            s.back_to_host(10)
            cmds = p.dev.sent[sent:]
            assert cmds.index("<bluetoothctl disconnect>") < cmds.index("!rom"), cmds
        with mock.patch.object(FakePcLink, "connected", return_value=False), \
                mock.patch.object(FakePcLink, "disconnect", disconnect):
            sent = len(p.dev.sent)
            s.drop_links()
            assert "<bluetoothctl disconnect>" not in p.dev.sent[sent:]     # none to drop


def test_rgb565() -> None:
    assert rt.rgb565(255, 255, 255) == (255, 255, 255)
    assert rt.rgb565(0, 0, 0) == (0, 0, 0)
    assert rt.rgb565(128, 64, 192) == (131, 64, 197)     # 5/6/5 bits, scaled back up


def test_dac_problems() -> None:
    """A saved analysis against itself passes; a gain, response, distortion
    or polarity change beyond its margin fails"""
    path = PORT / "build/audio_tune/ours_c0_usbnochg/result.json"
    if not path.exists():
        raise Skip(f"no {path}")
    base = json.loads(path.read_text())
    assert rt.dac_problems(base, base) == []
    r = json.loads(path.read_text())
    r["gain_1k"][0] -= 1.5
    r["polarity"] = [1, 1]
    r["steps"][2]["ch"][1]["thdn"] += 4
    fr = r["sweeps"]["12"]["L"]["L"]["fr"]
    i = min(range(len(r["grid"])), key=lambda k: abs(r["grid"][k] - 8000))
    fr[i] = fr[i] - 0.8
    got = rt.dac_problems(base, r)
    assert [p.split(" ")[0] for p in got] == ["polarity", "L", "L", "R"], got
    assert "response" in got[2] and "THD+N" in got[3]


def test_dac_crosstalk_floor() -> None:
    """Crosstalk at the bench's noise varies by a few dB: a change below
    DAC_XT_FLOOR_DB passes, one above it fails"""
    path = PORT / "docs/audio/ts17-usb-vol-8.json"
    if not path.exists():
        raise Skip(f"no {path}")
    base = json.loads(path.read_text())
    i = min(range(len(base["grid"])), key=lambda k: abs(base["grid"][k] - 1000))
    for worse, fails in ((4.0, False), (25.0, True)):
        r = json.loads(path.read_text())
        fr = r["sweeps"]["12"]["R"]["L"]["fr"]
        for k in range(i - 2, i + 3):
            fr[k] += worse
        got = rt.dac_problems(base, r)
        assert any(p.startswith("crosstalk R->L") for p in got) == fails, (worse, got)


def test_stack_peaks_keep_the_runs_highest() -> None:
    """`mem` after each step: each thread's highest mark over the run (a
    boot starts them again), names with spaces, and one problem per thread
    once it nears full"""
    s = rt.StackPeaks()
    mem = ["core_alloc: available 1000, largest allocatable 900",
           "  thread 0 main           prio 4/4 stack peak 41%",
           "  thread 3 dev shell      prio 10/10 stack peak 60%"]
    assert s.add(mem) == []
    assert s.add(["  thread 0 main           prio 4/4 stack peak 12%",     # after a boot
                  "  thread 3 dev shell      prio 10/10 stack peak 91%"]) == [
        "thread dev shell's stack 91% used"]
    assert s.add(["  thread 3 dev shell      prio 10/10 stack peak 95%"]) == []
    assert s.line() == "Stack peaks (% used, the run's highest): dev shell 95, main 41"
    assert rt.StackPeaks().line() is None


# ---------------------------------------------------------------- usbconfig

USB_CONFIG = {"scrollbar": ("off", "left", "right")}
USB_CONFIG_NOTE = re.compile(r"scrollbar: (\w+) -> (\w+) in config\.cfg\.new over USB: \2 after "
                             r"the session")


def usbconfig_step(s: rt.RockboxTorture, reloads: bool = True) -> engine.Outcome:
    """usbconfig on the fake card, the build's symbol taken as there
    (RELOADS), only the scrollbar to change"""
    with (mock.patch.object(rt.card, "find", return_value=None),
          mock.patch.object(rt.card, "wait", return_value=Path("/dev/sdz1")),
          mock.patch.object(rt, "reloads_config", return_value=reloads),
          mock.patch.dict(rt.USB_CONFIG_SETTINGS, USB_CONFIG, clear=True)):
        return step_outcome(s, "usbconfig")


def test_usbconfig() -> None:
    """The setting set first (the player's save, config.cfg.new), its line
    changed there over the live USB session, which the shell beside the
    disk ends: read back changed after it, and put back as it was"""
    with tempfile.TemporaryDirectory() as tmp, rockbox_run(Path(tmp)) as (p, s, _):
        out = usbconfig_step(s)
        assert out.problems == [] and not out.skipped, out
        m = USB_CONFIG_NOTE.fullmatch(out.note)
        assert m and m[1] != "right" and m[2] != m[1], out.note
        cmds = p.dev.sent
        assert cmds.index(f"set scrollbar: {m[1]}") < cmds.index(f"usbstorage {rt.USBSTORAGE_S}") \
            < cmds.index("usbstorage end") < len(cmds) - cmds[::-1].index("set scrollbar")
        # the edit, renamed in by the reload; the setting as the step found it
        assert f"scrollbar: {m[2]}\r\n".encode() in (p.card / ".rockbox/config.cfg").read_bytes()
        assert p.dev.settings["scrollbar"] == "right"
        assert (m[2] == "right") == ("set scrollbar: right" not in cmds)


def test_usbconfig_lost_edit() -> None:
    """A build that keeps the settings it has over the edit fails the step,
    the setting named with what it read; one whose session never reached
    the USB screen (the connect's SYS_USB_CONNECTED) says so too"""
    with tempfile.TemporaryDirectory() as tmp, rockbox_run(Path(tmp)) as (p, s, _):
        p.dev.reloads = False
        out = usbconfig_step(s)
        m = re.fullmatch(r"scrollbar: (\w+) -> (\w+) in config\.cfg\.new over USB, but \1 after "
                         r"the session", out.problems[0])
        assert m and len(out.problems) == 1, out.problems
        p.dev.usb_screen = False
        out = usbconfig_step(s)
        assert out.problems[0].endswith("after the session (the session never reached the "
                                        "USB screen)"), out.problems


def test_usbconfig_by_its_time() -> None:
    """No shell beside the disk: the session ends at the player's own time
    and the step waits for the shell to come back"""
    with tempfile.TemporaryDirectory() as tmp, rockbox_run(Path(tmp)) as (p, s, _):
        p.dev.serial_beside_disk = False
        t0 = p.dev.clock.now
        out = usbconfig_step(s)
        assert out.problems == [] and USB_CONFIG_NOTE.fullmatch(out.note), out
        assert "usbstorage end" not in p.dev.sent
        assert p.dev.clock.now - t0 >= rt.USBSTORAGE_S


def test_usbconfig_skips() -> None:
    """Skipped, nothing changed, on a build that does not reload (no ELF
    symbol) and on one whose shell has no usbstorage"""
    with tempfile.TemporaryDirectory() as tmp, rockbox_run(Path(tmp)) as (p, s, _):
        sent = len(p.dev.sent)
        out = usbconfig_step(s, reloads=False)
        assert (out.skipped, out.note) == (
            True, "skipped: the build does not load a config.cfg changed over USB")
        p.dev.missing.add("usbstorage")
        out = usbconfig_step(s)
        assert (out.skipped, out.note) == (True, "skipped: the shell has no usbstorage")
        assert not any(c.startswith("set ") for c in p.dev.sent[sent:])
    assert not rt.reloads_config(Path("rockbox.bin"))
    assert not rt.reloads_config(Path("/nonexistent/rockbox.elf"))


def test_set_cfg_line() -> None:
    """A .cfg's lines of that name set (any case, its line ends kept), other
    lines and comments as they were; appended, in the file's line ends,
    when it has none"""
    cfg = ("# .cfg file created by rockbox - http://www.rockbox.org\r\n\r\n"
           "# scrollbar: left\r\nScrollbar : left\r\nshow icons: off\r\n")
    assert rt.set_cfg_line(cfg, "scrollbar", "right") == (
        "# .cfg file created by rockbox - http://www.rockbox.org\r\n\r\n"
        "# scrollbar: left\r\nscrollbar: right\r\nshow icons: off\r\n")
    assert rt.set_cfg_line("show icons: off\r\n", "scrollbar", "off") == \
        "show icons: off\r\nscrollbar: off\r\n"
    assert rt.set_cfg_line("show icons: off\n", "scrollbar", "off") == \
        "show icons: off\nscrollbar: off\n"
    assert rt.set_cfg_line("show icons: off", "scrollbar", "off") == \
        "show icons: off\r\nscrollbar: off\r\n"
    assert rt.set_cfg_line("scrollbar: left", "scrollbar", "off") == "scrollbar: off"
    assert rt.set_cfg_line("", "scrollbar", "off") == "scrollbar: off\r\n"


def test_edit_config() -> None:
    """Both of config.cfg and its .new that are there, nothing else; bytes
    that are not UTF-8 kept"""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        rb = root / ".rockbox"
        assert rt.edit_config(root, "scrollbar", "off") == []
        rb.mkdir()
        latin1 = b"start directory: /M\xfcsic\r\n"
        (rb / "config.cfg").write_bytes(latin1 + b"scrollbar: left\r\n")
        (rb / "config.cfg.old").write_bytes(b"scrollbar: left\r\n")
        assert rt.edit_config(root, "scrollbar", "off") == ["config.cfg"]
        assert (rb / "config.cfg").read_bytes() == latin1 + b"scrollbar: off\r\n"
        (rb / "config.cfg.new").write_bytes(b"show icons: off\r\n")
        assert rt.edit_config(root, "scrollbar", "right") == ["config.cfg", "config.cfg.new"]
        assert (rb / "config.cfg.new").read_bytes() == b"show icons: off\r\nscrollbar: right\r\n"
        assert (rb / "config.cfg.old").read_bytes() == b"scrollbar: left\r\n"


def test_usb_screen_seen() -> None:
    """The last session's lines decide"""
    first = ["usbstorage: the card on USB for at most 120 s", "usbstorage: USB screen",
             "usbstorage: unplugged"]
    second = ["usbstorage: the card on USB for at most 120 s",
              "usbstorage: unplugged; the USB screen never came"]
    assert rt.usb_screen_seen(first)
    assert not rt.usb_screen_seen(first + second)
    assert not rt.usb_screen_seen(["sh: log"])


def test_opened_nothing_renamed_in_place() -> None:
    """An action that renames its item in the same list ("Start Sleep
    Timer" to "Cancel Sleep Timer") opened nothing; a submenu did"""
    parent = rt.Sel(3, 7, 839, "Start Sleep Timer (0:30)", "Startup/Shutdown")
    renamed = rt.Sel(3, 7, 840, "Cancel Sleep Timer (0:30)", "Startup/Shutdown")
    submenu = rt.Sel(0, 4, 840, "Off", "Start Sleep Timer (0:30)")
    assert rt.Opened(6, parent, renamed).nothing
    assert not rt.Opened(6, parent, submenu).nothing


def test_music_near_its_end() -> None:
    """music() leaves a track playing with time left, and starts one over
    that would end under the step (TS28 long1212 homedeep 405); a track
    shorter than the time a step needs gives way to another (next10
    pullswipe 72), in MUSIC_TRIES at most"""
    with tempfile.TemporaryDirectory() as tmp, rockbox_run(Path(tmp)) as (p, s, _):
        for ago, played in ((10, False), (200, True)):
            p.dev.audio, p.dev.path, p.dev.started = 1, "/a.mp3", p.dev.clock.now - ago
            sent = len(p.dev.sent)
            s.music()
            assert any(c.startswith("play ") for c in p.dev.sent[sent:]) == played, \
                (ago, p.dev.sent[sent:])
        answer = p.dev.answer

        def short(line: str) -> list[str]:     # /short*.mp3 last 30 s
            out = answer(line)
            if line == "health" and p.dev.path.startswith("/short"):
                out = [out[0].replace("/233046 ", "/30000 ")]
            return out
        for tracks, plays in ((["/short.mp3", "/long.mp3"], ["/short.mp3", "/long.mp3"]),
                              (["/short.mp3"] * 9, ["/short.mp3"] * rt.MUSIC_TRIES)):
            p.dev.audio, p.dev.path = 0, "-"
            sent = len(p.dev.sent)
            with mock.patch.object(p.dev, "answer", short), \
                    mock.patch.object(s, "library_track", side_effect=tracks):
                s.music()
            assert [c[5:] for c in p.dev.sent[sent:] if c.startswith("play ")] == plays, \
                p.dev.sent[sent:]


def test_opened_nothing_by_list() -> None:
    """With the lists' addresses: a setting's choices titled as their menu,
    the same size, opened a list of their own (TS28 long1212 backdeep 80);
    an item that hid itself, the selection moved, opened nothing (backonce
    3365); without them, the first reads as nothing and the second as opened"""
    menu = rt.Sel(0, 2, 1150, "Car Adapter Mode", "Car Adapter Mode", 0x2001f100)
    choices = rt.Sel(0, 2, 1151, "No", "Car Adapter Mode", 0x2001ef00)
    assert not rt.Opened(12, menu, choices).nothing
    assert rt.Opened(12, replace(menu, list=None), replace(choices, list=None)).nothing
    bt = rt.Sel(5, 7, 590, "Disconnect", "Bluetooth", 0x2001f100)
    hid = rt.Sel(4, 5, 593, "Auto-connect: On", "Bluetooth", 0x2001f100)
    assert rt.Opened(6, bt, hid).nothing
    assert not rt.Opened(6, replace(bt, list=None), replace(hid, list=None)).nothing
    assert not rt.Opened(6, bt, replace(hid, title="Paired Devices")).nothing


def test_heap_refused_again_without_a_splash() -> None:
    """A refusal that repeats the last message shows no splash (the
    firmware drops the repeat): with no message this step, the last one
    read decides"""
    refusal = "Not enough memory to record. Try a lighter theme."
    with tempfile.TemporaryDirectory() as tmp, rockbox_run(Path(tmp)) as (_, s, _):
        with mock.patch.object(s, "msgs", return_value=[("splash", refusal)]):
            assert s.heap_refused()
        s.last_msg = refusal
        with mock.patch.object(s, "msgs", return_value=[]):
            assert s.heap_refused()
        s.last_msg = "decode ea613a3d 161280 /codectest/mp3_320.mp3"
        with mock.patch.object(s, "msgs", return_value=[]):
            assert not s.heap_refused()


def test_power_lock_keys_are_the_players() -> None:
    """Every player whose torture has POWER_LOCK names its Power key and the
    key pressed while locked among its own key letters: a letter it lacks
    presses nothing, and powerlock passes without testing anything (T28M
    12/17: a default D, and the T28M has no Down)"""
    import auto_rockbox.targets  # noqa: F401, PLC0415  (registers every player)
    from auto_rockbox import registry  # noqa: PLC0415
    checked = []
    for name, target in registry.targets().items():
        suite = gen.suite_class(name)
        if not issubclass(suite, rt.RockboxTorture) or rt.POWER_LOCK not in suite.features:
            continue
        for key in (suite.power_key, suite.locked_key):
            assert len(key) == 1 and key in target.key_letters, (name, key, target.key_letters)
        assert suite.power_key != suite.locked_key, name
        checked.append(name)
    assert {"ts28", "yp3t28m"} <= set(checked), checked
