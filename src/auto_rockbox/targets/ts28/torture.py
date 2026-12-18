"""The TS28's torture run: the TS17's (targets/ts17/torture.py), as the
TS28's build shares its shell, in the TS28's dev folder (/ts28test). The
scenarios' pad keys are pressed as the TS28's (keymap-ts28.c): the volume
keys move in lists, Back goes back (held: home), Play selects, M opens the
context menu; on Now Playing and the radio a volume press skips or tunes.

    arb ts28 torture build/torture-ts28/rockbox.elf build/torture/RUN --hours 6

The dev shell needs the port's udev rule for its tty (tools/udev/70-ts28.rules
in the port). The bt-* scenarios run when the config gives the player its
Bluetooth address (bt_address).
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import ClassVar

from ...suites.rockbox_torture import (
    ALARM_WAKE,
    AMP,
    HOME_ANYWHERE,
    POWER_LOCK,
    TOUCH_GESTURES,
    r32_words,
)
from ...suites.torture import player_suite
from ..ts17.torture import Ts17Torture

GPIO_OUT1 = 0x40068204          # LARK_GPIO_OUT(1): pins 32-63's output levels
AMP_BIT = 1 << (54 - 32)        # GPIO54 high: the speaker's amplifier on (config/ts28.h)


@player_suite("ts28")
class Ts28Torture(Ts17Torture):
    """The torture run on the TS28. Config: as RockboxTorture's ([targets.ts28]
    menu_coverage)."""

    # the alarm's wake from power-off proven with USB in (2026-11-19);
    # Home from any screen a menu opens (HAVE_UI_TRANSITIONS, ts28 b4e0a85e);
    # the edges' swipes (ts28 3bbefd7a), on screens of their own too and the
    # pull from every screen a menu opens (gesture-fixes, 51afe8c0); Now
    # Playing pulled over the screen (pull-origin: pullreturn, gated on its
    # symbol); Power's tap locks with the screen out (HAVE_KEYLOCK_SCREEN_OFF;
    # powerlock skips builds whose health has no locked/lit, before ts28-next
    # dd93f578)
    features = Ts17Torture.features | {AMP, ALARM_WAKE, HOME_ANYWHERE, TOUCH_GESTURES, POWER_LOCK}
    power_key: ClassVar[str] = "P"
    locked_key: ClassVar[str] = "v"     # Vol-, as on the T28M where the lock stuck lit
    # The swipes as key-script drags (150 ms, ~1300-1400 px/s), each starting
    # in its edge's zone (apps/gui/transition.c: the scroll threshold, 16 px
    # at 160 dpi; edge_zone() two of them, back_zone() two and a half): Home
    # up from the bottom strip (y >= 288), Back rightwards from x < 40
    # outside that strip's corners, Now Playing pulled down from the top
    # strip (y < 32; while something plays). Let go, each is taken past 24 px
    # or flung over 500 px/s (swipe_taken()); a Back drawn along past a
    # quarter of the panel or over 250 px/s (transition_swipe_back()). On Now
    # Playing the Back stroke and Back (keymap-ts28.c) are Browse,
    # ACTION_WPS_BROWSE (wps.c); the stroke up is Home there too.
    home_swipe: ClassVar[str] = "@120:310>120:120"
    back_swipe: ClassVar[str] = "@10:160>200:160"
    pull_swipe: ClassVar[str] = "@120:4>120:200"
    # Plugins start in grid mode (apps/plugin.c: TOUCHSCREEN_BUTTON): a tap
    # in the top-left cell is BUTTON_TOPLEFT, the SGT puzzles' pause
    # (lib/keymaps.h BTN_PAUSE; sweep1217c: 16 of 37 had no way out by
    # keys; before rockbox 6b315518 the tap's lift shut that menu again).
    # Down held runs its menu to the last item, Quit, and stops there
    # whether the list wraps or not. The Back stroke where Back is a key of
    # the plugin's own: the keyboard's Cancel, Back there is backspace
    # (text_editor, sweep1217d). Back held, pluginlib's PLA_EXIT here, opens
    # a menu that a confirm stands behind (microcity: "Quit without saving?",
    # Yes chosen); one more Select once out does nothing.
    touch_exits: ClassVar[tuple[str, ...]] = ("@40:50 800 D++ S", back_swipe,
                                              "L++ 800 D++ S 800 S")
    wps_back_key: ClassVar[str] = "B"
    lcd_dpi: ClassVar[int | None] = 160     # config/ts28.h
    key_map: ClassVar[Mapping[str, str]] = {
        "UL": "B+",                     # Home: Back held, the main menu
        "S+": "M", "S*": "M",           # the context menu
        "L+": "B", "L*": "B", "R+": "S", "R*": "S",     # held back and in: as tapped
        "U": "V", "D": "v", "L": "B", "R": "S",
    }
    # Now Playing and the radio: a volume press skips or tunes, a hold
    # changes the volume; no seek key (the pad's held skips seek)
    playing_key_map: ClassVar[Mapping[str, str]] = {
        "UL": "B+", "S+": "M", "S*": "M",
        "R+": "V", "R*": "V", "L+": "v", "L*": "v", "U+": "V+", "D+": "v+",
        "R": "V", "L": "v", "U": "V+", "D": "v+",
    }

    def amp_on(self) -> bool:
        words = r32_words(self.sh(f"r32 {GPIO_OUT1:#x}"))
        return bool(words and words[0] & AMP_BIT)
