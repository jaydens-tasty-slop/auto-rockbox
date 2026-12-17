"""A Rockbox database (.rockbox/database_*.tcd) read and checked on the host:
every live entry's sorted-tag strings against the scan's temp file
(database_tmp.tcd, kept before the commit takes it), each sorted tag file in
the browser's order, and the unique tags without a string twice. A commit
that sorts on the card (TAGCACHE_LOWMEM) must give what the in-RAM sort gives.

Layout as apps/tagcache.c writes it (little-endian, 32-bit players).
"""

from __future__ import annotations

import struct
from dataclasses import dataclass
from itertools import pairwise
from pathlib import Path

MAGIC = 0x54434810
TAG_COUNT = 23                      # enum tag_type's real tags (tagcache.h)
TAGS = ("artist", "album", "genre", "title", "filename", "composer", "comment",
        "albumartist", "grouping", "year", "discnumber", "tracknumber",
        "canonicalartist")          # the first of TAG_COUNT, by number
SORTED = (0, 1, 2, 3, 5, 6, 7, 8, 12)       # TAGCACHE_SORTED_TAGS
UNIQUE = tuple(t for t in SORTED if t != 3)  # TAGCACHE_UNIQUE_TAGS: not title
FLAG_DELETED = 0x0001
UNTAGGED = "<Untagged>"
TAG_MAXLEN = 520                    # MAX_PATH * 2

HEADER = struct.Struct("<3i")                       # magic, datasize, entry_count
MASTER = struct.Struct("<6i")                       # + serial, commitid, dirty
INDEX = struct.Struct(f"<{TAG_COUNT}ii")            # tag_seek[], flag
TEMP = struct.Struct(f"<{TAG_COUNT}i{TAG_COUNT}h2xii")  # offsets, lengths, flag, data_length
TAGFILE = struct.Struct("<ii")                      # tag_length, idx_id


@dataclass
class Database:
    entries: list[tuple[int, ...]]          # tag_seek[] and the flag last
    tags: dict[int, bytes]                  # a sorted tag's file
    dirty: int


def cstr(b: bytes) -> str:
    return b.split(b"\0", 1)[0].decode("utf-8", "replace")


def read_db(d: Path) -> Database:
    raw = (d / "database_idx.tcd").read_bytes()
    magic, _, count, _, _, dirty = MASTER.unpack_from(raw)
    if magic != MAGIC:
        raise ValueError(f"{d}/database_idx.tcd: magic {magic:#x}")
    entries = [INDEX.unpack_from(raw, MASTER.size + i * INDEX.size) for i in range(count)]
    tags = {t: (d / f"database_{t}.tcd").read_bytes() for t in SORTED}
    return Database(entries, tags, dirty)


def tag_entries(data: bytes) -> list[tuple[int, str]]:
    """A tag file's entries: (seek, string)"""
    _, size, count = HEADER.unpack_from(data)
    out, p = [], HEADER.size
    for _ in range(count):
        length, _ = TAGFILE.unpack_from(data, p)
        out.append((p, cstr(data[p + TAGFILE.size:p + TAGFILE.size + length])))
        p += TAGFILE.size + length
    if p != HEADER.size + size:
        raise ValueError(f"tag file: entries end at {p}, header says {HEADER.size + size}")
    return out


def string_at(data: bytes, seek: int) -> str:
    length, _ = TAGFILE.unpack_from(data, seek)
    return cstr(data[seek + TAGFILE.size:seek + TAGFILE.size + length])


def read_temp(path: Path) -> list[dict[int, str]]:
    """The temp file's entries: each sorted tag's string"""
    raw = path.read_bytes()
    _, _, count = HEADER.unpack_from(raw)
    out, p = [], HEADER.size
    for _ in range(count):
        f = TEMP.unpack_from(raw, p)
        offsets, lengths, data_length = f[:TAG_COUNT], f[TAG_COUNT:2 * TAG_COUNT], f[-1]
        data = raw[p + TEMP.size:p + TEMP.size + data_length]
        out.append({t: cstr(data[offsets[t]:offsets[t] + lengths[t]]) for t in SORTED})
        p += TEMP.size + data_length
    return out


def sort_key(s: str) -> tuple[int, bytes]:
    """compare()'s order: untagged first, then case-blind on bytes (ASCII
    letters folded, as strncasecmp; bytes unsigned, as ARM's char: an x86
    simulator orders non-ASCII bytes first)"""
    return (0, b"") if s == UNTAGGED else (1, s.encode()[:TAG_MAXLEN].lower())


def check(db: Database, temp: list[dict[int, str]] | None = None, first: int = 0) -> list[str]:
    """What is wrong with DB: the problems, none for a good one. TEMP's
    entries are the master's from FIRST on (the entries before them were
    in the database already)."""
    bad: list[str] = []
    if db.dirty:
        bad.append("master header marked dirty")
    for t in SORTED:
        try:
            entries = tag_entries(db.tags[t])
        except (ValueError, struct.error) as e:
            bad.append(f"{TAGS[t]}: {e}")
            continue
        keys = [sort_key(s) for _, s in entries]
        if any(a > b for a, b in pairwise(keys)):
            bad.append(f"{TAGS[t]}: tag file not in order")
        if t in UNIQUE and len({k[1] for k in keys}) != len(keys):
            bad.append(f"{TAGS[t]}: a string twice in a unique tag")
    if temp is not None and len(db.entries) < first + len(temp):
        bad.append(f"{len(db.entries)} entries, {first} + {len(temp)} expected")
    for i, e in enumerate(db.entries):
        if e[-1] & FLAG_DELETED:
            continue
        for t in SORTED:
            try:
                s = string_at(db.tags[t], e[t])
            except struct.error:
                bad.append(f"entry {i}: {TAGS[t]} seek {e[t]} outside the file")
                continue
            if temp is not None and first <= i < first + len(temp) and s != temp[i - first][t]:
                bad.append(f"entry {i}: {TAGS[t]} {s!r}, scanned {temp[i - first][t]!r}")
        if len(bad) > 20:
            bad.append("...")
            break
    return bad
