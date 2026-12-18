"""Language slots: one compiled Rockbox language that the firmware reads in
place from the flash (HAVE_FLASH_LANGUAGE, apps/language.c).

Format v1, little-endian: a 64-byte header, the absolute address of each
string in ID order, then the strings. The firmware uses a slot only if its
magic, format, ids, count and base match the build's, the CRC matches, every
address points into the strings and the last byte is a NUL; anything else
shows English. An erased slot (all 0xFF) is English.

The strings come from the build's own .lng (genlang's binary, subheader 0:
the core), which genlang fills with English where a phrase isn't translated.
The build's ids and slot geometry are in its rockbox-info.txt
("Language IDs:", "Language slot: offset,size,address").
"""

from __future__ import annotations

import struct
import zlib
from dataclasses import dataclass
from pathlib import Path

MAGIC = b"RBLS"
FORMAT = 1
HEADER = struct.Struct("<4sHBBIHHIII36s")
assert HEADER.size == 64
CRC_AT = 20                 # the crc field's offset in the header
NAME_MAX = 35               # name bytes before the terminating NUL
LNG_COOKIE = 0x1A
LNG_VERSION = 0x06


class SlotError(ValueError):
    """A .lng or build description that doesn't make a slot"""


@dataclass(frozen=True)
class Lng:
    """A compiled Rockbox language (.lng): its flags and core strings"""
    target_id: int
    flags: int
    strings: list[bytes]    # by ID, without the NUL


@dataclass(frozen=True)
class Build:
    """What a slot must match: from the build's rockbox-info.txt"""
    ids: int
    offset: int
    size: int
    base: int               # the slot's address in the CPU's map (XIP)


def parse_lng(data: bytes) -> Lng:
    """The core strings of a .lng; every ID from 0 up must be there once"""
    if len(data) < 10 or data[0] != LNG_COOKIE or data[1] != LNG_VERSION:
        raise SlotError("not a version 6 .lng")
    count, size, offset = struct.unpack_from(">HHH", data, 4)
    blob = data[offset:offset + size]
    if len(blob) != size:
        raise SlotError(f"the core strings end past the file ({offset} + {size})")
    strings: list[bytes | None] = [None] * count
    pos = 0
    while pos + 3 <= len(blob):
        (sid,) = struct.unpack_from(">H", blob, pos)
        end = blob.find(b"\0", pos + 2)
        if end < 0:
            raise SlotError(f"string {sid} has no NUL")
        if sid >= count or strings[sid] is not None:
            raise SlotError(f"string id {sid} out of range or repeated")
        strings[sid] = blob[pos + 2:end]
        pos = end + 1
    missing = [i for i, s in enumerate(strings) if s is None]
    if missing:
        raise SlotError(f"{len(missing)} string ids missing, the first {missing[0]}")
    return Lng(target_id=data[2], flags=data[3], strings=[s for s in strings if s is not None])


def parse_info(text: str) -> Build:
    """The language lines of a rockbox-info.txt"""
    fields = dict(line.split(":", 1) for line in text.splitlines() if ":" in line)
    try:
        ids = int(fields["Language IDs"].strip(), 16)
        offset, size, base = (int(v, 16) for v in fields["Language slot"].strip().split(","))
    except (KeyError, ValueError) as e:
        raise SlotError("no Language IDs / Language slot lines: not a "
                        "HAVE_FLASH_LANGUAGE build") from e
    return Build(ids=ids, offset=offset, size=size, base=base)


def compile_slot(lng: Lng, name: str, build: Build) -> bytes:
    """The slot's bytes, [0, length): pad with 0xFF to the slot's size to write it"""
    raw = name.encode()
    if not raw or len(raw) > NAME_MAX or b"\0" in raw:
        raise SlotError(f"name {name!r}: 1 to {NAME_MAX} bytes, no NUL")
    count = len(lng.strings)
    table_end = HEADER.size + 4 * count
    addrs, blob = [], bytearray()
    for s in lng.strings:
        addrs.append(build.base + table_end + len(blob))
        blob += s + b"\0"
    length = table_end + len(blob)
    if length > build.size:
        raise SlotError(f"{name}: {length} bytes, the slot holds {build.size}")
    header = HEADER.pack(MAGIC, FORMAT, lng.flags, 0, build.ids, count, 0,
                         length, 0, build.base, raw)
    image = bytearray(header + struct.pack(f"<{count}I", *addrs) + blob)
    struct.pack_into("<I", image, CRC_AT, zlib.crc32(image))
    return bytes(image)


def compile_file(lng_path: Path, info_path: Path) -> tuple[bytes, Build]:
    """A slot from a .lng and its build's rockbox-info.txt, named after the .lng"""
    build = parse_info(info_path.read_text())
    return compile_slot(parse_lng(lng_path.read_bytes()), lng_path.stem, build), build
