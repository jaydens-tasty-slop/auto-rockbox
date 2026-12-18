"""The TS28: a Tengsen player on the Actions "Lark" SoC, like the TS17
(targets/ts17), with a 240x320 touch panel, a speaker and six keys.

The boot ROM, the boot chain (byte-identical to the TS17's), the flash layout
(stock's application at NOR 0x14000, which our image replaces behind the
same pinned rescue stub) and the dev loop's transport are the TS17's, so this
is the TS17's target with the TS28's board: its model text (checked before
every write: both players are 10d6:10d6 in download mode), panel, keys and
dev build. Bring-up state: docs/ts28/ in the port's tree.
"""

from __future__ import annotations

from typing import ClassVar

from ...registry import register_target
from ...target import Lcd
from ..ts17 import Ts17, gadget
from ..ts17.adfu import Ts17Error
from . import torture

__all__ = ["Ts28", "torture"]

# PSRAM after a return (docs/ts28/hardware.md, Rockbox on the TS28): the
# boot chain sets its controller up but leaves XIP mapping entry 1 out (reads
# give junk), and its cache may answer with stale lines even through the
# uncached view. Entry 1 as at application entry (Lark fact L-F-0019):
PSRAM_MAP = ((0x40010308, 0x1800000F), (0x4001030C, 0))
PSRAM_CACHE_OP = 0x40018004     # lark.h LARK_PSRAM_CACHE_OP: discard is INV | GO
PSRAM_CACHE_DISCARD, PSRAM_CACHE_GO = 0x9, 0x1
PSRAM_BASE, PSRAM_UNCACHED, PSRAM_SIZE = 0x18000000, 0x1C000000, 0x400000
BOUNCE = 0x01041000             # SRAM past the gadget's results (gadget.GADGET_OUT)
BOUNCE_BYTES = 0x12C00          # up to 0x01053c00, in the 0x01040000..0x01058000 block


@register_target
class Ts28(Ts17):
    """Config ([targets.ts28] in auto-rockbox.toml): the TS17's keys (image,
    card_uuid, stock_cells, model_tag, lock, shell_lock, usb_port,
    bt_address), for this player.

    Keys for key scripts: B back, S play/pause (select), M the "M" key,
    V v volume up and down (skip right and left), P power; touches as
    @X:Y and drags as @X:Y>X2:Y2 in panel pixels (keys.py).
    """

    name = "ts28"
    summary = ("Actions Lark (Cortex-M4F), 240x320 touch panel, 4 MiB SPI NOR run in place, "
               "ADFU download mode")
    lcd = Lcd(240, 320)
    key_letters = "BSMVvP"
    # Grows as the drivers come up (docs/ts28/checklist.md); the battery
    # reading and the charger guard are the chip's, as on the TS17. The
    # shell's tty needs the port's udev rule (tools/udev/70-ts28.rules).
    # usb-poweroff: the Lark config's HAVE_POWEROFF_WHILE_CHARGING. touch2:
    # two fingers at once (TOUCHSCREEN_POINTS; key scripts' &X:Y, the shell's
    # `points`)
    capabilities = frozenset({"battery", "storage", "framebuffer", "touch", "touch2", "fm",
                              "mic", "usb", "shell", "usb-poweroff"})
    dev_dir = "/ts28test"
    model_tag: ClassVar[str] = "xlx_TS28"   # NOR 0x1338 (Lark fact L-F-0018)
    usb_product: ClassVar[str | None] = "0003"     # ts28.h
    # Plugins play in the touch grid (thirds of the panel: @40:53 top left,
    # @120:160 centre): Back quits, Play pauses; Snake and Rockblox open on
    # a menu (Play takes its first row, volume up wraps to Quit)
    games: ClassVar[dict[str, str]] = {
        "games/pong.rock": "12000 @40:53+ @40:266+ @200:53+ @200:266+ 2000 B",
        # down and right: away from the walls (it starts near the top left)
        "games/snake.rock": "12000 S 2000 @120:266 1000 @200:160 1000 @120:266 1000 @200:160 "
                            "2000 B 1500 V 500 S",
        "games/rockblox.rock": "12000 S 2000 @40:160 @200:160 @40:266 @120:160 2000 B 1500 V "
                               "500 S",
    }

    # Clock's dashboard: the time (the face, or Set the time while it's
    # unset) and four tiles (Alarms, Stopwatch / Timer, Game clock); Play
    # starts and stops the stopwatch, Back goes back and leaves. The Now
    # Playing sheet: pulled down from the top, held a second, let go open;
    # pushed back up
    clock_keys = ("12000 @180:180 1500 S 2000 S 1000 B 1500 @70:260 1500 B 1500 @70:180 1500 B "
                  "1500 @180:260 1500 B 1500 @120:90 1500 B 1500 @120:2>120:200+ 2500 "
                  "@120:250>120:20 2500 B")
    # The on-screen pad at 160 dpi (onscreen_pad.c's layout): the d-pad's
    # arms at 41:303 down, 22:284 left, 41:265 up, 60:284 right; A at
    # 215:271, the power key at 109:260; Play resumes from the menu it
    # opens; the power key again at once (unsteered, the snake soon dies)
    # and a slow drag scrolls Quit to the bottom (292)
    pad_keys = ("12000 S 2500 @41:303 700 @22:284 700 @41:265 700 @60:284 700 @215:271 1500 "
                "@215:271 1500 @109:260 2500 S 500 @109:260 2500 @120:280>120:120+ 1500 "
                "@120:292 3000")

    def _framebuffer_bytes(self, addr: int, size: int) -> bytes:
        """The framebuffer is in PSRAM: the gadget maps it again, discards the
        cache and copies it through the uncached view into SRAM, which the ROM
        reads. The return itself flips a few bits (the same cells each time:
        ~80 single-pixel specks a frame), so the logged CRC rarely matches."""
        if PSRAM_BASE <= addr < PSRAM_BASE + PSRAM_SIZE:
            addr += PSRAM_UNCACHED - PSRAM_BASE
        out = bytearray()
        with self.session() as s:
            ops = gadget.Ops()
            for reg, val in PSRAM_MAP:
                ops.w32(reg, val)
            s.values(ops.w32(PSRAM_CACHE_OP, PSRAM_CACHE_DISCARD)
                     .poll(PSRAM_CACHE_OP, PSRAM_CACHE_GO, 0))
            for off in range(0, size, BOUNCE_BYTES):
                n = min(BOUNCE_BYTES, size - off)
                r = s.run(gadget.Ops().copy(addr + off, BOUNCE, n))
                if r.nfault:
                    raise Ts17Error(f"framebuffer copy: {r.describe_faults()}")
                out += s.link.read(BOUNCE, n)
        return bytes(out)
