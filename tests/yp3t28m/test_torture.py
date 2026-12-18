"""The YP3-T28M's torture suite offline: the YP3's scenarios with the T28M's
keys and touch gestures (the gestures only for an enhanced ELF), in the YP3's
dev folder. No device is touched."""

from __future__ import annotations

import re
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest import mock

from auto_rockbox import engine, keys, media
from auto_rockbox.suites import rockbox_torture as rt
from auto_rockbox.suites import torture as gen
from auto_rockbox.targets.yp3 import Yp3Run
from auto_rockbox.targets.yp3.torture import Yp3Torture
from auto_rockbox.targets.yp3t28m import Yp3T28m
from auto_rockbox.targets.yp3t28m import torture as tt
from auto_rockbox.targets.yp3t28m.torture import Yp3T28mTorture
from auto_rockbox.workspace import Workspace
from tests.yp3.test_torture import YP3_WEIGHTS

GESTURE_WEIGHTS = {"homeonce": 6, "homedeep": 4, "homeswipe": 4, "backswipe": 4,
                   "pullswipe": 4, "pullreturn": 4, "pullclutch": 3, "flick": 3,
                   "mpegstroke": 0, "powerlock": 2, "videohold": 1,
                   "videostroke": 0}
THRESHOLD = 14                  # touchscreen_get_scroll_threshold() at LCD_DPI 143
EDGE_ZONE, BACK_ZONE = 2 * THRESHOLD, 5 * THRESHOLD // 2


def _suite(image: str = "x.elf", conf: dict | None = None) -> Yp3T28mTorture:
    return Yp3T28mTorture(Yp3T28m(Workspace(Path("/nonexistent"), conf or {})), Path(image))


def test_registered_from_the_package() -> None:
    # a fresh interpreter, loading the targets as the command line does
    code = ("import auto_rockbox.targets\n"
            "from auto_rockbox.suites import torture\n"
            "print(torture.suite_class('yp3t28m').__name__)")
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                         check=True).stdout
    assert out.strip() == "Yp3T28mTorture", out


def test_weights() -> None:
    """The YP3's table (with the fm scenario: the T28M has its tuner) and the
    gesture scenarios, heapfloor included; no controller, no amp"""
    s = _suite()
    assert gen.suite_class("yp3t28m") is Yp3T28mTorture
    table = engine.scenarios_for(s)
    assert {n: x.weight for n, x in table.items()} == YP3_WEIGHTS | GESTURE_WEIGHTS
    assert table["heapfloor"].weight == 2
    assert table["fm"].targets and "yp3t28m" in table["fm"].targets
    assert {"amp", "wake"}.isdisjoint(table)
    with tempfile.TemporaryDirectory() as tmp:
        s.out = Path(tmp)               # boot_request writes the settings files there
        assert s.boot_request().settings == {"speaker": "0"}


def test_dev_folder_and_configs() -> None:
    s = _suite()
    assert s.card_path("t_sleep.cfg") == "/yp3dev/t_sleep.cfg"
    assert s.tone == "/yp3dev/tone.mp3"
    assert set(s.cfgs()) == set(rt.CFGS) | set(rt.GESTURE_CFGS)
    assert rt.BT_HID not in s.features


def test_known_limits() -> None:
    """The lent-memory codecs (Opus, Vorbis, WMA, Speex) and AAC are past
    the T28M's heap or not built for it: the random steps leave their
    files out; the rest of the codec set plays"""
    s = _suite()
    assert {n for n, _ in media.CODECTEST if s.known_limit(n)} == {
        "aac_320.m4a", "opus_128.opus", "opus_510.opus", "opus_510_1s.opus",
        "speex_q10.spx", "vorbis_q10.ogg", "vorbis_q10_1s.ogg", "vorbis_q5.ogg",
        "vorbis_q5_1s.ogg", "wma_320.wma", "wv_24_96.wv"}


def test_stress_limits() -> None:
    """The same formats in the stress set: shuffle and endseek play a copy
    of its playlist in the dev folder without them, put there at each boot
    with the settings files; the YP3 plays the whole set"""
    s = _suite()
    assert s.stress_playlist == "/yp3dev/stress.m3u8"
    playlist = s.card_files()[s.stress_playlist]
    assert isinstance(playlist, str)
    tracks = playlist.splitlines()
    left_out = {n for n, _, _ in media.STRESS} - {t.removeprefix("/stress/") for t in tracks}
    assert {re.sub(r"_.*", "", n) for n in left_out} == {"aac", "opus", "vorbis", "speex"}
    assert len(tracks) == len(media.STRESS) - len(left_out) and all(
        t.startswith("/stress/") for t in tracks)
    with tempfile.TemporaryDirectory() as tmp:
        s.out = Path(tmp)
        req = s.boot_request()
        assert isinstance(req, Yp3Run)
        assert s.stress_playlist in {path for _, path in req.pushes}
    assert Yp3Torture.stress_limits == ()       # the YP3: STRESS_PLAYLIST itself


def test_keys() -> None:
    """The scenarios' pad keys as the T28M's three keys and the dev shell's
    letters; waits and touches as they are"""
    s = _suite()
    assert s.player_keys("UL 500 U S+ D++ SU* @1:2>3:4+ 300 L R+ S") == \
        "B+ 500 V M v++ SV* @1:2>3:4+ 300 B S S"
    assert set(s.player_keys(" ".join(rt.MONKEY_KEYS + rt.CRAWL_KEYS)).replace(" ", "")) \
        <= set(Yp3T28m.key_letters + "0123456789+*~")
    assert s.player_keys("R L R+ U S UL 300", playing=True) == "V v V V+ S B+ 300"
    # Back (the Power key) held 30 repeats powers off: the monkey's and the
    # crawl's held Left are taps, only UL holds it (1 s: Home at the first repeat)
    held = [t for t in s.player_keys(" ".join(rt.MONKEY_KEYS + rt.CRAWL_KEYS)).split()
            if t.startswith("B") and t != "B"]
    assert set(held) == {"B+"}


def test_gestures_need_the_enhanced_elf() -> None:
    """A vanilla ELF (no transition_edge_swipe) skips the swipes and Home from
    any screen, and its card has no gesture settings files; an enhanced one,
    or an image that is not a file to look in, keeps them"""
    with tempfile.TemporaryDirectory() as tmp:
        elf = Path(tmp) / "rockbox.elf"
        elf.write_bytes(b"")
        for has in (False, True):
            with mock.patch.object(tt, "image_has", return_value=has) as seen:
                s = _suite(str(elf))
            assert seen.call_args.args == (elf, tt.GESTURE_SYMBOL)
            names = set(engine.scenarios_for(s))
            assert (set(GESTURE_WEIGHTS) <= names) is has
            # cfgs() reads the image for the backdrop yield too: this one is
            # empty, not an ELF
            with mock.patch.object(rt, "image_has", return_value=False):
                assert (set(rt.GESTURE_CFGS) <= set(s.cfgs())) is has
            assert {"codecs", "backonce", "heapfloor"} <= names
    assert tt.GESTURE_SYMBOL == "transition_edge_swipe"
    assert rt.TOUCH_GESTURES in _suite("x.bin").features
    assert rt.TOUCH_GESTURES in _suite("missing.elf").features


def test_swipes() -> None:
    """The swipes are key-script drags the T28M takes on its panel, each
    starting in its edge's zone (apps/gui/transition.c with LCD_DPI 143: the
    edges' 28 px, the back zone's 35) and going its way, far enough"""
    s = _suite()
    lcd = s.target.lcd
    assert (lcd.width, lcd.height) == (240, 320)
    for stroke in (s.home_swipe, s.back_swipe, s.pull_swipe):
        keys.check_script(stroke, Yp3T28m.key_letters, panel=(lcd.width, lcd.height))
        assert s.player_keys(f"{stroke} 2500") == f"{stroke} 2500"
    zone = lcd.height - EDGE_ZONE
    x0, y0, x1, y1 = map(int, re.findall(r"\d+", s.home_swipe))
    assert y0 >= zone and y0 - y1 > abs(x1 - x0) and y0 - y1 > EDGE_ZONE * 3 // 4
    x0, y0, x1, y1 = map(int, re.findall(r"\d+", s.back_swipe))
    assert x0 < BACK_ZONE and y0 < zone and x1 - x0 > abs(y1 - y0) and x1 - x0 > lcd.width // 4
    x0, y0, x1, y1 = map(int, re.findall(r"\d+", s.pull_swipe))
    assert y0 < EDGE_ZONE and y1 - y0 > abs(x1 - x0) and y1 - y0 > EDGE_ZONE * 3 // 4
    keys.check_script(s.wps_back_key, Yp3T28m.key_letters)
    # Now Playing's Back is the stroke: Power's tap there locks the screen
    assert s.wps_back_key == "" and s.power_key == "B"


def test_back_outside_a_plugin() -> None:
    """Back (L) is the stroke in from the left in the core's screens of a
    build whose Power tap locks, on the vanilla build the title's tap, and
    with a yes/no shown Down (its No); in a plugin, or in a build without
    the lock, it stays Power (B); on a playing screen Left skips (Vol-)"""
    def sent(health: str, script: str, vanilla: bool = False, playing: bool = False,
             msgs: list[tuple[str, str]] | None = None) -> list[str]:
        s = _suite()
        if vanilla:
            s.features = s.features - {rt.TOUCH_GESTURES, rt.HOME_ANYWHERE}
        lines: list[str] = []
        h = gen.parse_health([health], ("plugin",))
        with mock.patch.object(s, "health", return_value=h), \
                mock.patch.object(s, "msgs", return_value=msgs or []), \
                mock.patch.object(s, "sh", side_effect=lambda line, timeout=0: lines.append(line)):
            s.keys(script, playing)
        return lines
    core = "health up 5 s act 1 plugin - locked 0 lit 1"
    back = Yp3T28mTorture.back_swipe
    tap = Yp3T28mTorture.title_tap
    assert sent(core, "D L 500 L+") == [f"keys v {back} 500 {back}"]
    assert sent("health up 5 s act 8 plugin snake.rock locked 0 lit 1", "L") == ["keys B"]
    assert sent("health up 5 s act 1 plugin -", "L") == ["keys B"]
    assert sent(core, "D L 500 L+", vanilla=True) == [f"keys v {tap} 500 {tap}"]
    for vanilla in (False, True):
        assert sent(core, "L 800", vanilla=vanilla, msgs=[("yesno", "Save Changes?")]) == \
            ["keys v 800"]
    assert sent("health up 5 s act 2 plugin - locked 0 lit 1", "L", playing=True) == ["keys v"]
