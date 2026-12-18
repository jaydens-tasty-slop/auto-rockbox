"""Language slots: compiling a .lng into the flash slot format v1."""

from __future__ import annotations

import hashlib
import struct
import unittest
import zlib

from auto_rockbox import langslot

BUILD = langslot.Build(ids=0x3BB8F967, offset=0x3E0000, size=0x10000, base=0xFE0000)
INFO = ("Target: yp4\nLanguage IDs: 0x3bb8f967\n"
        "Language slot: 0x3e0000,0x10000,0xfe0000\n")


def lng(strings: list[bytes], flags: int = 0, order: list[int] | None = None) -> bytes:
    """A .lng as genlang writes it: header, one subheader, id + string entries"""
    body = b"".join(struct.pack(">H", i) + strings[i] + b"\0"
                    for i in (order if order is not None else range(len(strings))))
    head = bytes([0x1A, 0x06, 0x42, flags]) + struct.pack(">HHH", len(strings), len(body), 10)
    return head + body


class LangSlot(unittest.TestCase):
    def test_layout(self) -> None:
        strings = [b"Ja", b"Nein", "Übersicht".encode()]
        image = langslot.compile_slot(langslot.parse_lng(lng(strings, flags=1)), "deutsch", BUILD)
        (magic, fmt, flags, _, ids, count, _, length, crc, base,
         name) = langslot.HEADER.unpack_from(image)
        self.assertEqual((magic, fmt, flags, ids, count, base),
                         (b"RBLS", 1, 1, BUILD.ids, 3, BUILD.base))
        self.assertEqual(name.rstrip(b"\0"), b"deutsch")
        self.assertEqual(length, len(image))
        zeroed = bytearray(image)
        zeroed[langslot.CRC_AT:langslot.CRC_AT + 4] = bytes(4)
        self.assertEqual(crc, zlib.crc32(zeroed))
        for i, s in enumerate(strings):
            (addr,) = struct.unpack_from("<I", image, 64 + 4 * i)
            off = addr - BUILD.base
            self.assertEqual(image[off:image.index(b"\0", off)], s)
        self.assertEqual(image[-1], 0)

    def test_ids_in_any_order(self) -> None:
        strings = [b"a", b"b", b"c"]
        shuffled = langslot.parse_lng(lng(strings, order=[2, 0, 1]))
        self.assertEqual(shuffled.strings, strings)

    def test_stable(self) -> None:
        image = langslot.compile_slot(langslot.parse_lng(lng([b"x", b"yy"])), "t", BUILD)
        self.assertEqual(hashlib.sha256(image).hexdigest(),
                         hashlib.sha256(langslot.compile_slot(
                             langslot.parse_lng(lng([b"x", b"yy"])), "t", BUILD)).hexdigest())

    def test_refuses(self) -> None:
        with self.assertRaises(langslot.SlotError):       # an id missing
            langslot.parse_lng(lng([b"a", b"b"], order=[0])[:4] + struct.pack(">HHH", 2, 4, 10)
                               + b"\0\0a\0")
        with self.assertRaises(langslot.SlotError):       # too big for the slot
            langslot.compile_slot(langslot.Lng(0, 0, [b"x" * 0x10000]), "big", BUILD)
        with self.assertRaises(langslot.SlotError):       # a name that doesn't fit
            langslot.compile_slot(langslot.Lng(0, 0, [b"x"]), "n" * 36, BUILD)
        with self.assertRaises(langslot.SlotError):       # not a flash-language build
            langslot.parse_info("Target: yp3\n")

    def test_info(self) -> None:
        self.assertEqual(langslot.parse_info(INFO), BUILD)
