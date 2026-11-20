"""The TS28's torture run: the TS17's (targets/ts17/torture.py), as the
TS28's build shares its shell, in the TS28's dev folder (/ts28test). The
scenarios' pad keys are pressed as the TS28's (keymap-ts28.c): the volume
keys move in lists, Back goes back (held: home), Play selects, M opens the
context menu; on Now Playing and the radio a volume press skips or tunes.

    arb ts28 torture build/torture-ts28/rockbox.elf build/torture/RUN --hours 6

The dev shell needs the port's udev rule for its tty (tools/udev/70-ts28.rules
in the port). No Bluetooth build: the bt-* scenarios stay out unless the
config gives the player an address.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import ClassVar

from ...suites.torture import player_suite
from ..ts17.torture import Ts17Torture


@player_suite("ts28")
class Ts28Torture(Ts17Torture):
    """The torture run on the TS28. Config: as RockboxTorture's ([targets.ts28]
    menu_coverage)."""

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
