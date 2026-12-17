"""`arb db-check`: a Rockbox database checked on the host (auto_rockbox.tcdb)."""

from __future__ import annotations

import struct
import sys
from argparse import Namespace
from pathlib import Path

from .. import tcdb
from ..registry import Context, arg, command


@command("db-check", help="check a database: entries against the scan, tag files in order",
         target=False, args=[
             arg("db", type=Path, help="the .rockbox folder holding database_*.tcd"),
             arg("--temp", type=Path, metavar="TCD",
                 help="the scan's database_tmp.tcd, copied before the commit took it"),
             arg("--first", type=int, default=0, metavar="N",
                 help="master index of the temp file's first entry (an update's: the "
                      "entries before it)"),
             arg("--same", type=Path, metavar="DB",
                 help="another database that must be byte-identical (in RAM against "
                      "on the card)"),
         ])
def db_check(ctx: Context, args: Namespace) -> int:
    """Every live entry's sorted-tag strings against the scan (--temp), each
    sorted tag file in the browser's order and the unique tags once each;
    --same: the master index and the sorted tag files byte-identical"""
    try:
        db = tcdb.read_db(args.db)
        temp = tcdb.read_temp(args.temp) if args.temp else None
        bad = tcdb.check(db, temp, args.first)
        if args.same:
            other = tcdb.read_db(args.same)
            if other.entries != db.entries:
                bad.append(f"master index differs from {args.same}")
            bad += [f"{tcdb.TAGS[t]}: differs from {args.same}"
                    for t in tcdb.SORTED if other.tags[t] != db.tags[t]]
    except (OSError, ValueError, struct.error) as e:
        print(f"arb db-check: {e}", file=sys.stderr)
        return 2
    counts = ", ".join(f"{tcdb.TAGS[t]} {tcdb.HEADER.unpack_from(db.tags[t])[2]}"
                       for t in tcdb.SORTED)
    print(f"{len(db.entries)} entries; {counts}")
    for b in bad:
        print(f"  {b}")
    print("ok" if not bad else f"{len(bad)} problems")
    return 0 if not bad else 1
