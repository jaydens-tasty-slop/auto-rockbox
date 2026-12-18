"""The M7: an SL6806 player like the YP4 (targets/yp4), with a 128x160
panel (ST7735S on an 8-bit bus), capacitive front keys and FIRM at NOR
0xc000 instead of 0x10000.

The boot ROM, download mode, NOR access and dev loop are the YP4's; this is
its target with the M7's panel and build. Its Rockbox build is configure's
`m7` model (M7_SL6806); the image goes where the board's own partition
table puts FIRM, and a YP4 build is refused (yp4/image.py).
"""

from __future__ import annotations

from ...registry import register_target
from ...target import Lcd
from ..yp4 import Yp4

__all__ = ["M7"]


@register_target
class M7(Yp4):
    """Config ([targets.m7] in auto-rockbox.toml): the YP4's keys (smtlink,
    usb_port, ...), read from this section; `elf` defaults to the m7 build
    dir's. The SL6806 boards share one ROM serial, so usb_port is the hub
    port the M7 is on (the device lock is the port's, shared with the YP4
    when they use the same one)."""

    name = "m7"
    summary = ("SL6806, 4 MiB NOR, 128x160 panel, touch keys; "
               "boot ROM download mode 301a:2800 (bring-up)")
    lcd = Lcd(128, 160)             # stock's window (Y4-F-0022)
    usb_product = "0005"            # its own (m7.h USB_PRODUCT_ID)
