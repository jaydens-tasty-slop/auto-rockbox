"""The YP3-T28M's torture run: the YP3's (targets/yp3/torture.py: its boots,
retained-SRAM crash records, FM tuner and LCD gate, in the same /yp3dev dev
folder) with the T28M's keys and touch, as Ts28Torture adapts the TS17's.

    arb yp3t28m torture build/torture-t28m/rockbox.elf build/torture/RUN --hours 6

The pad scenarios press the T28M's three keys (button-target.h: TS28_PAD, the
TS28's keymap-ts28.c, so the TS28's key map): the volume keys move in lists,
Power held goes Home (its tap locks the screen), Back is the stroke in from
the left, Play selects, M opens the context menu; on Now Playing and the
radio a volume press skips or tunes. On the vanilla build (no swipes) Back
is a tap on the list's title or Now Playing's top strip (keys()).
Config: as Yp3Torture's ([targets.yp3t28m] menu_coverage, heap_floor for
`heapfloor`, bt_address).

Left out against the YP3's: Bluetooth game controllers (HAVE_BLUETOOTH_HID is
off on the T28M) and the amp scenario (the YP3's boots hold the amplifier
off, `speaker=0`).
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any, ClassVar

from ...keys import SUFFIXES
from ...suites.rockbox_torture import (
    BT_HID,
    HOME_ANYWHERE,
    MAIN_MENU,
    POWER_LOCK,
    TOUCH_GESTURES,
    image_has,
)
from ...suites.torture import player_suite
from ...target import Target
from ..ts28.torture import Ts28Torture
from ..yp3.torture import Yp3Torture

# The enhanced build's swipes and Home from any screen (HAVE_TOUCH_GESTURES,
# apps/gui/transition.c) exist as this function; the vanilla build
# (-DTOUCH_VANILLA) has neither it nor them
GESTURE_SYMBOL = "transition_edge_swipe"


@player_suite("yp3t28m")
class Yp3T28mTorture(Yp3Torture):
    """The torture run on the YP3-T28M."""

    # No Bluetooth HID (config/yp3.h); the speaker amplifier (GPIO1.30) is
    # not read: the YP3's boots hold it off. TOUCH_GESTURES and HOME_ANYWHERE
    # are declared and dropped for an ELF of the vanilla flavour (__init__):
    # without HAVE_UI_TRANSITIONS the enhanced build draws no frames, but
    # decides each swipe on release as the TS28's "Screen Transitions off"
    features = (Yp3Torture.features - {BT_HID}) | {HOME_ANYWHERE, TOUCH_GESTURES, POWER_LOCK}
    # The swipes as key-script drags, each starting in its edge's zone
    # (apps/gui/transition.c, threshold = 16 px at 160 dpi, 14 px at the
    # T28M's 143): Home up from the bottom strip (y >= 320 - 2*14 = 292),
    # Back rightwards from x < 35 (2.5 thresholds) outside that strip's
    # corners, Now Playing pulled down from the top strip (y < 28). On the
    # same 240x320 panel as the TS28's, so the TS28's strokes serve.
    home_swipe: ClassVar[str] = Ts28Torture.home_swipe
    back_swipe: ClassVar[str] = Ts28Torture.back_swipe
    pull_swipe: ClassVar[str] = Ts28Torture.pull_swipe
    # A plugin's touch exits, after the keys': the TS28's (the same keypad,
    # key map and panel): the puzzles' pause cell, the Back stroke, and Back
    # held into a menu with a confirm (microcity)
    touch_exits: ClassVar[tuple[str, ...]] = Ts28Torture.touch_exits
    # Power is the one key and sends BUTTON_BACK: a plugin reads it as its
    # Back, but in the core's screens its tap locks with the screen out
    # (POWER_LOCK, keymap-ts28.c; held, Home, then power-off). There Back is
    # the stroke in from the left (keys()), in Now Playing too
    wps_back_key: ClassVar[str] = ""
    power_key: ClassVar[str] = "B"
    locked_key: ClassVar[str] = "v"     # Vol-: the board has no Up or Down
    # The vanilla build's Back, without the stroke: a tap on the list's
    # title, under the status bar (apps/gui/bitmap/list.c: ACTION_STD_CANCEL),
    # which on Now Playing is in its skin's top strip, Browse
    # (cabbiev2.240x320x16.yp3t28m.wps: %T(0,0,240,45,browse); the failsafe
    # and default skins have no regions: Home alone leaves them). Board,
    # 12/16: System -> the main menu; cabbiev2's Now Playing left
    title_tap: ClassVar[str] = "@120:20"
    lcd_dpi: ClassVar[int | None] = 143     # config/yp3t28m.h
    key_map: ClassVar[Mapping[str, str]] = Ts28Torture.key_map
    # No database (config/yp3.h leaves HAVE_TAGCACHE out of the T28M for
    # heap): no Database in the main menu, db and dbdeep skip
    main_menu: ClassVar[tuple[str, ...]] = tuple(i for i in MAIN_MENU if i != "database")
    # Past the T28M's heap or not built for it, besides the YP3's limits:
    # Opus, Vorbis, WMA and Speex play with lent codec memory in a 93 KB
    # playback block, more than a dev build's heap ever holds ("Not enough
    # memory to play", the release's too with Bluetooth on); AAC is left
    # out of the T28M (its 64 KiB codec arena)
    slow_codecs: ClassVar[tuple[str, ...]] = (
        *Yp3Torture.slow_codecs, "opus_", "vorbis_", "wma_", "speex_", "aac_")
    # The same formats in the stress set: codecmix drew vorbis_q0.ogg and
    # shuffle played aac_lc_256.m4a, whose splash or codec error failed the
    # step (dev11, 12/17)
    stress_limits: ClassVar[tuple[str, ...]] = ("opus_", "vorbis_", "speex_", "aac_")
    playing_key_map: ClassVar[Mapping[str, str]] = Ts28Torture.playing_key_map

    def __init__(self, target: Target, image: Path, **kw: Any) -> None:
        # the features before the base class reads them (cfgs(), plan())
        if image.suffix == ".elf" and image.is_file() and not image_has(image, GESTURE_SYMBOL):
            self.features = self.features - {HOME_ANYWHERE, TOUCH_GESTURES}
        super().__init__(target, image, **kw)

    def keys(self, script: str, playing: bool = False) -> None:
        """As the base's, but Back (L, L+, L*; not on a PLAYING screen, where
        Left skips or tunes) outside a plugin, where Power's tap locks the
        screen (health's `locked`, HAVE_KEYLOCK_SCREEN_OFF), is the stroke in
        from the left, on the vanilla build the title's tap; with a yes/no up
        (one shown this step), which takes neither, Down: any key but Play is
        its No (yesno.c). A plugin keeps Power as Back. A plugin opened or
        left within SCRIPT keeps the first state's Back."""
        tokens = script.split()
        if not playing and any(t.rstrip(SUFFIXES) == "L" for t in tokens):
            h = self.health()
            if "locked" in h.fields and h.fields.get("plugin", "-") == "-":
                if any(kind == "yesno" for kind, _ in self.msgs()):
                    back = "D"
                elif TOUCH_GESTURES in self.features:
                    back = self.back_swipe
                else:
                    back = self.title_tap
                script = " ".join(back if t.rstrip(SUFFIXES) == "L" else t for t in tokens)
        super().keys(script, playing)
