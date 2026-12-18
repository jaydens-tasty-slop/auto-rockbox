"""The board flag's scenario (soak, weight 0: `arb yp3 soak ELF OUT --only
board-flag --hours 0.1`): Rockbox takes a valid flag over its own detection,
ignores every other flag, and charges at a board's own current only when a
known stock build names it (lcd-yp3.c board_flag(), power-yp3.c). One boot
without a flag shows what detection finds; then one boot per model id
picked on the CLI (how 4: named by stock only if the list names the same
board), one per model id from a known stock build (how 1), and one per flag
Rockbox must ignore (bad CRC, another version, a stale FIRM length, an id
the image doesn't run). Each boot's board line and charge current are
checked. The player's flag sector is put back at the end.

Each boot runs the player as another YP3 model for BOOT_S seconds: wrong
colours, keys or speaker. A how-1 flag charges at its model's current, so
only models whose current is at most the detected board's get one."""

from __future__ import annotations

import re
from typing import NamedTuple, cast

from ...engine import Outcome, StepContext, scenario
from ...suites.soak import boot
from . import Yp3, board_flag

BOOT_S = 25
NAMES = dict(zip(board_flag.IDS, ("YP3", "YP3-S", "YP3-A", "YP3-V"), strict=True))  # its log
OWN_MA = {"YP3": 150, "YP3-S": 200, "YP3-A": 300, "YP3-V": 150}   # power-yp3.c
LOWEST_MA = 150             # a board no known stock build names
_BOARD = re.compile(r"board: (\S+) \((flag|no flag), how \d+, (named|not named) by stock,")
_IGNORED = re.compile(r"board flag ignored: ([a-zA-Z ]+) \(")
_CHARGER = re.compile(r"charger set-up \w+: .*\((\d+) mA\)")


class Seen(NamedTuple):
    board: str
    flag: bool              # the flag named it
    named: bool             # a known stock build names it
    ignored: str            # why a flag was ignored, "" if none was
    ma: int | None          # the charge current set up


def _seen(log: str) -> Seen | None:
    """What the last boot in LOG found"""
    boards = list(_BOARD.finditer(log))
    if not boards:
        return None
    last = boards[-1]
    ignored = _IGNORED.search(log, boards[-2].end() if len(boards) > 1 else 0, last.start())
    ma = _CHARGER.search(log, last.end())
    return Seen(last[1], last[2] == "flag", last[3] == "named", ignored[1] if ignored else "",
                int(ma[1]) if ma else None)


def _ma(board: str, named: bool) -> int:
    return OWN_MA[board] if named else LOWEST_MA


@scenario("board-flag", suite="soak", area="boot", weight=0, target={"yp3"})
def board_flag_boots(step: StepContext) -> Outcome:
    t = cast(Yp3, step.target)
    out = Outcome()
    logs: list[str] = []

    def check(label: str, rec: bytes | None, want: Seen | None) -> Seen | None:
        """A boot with REC in the flag sector; WANT: what it must find"""
        with t.session() as rom:
            board_flag.write(rom, board_flag.sector(rec))
        b = boot(step, BOOT_S).outcome
        logs.append(f"== {label}\n{b.output}")
        out.problems += [f"{label}: {p}" for p in b.problems]
        out.lost = b.lost
        seen = None if b.lost else _seen(b.output)
        if not b.lost and (seen is None or (want is not None and seen != want)):
            out.problems.append(f"{label}: {seen}, not {want}")
        return seen

    with t.session() as rom:
        length = board_flag.table_firm_length(rom)
        saved = rom.read_flash(board_flag.BOARD_FLAG, board_flag.SECTOR)
    try:
        base = check("no flag", None, None)
        if base is None:
            return out
        if (base.flag, base.ignored, base.ma) != (False, "", _ma(base.board, base.named)):
            out.problems.append(f"no flag: {base}")
        for bid, name in NAMES.items():
            named = base.named and name == base.board
            check(f"{bid}, picked", board_flag.record(bid, length, how=4),
                  Seen(name, True, named, "", _ma(name, named)))
            if out.lost:
                return out
        for bid, name in NAMES.items():
            if OWN_MA[name] <= OWN_MA[base.board]:
                check(f"{bid}, known stock", board_flag.record(bid, length, how=1),
                      Seen(name, True, True, "", OWN_MA[name]))
                if out.lost:
                    return out
        other = next(b for b, n in NAMES.items() if n != base.board)
        for label, rec, why in (
                ("bad CRC", board_flag.record(other, length, bad_crc=True), "CRC"),
                ("version 2", board_flag.record(other, length, version=2), "version"),
                ("stale FIRM length", board_flag.record(other, length ^ 0x1000), "FIRM length"),
                ("foreign id", board_flag.record("yp3-t28m", length), "id")):
            check(label, rec, base._replace(ignored=why))
            if out.lost:
                return out
    finally:
        out.output = "\n".join(logs)
        if not out.lost:
            with t.session() as rom:
                board_flag.write(rom, saved)
    out.note = (f"FIRM length {length:#x}: {base.board}, "
                f"{'named' if base.named else 'not named'} by stock, {base.ma} mA")
    return out
