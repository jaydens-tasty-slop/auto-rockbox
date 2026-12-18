"""The YP3-T28M: an SL6801 board like the YP3 (targets/yp3), with a 240x320
touch panel and three keys (Power, Volume up and down) instead of the
128x160 panel and the five-way pad.

The boot ROM, flash, dev loop and dev shell are the YP3's; this is its target
with the T28M's panel and keys. Its Rockbox build is configure's `yp3t28m`
model (YP3_VARIANT_T28M, keypad TS28_PAD).
"""

from __future__ import annotations

from ...registry import register_target
from ...target import Lcd
from ..yp3 import Yp3
from . import torture

__all__ = ["Yp3T28m", "torture"]


@register_target
class Yp3T28m(Yp3):
    """Config ([targets.yp3t28m] in auto-rockbox.toml): the YP3's keys
    (smtlink, usb_port, card_uuid, elf, ...), read from this section.

    Keys for key scripts, as the build's dev shell takes them with TS28_PAD:
    S play, B back, M menu, V and v volume up and down, P power (which
    reports Back); touches as @X:Y and drags as @X:Y>X2:Y2 in panel pixels
    (keys.py), as on the TS28. `shot` prints the same byte-swapped RGB565
    as the YP3's, in 240 pixels per row.
    """

    name = "yp3t28m"
    summary = ("SL6801, 2 MiB NOR (XIP), 240x320 touch LCD, 3 keys; "
               "flashed from boot ROM USB 301a:2800")
    # the shell's `shot` prints each pixel through LCD_PIXELFORMAT, which the
    # T28M leaves at the YP3's RGB565SWAPPED (config/yp3.h)
    lcd = Lcd(240, 320, "rgb565-swapped")
    # no P: the Power key is Back (button-target.h), which B already presses
    key_letters = "SBMVv"
    # Clock's touch dashboard, not the YP3's list: the TS28's script may fit
    # (the same panel and keys) once proven here
    clock_keys = ""
    # The YP3's, and the touch panel (the key script's @X:Y). Not "framebuffer":
    # that reads the buffer out of RAM through the host's transport, which the
    # YP3 does not do; `shot` goes through the shell.
    capabilities = Yp3.capabilities | {"touch"}
