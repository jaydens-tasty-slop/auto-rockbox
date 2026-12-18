"""The YP3 family's board flag: the model an installer (rockslop) wrote at
flash 0x1FB000, outside every image. Rockbox takes it before its own board
detection (lcd-yp3.c, board_flag()). 0x24 bytes, little-endian: "RSLPFLAG",
u16 version, u8 how the model was chosen, u8 0, u32 the partition table's
FIRM length when it was written, the board id (16 bytes ASCII, NUL-padded),
then the CRC-32 of the 0x20 bytes before it. The rest of the sector is
erased; an erased sector is no flag.

Dev runs keep the player's flag sector (dev images are spliced with it), so
a flag set for a test outlives the runs that test it; a whole flash image
writes it like everything else."""

from __future__ import annotations

import struct
import zlib
from dataclasses import dataclass

from .rom import DeviceError, Rom, Status

BOARD_FLAG = 0x1FB000       # its sector
FIRM_ENTRY = 0xD010         # the partition table's FIRM entry: "FIRM", 0xE000, length
SECTOR = 4096
MAGIC = b"RSLPFLAG"
VERSION = 1
SIZE = 0x24
IDS = ("yp3", "yp3-s", "yp3-a", "yp3-v")    # the models the one YP3 image runs
HOW = {1: "known stock build", 2: "key test, confirmed", 3: "GUI pick without a test",
       4: "named on the CLI"}          # Rockbox only logs it
_BODY = struct.Struct("<8sHBBI16s")


@dataclass(frozen=True)
class Flag:
    version: int
    how: int
    firm_length: int
    board: str
    crc_ok: bool

    def describe(self, table_length: int | None = None) -> str:
        how = HOW.get(self.how, f"how {self.how}")
        s = (f"{self.board} ({how}), version {self.version}, "
             f"FIRM length {self.firm_length:#x}")
        if not self.crc_ok:
            s += ", BAD CRC"
        if table_length is not None and table_length != self.firm_length:
            s += f", the table now holds {table_length:#x}: ignored"
        if self.board not in IDS:
            s += ", an id the YP3 image doesn't run: ignored"
        return s


def record(board: str, firm_length: int, how: int = 4, version: int = VERSION,
           bad_crc: bool = False) -> bytes:
    """The flag's 0x24 bytes (BAD_CRC: a wrong CRC, for tests)"""
    raw = board.encode("ascii")
    if len(raw) > 16:
        raise ValueError(f"{board}: a board id has at most 16 characters")
    body = _BODY.pack(MAGIC, version, how, 0, firm_length, raw)
    return body + struct.pack("<I", zlib.crc32(body) ^ (0xFFFFFFFF if bad_crc else 0))


def sector(rec: bytes | None) -> bytes:
    """The flag sector holding REC; None: erased (no flag)"""
    rec = rec or b""
    return rec + b"\xff" * (SECTOR - len(rec))


def table_firm_length(rom: Rom) -> int:
    """The FIRM length the flag must match (the partition table's FIRM entry,
    as lcd-yp3.c reads it); 0 without that entry"""
    at = FIRM_ENTRY % 64
    tag, start, length = struct.unpack(
        "<4sII", rom.read_flash(FIRM_ENTRY - at, 64)[at:at + 12])
    return length if tag == b"FIRM" and start == 0xE000 else 0


def write(rom: Rom, data: bytes) -> bytes:
    """DATA (a whole sector) into the flag sector; what was there before"""
    before = rom.read_flash(BOARD_FLAG, SECTOR)
    st = rom.write_sector(BOARD_FLAG, data)
    if st not in (Status.OK, Status.UNCHANGED):
        raise DeviceError(f"board flag sector: status {st}")
    return before


def parse(data: bytes) -> Flag | None:
    """The flag in DATA (the sector's start), or None if there is none"""
    if len(data) < SIZE or data[:8] != MAGIC:
        return None
    _, version, how, _, firm_length, raw = _BODY.unpack(data[:0x20])
    (crc,) = struct.unpack("<I", data[0x20:SIZE])
    return Flag(version, how, firm_length, raw.rstrip(b"\0").decode("ascii", "replace"),
                crc == zlib.crc32(data[:0x20]))
