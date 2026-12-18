"""The board flag's scenario (soak, weight 0: `arb yp3 soak ELF OUT --only
board-flag --hours 0.1`): Rockbox takes a valid flag over its own detection
and ignores every other flag (lcd-yp3.c, board_flag()). One boot without a
flag shows the board detection names; then one boot per model id, each
naming that model from the flag, and one per flag Rockbox must ignore (bad
CRC, another version, a stale FIRM length, an id the image doesn't run),
each naming the detected board again with the reason it logs. The player's
flag sector is put back at the end.

Each boot runs the player as another YP3 model for BOOT_S seconds: wrong
colours, keys or speaker, and that model's charge current (the YP3-A's is
the highest)."""

from __future__ import annotations

import re
from typing import cast

from ...engine import Outcome, StepContext, scenario
from ...suites.soak import boot
from . import Yp3, board_flag

BOOT_S = 25
NAMES = dict(zip(board_flag.IDS, ("YP3", "YP3-S", "YP3-A", "YP3-V"), strict=True))  # its log
_BOARD = re.compile(r"board: (\S+) \((flag|no flag),")
_IGNORED = re.compile(r"board flag ignored: ([a-zA-Z ]+) \(")


def _seen(log: str) -> tuple[str, bool, str] | None:
    """The last boot's board, whether the flag named it, and why a flag was
    ignored ("" if none was)"""
    boards = list(_BOARD.finditer(log))
    if not boards:
        return None
    last = boards[-1]
    ignored = _IGNORED.search(log, boards[-2].end() if len(boards) > 1 else 0, last.start())
    return last[1], last[2] == "flag", ignored[1] if ignored else ""


@scenario("board-flag", suite="soak", area="boot", weight=0, target={"yp3"})
def board_flag_boots(step: StepContext) -> Outcome:
    t = cast(Yp3, step.target)
    out = Outcome()
    logs: list[str] = []

    def boot_with(label: str, rec: bytes | None) -> tuple[str, bool, str] | None:
        with t.session() as rom:
            board_flag.write(rom, board_flag.sector(rec))
        b = boot(step, BOOT_S).outcome
        logs.append(f"== {label}\n{b.output}")
        out.problems += [f"{label}: {p}" for p in b.problems]
        out.lost = b.lost
        seen = None if b.lost else _seen(b.output)
        if seen is None and not b.lost:
            out.problems.append(f"{label}: no board line")
        return seen

    with t.session() as rom:
        length = board_flag.table_firm_length(rom)
        saved = rom.read_flash(board_flag.BOARD_FLAG, board_flag.SECTOR)
    try:
        base = boot_with("no flag", None)
        if base is None:
            return out
        if base[1:] != (False, ""):
            out.problems.append(f"no flag: {base}")
        for bid, name in NAMES.items():
            seen = boot_with(bid, board_flag.record(bid, length))
            if out.lost:
                return out
            if seen != (name, True, ""):
                out.problems.append(f"flag {bid}: {seen}, not ({name!r}, True, '')")
        other = next(b for b, n in NAMES.items() if n != base[0])
        for label, rec, why in (
                ("bad CRC", board_flag.record(other, length, bad_crc=True), "CRC"),
                ("version 2", board_flag.record(other, length, version=2), "version"),
                ("stale FIRM length", board_flag.record(other, length ^ 0x1000), "FIRM length"),
                ("foreign id", board_flag.record("yp3-t28m", length), "id")):
            seen = boot_with(label, rec)
            if out.lost:
                return out
            if seen != (base[0], False, why):
                out.problems.append(f"{label}: {seen}, not ({base[0]!r}, False, {why!r})")
    finally:
        out.output = "\n".join(logs)
        if not out.lost:
            with t.session() as rom:
                board_flag.write(rom, saved)
    out.note = f"FIRM length {length:#x}, detected {base[0]}"
    return out
