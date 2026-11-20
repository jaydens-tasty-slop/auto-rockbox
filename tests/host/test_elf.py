"""elf.Elf on a one-segment ELF built here."""

from __future__ import annotations

import struct
import tempfile
from pathlib import Path

from auto_rockbox.elf import Elf


def one_segment(vaddr: int, data: bytes) -> bytes:
    """An ARM ELF32 with one PT_LOAD of DATA at VADDR and no sections"""
    ident = b"\x7fELF" + bytes([1, 1, 1]) + bytes(9)
    header = struct.pack("<HHIIIIIHHHHHH", 2, 40, 1, 0, 52, 0, 0, 52, 32, 1, 40, 0, 0)
    phdr = struct.pack("<8I", 1, 84, vaddr, vaddr, len(data), len(data), 6, 4)
    return ident + header + phdr + data


def test_word() -> None:
    """A loaded word by its address (a variable's initial value); none
    outside the segment's bytes"""
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "x.elf"
        path.write_bytes(one_segment(0x18002810, bytes(12) + (90).to_bytes(4, "little")))
        elf = Elf(path)
        assert elf.word(0x1800281c) == 90
        for addr in (0x1800280c, 0x1800281d):
            try:
                elf.word(addr)
            except KeyError:
                continue
            raise AssertionError(f"a word at {addr:#x}")
