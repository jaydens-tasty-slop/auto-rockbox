"""soak --expect: a line every boot of a step must log (a driver's start-up
report, such as the YP3's flash mode), counted per boot by the player's boot
line, so that a step with a reset in it (crash, failsafe) can't pass on its
first boot alone."""

from __future__ import annotations

import tempfile
from pathlib import Path

from auto_rockbox.suites.soak import SoakSuite, every_boot
from auto_rockbox.targets.yp3 import Yp3
from auto_rockbox.workspace import Workspace

NOR = r"^nor: 85 60 15 -> quad 54\.9 MHz$"
QUAD = "nor: 85 60 15 -> quad 54.9 MHz"


def suite(*expect: str) -> SoakSuite:
    with tempfile.TemporaryDirectory() as tmp:
        elf = Path(tmp) / "rockbox.elf"
        elf.write_bytes(b"")
        return SoakSuite(Yp3(Workspace(Path("/nonexistent"))), elf, False, None, expect)


def boots(*lines: str) -> str:
    out = []
    for i, line in enumerate(lines, 1):
        out += [f"--- boot {i} --- 1200 ms after reset", line, "init done at tick 191"]
    return "\n".join(out) + "\n"


def test_every_boot() -> None:
    """Each boot has the line: no problem; one boot of two without it (the
    second came up on the fallback): the step fails, naming the count"""
    s = suite(NOR)
    assert every_boot(s, boots(QUAD)) == []
    assert every_boot(s, boots(QUAD, QUAD)) == []
    assert every_boot(s, boots(QUAD, "nor: 85 60 15 -> single (slow)")) == \
        [f"every boot: {NOR} in 1 of 2 boots"]
    assert every_boot(s, boots("nor: 85 60 15 -> quad 48 MHz")) == \
        [f"every boot: {NOR} in 0 of 1 boots"]


def test_no_log_no_judgement() -> None:
    """A step whose reset took the log (the recovery step) has no boot line
    and nothing to judge; without --expect nothing is checked"""
    assert every_boot(suite(NOR), "no dev log (not a YP3_DEV build, or SRAM lost)\n") == []
    assert every_boot(suite(), boots("anything")) == []
