"""The SL6806 players' torture run (the YP4 and the M7): the shared Rockbox
torture (suites/rockbox_torture.py) on the YP3's dev shell and port code, in
their dev folder (/yp4dev).

    arb yp4 torture build/torture-yp4/rockbox.elf build/torture/RUN --until 08:00

Every boot holds the charger off (the dev run config's charge=off,
power-yp4.c). The settings files and the tone go into /yp4dev once per run,
over USB mass storage (the YP3's image carries them, this one does not). A
crash is collected from the SRAM a watchdog reset keeps, as on the YP3: the
fault record, thread snapshot and dev log code is the YP3's.

Left out against the YP3's: the builds have no recording or FM radio (no
record, recui, fmui; nor the YP3's fm), no Bluetooth (no bt-*; keep
[targets.yp4] bt_address unset), no clock (CONFIG_RTC: rtc skips, no wake),
no touch, no LCD clock gate read (sleep) and no speaker (its amplifier's
pin 96 stays undriven: no amp). No charge limit (no HAVE_CHARGE_LIMIT).
"""

from __future__ import annotations

import re
import time
from pathlib import Path
from typing import Any

from ...suites.rockbox_torture import MAIN_MENU, RockboxTorture
from ...suites.torture import Records, player_suite
from ...target import Target
from ..yp3.torture import Yp3Torture, retained_records
from . import Yp4
from .rom import wait_rom

# known too slow: WavPack 24/96 on the YP3's Cortex-M4 at 192 MHz, the same
# CPU and clock (unmeasured here). The SL6806 plays ffmpeg's 1 s Ogg pages
# (Vorbis and Opus: the lent block holds the largest page twice), so none of
# the YP3's page limits
SLOW_CODECS = ("wv_24",)
# Error messages a scenario provokes on purpose, where the cause is the
# YP3's too. The YP3's heap refusals are left out: the SL6806 has ~481 KB
# free at rest against its ~170 KB, so "Not enough memory for the database"
# (db, dbdeep) and a theme's "Not enough memory to play" or "leaves little
# memory" (theme) would be news here
EXPECTED_MSG = {
    # a database selection past the playlist's 400 tracks
    # (MAX_FILES_IN_PLAYLIST_MAX in sl6806.h, as in yp3.h)
    "dbdeep": re.compile(r"(?i)selection too big"),
}


@player_suite("yp4", "m7")
class Yp4Torture(RockboxTorture):
    """The torture run on the SL6806 players. Config: as RockboxTorture's
    ([targets.yp4] or [targets.m7] menu_coverage, volume_db)."""

    slow_codecs = SLOW_CODECS
    expected_msgs = EXPECTED_MSG
    # no Recording or FM Radio (no HAVE_RECORDING, no tuner)
    main_menu = tuple(i for i in MAIN_MENU if i not in ("recording", "fm"))
    crash_lines = Yp3Torture.crash_lines    # recovery-watchdog-yp3.c, shared

    def __init__(self, target: Target, image: Path, **kw: Any) -> None:
        super().__init__(target, image, **kw)
        if not isinstance(target, Yp4):
            raise TypeError(f"{target.name}: not an SL6806 player")
        self.yp4 = target
        self.shell = target.shell(image)        # names the addresses in `ticks:` by IMAGE

    def boot_settings(self) -> dict[str, str]:
        # no whole charge has yet been seen to end at the PMU's "full": an
        # unattended run holds the charger off
        return {"charge": "off"}

    def wait_host(self, timeout: float) -> bool:
        return wait_rom(time.monotonic() + timeout, port=self.yp4.usb_port) is not None

    def records(self) -> Records:
        return retained_records(self.yp4.read_retained(self.image), self.image,
                                self.yp4.function_names(self.image),
                                self.yp4.symbolizer(self.image).names)
