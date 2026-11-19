"""The TS28's torture run: the TS17's (targets/ts17/torture.py), as the
TS28's build shares its shell, in the TS28's dev folder (/ts28test).

    arb ts28 torture build/torture-ts28/rockbox.elf build/torture/RUN --hours 6

The dev shell needs the port's udev rule for its tty (tools/udev/70-ts28.rules
in the port). No Bluetooth build: the bt-* scenarios stay out unless the
config gives the player an address.
"""

from __future__ import annotations

from ...suites.torture import player_suite
from ..ts17.torture import Ts17Torture


@player_suite("ts28")
class Ts28Torture(Ts17Torture):
    """The torture run on the TS28. Config: as RockboxTorture's ([targets.ts28]
    menu_coverage)."""
