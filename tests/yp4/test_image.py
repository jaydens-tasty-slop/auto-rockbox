"""The YP4 image's pure parts (targets/yp4/image.py): where the XIP codecs
go. No device is touched.

    .venv/bin/python -m tests yp4
"""

from __future__ import annotations

import struct
import tempfile
from pathlib import Path

from auto_rockbox.targets.yp4 import image
from auto_rockbox.targets.yp4.rom import SECTOR
from tests import Skip

PORT = Path(__file__).resolve().parents[3]          # rockbox-yp3, if auto-rockbox sits in it
ELF = PORT / "build/yp4/rockbox.elf"
WRITABLE = (0x10000, 0x3FC000)  # what a run may write on any SL6806 board (FIRM up to PSMP)
DIR_MAGIC = 0x44435850          # CODEC_XIP_DIR_MAGIC (rockbox codecs.h)
DIR_SIZE = 0x100                # CODEC_XIP_DIR_SIZE


def test_codec_area_layout() -> None:
    start, end = image.XIP_CODEC_AREA, image.XIP_CODEC_AREA + image.XIP_CODEC_AREA_SIZE
    assert start >= image.DEV_CONFIG + SECTOR and end <= WRITABLE[1]
    assert start % SECTOR == 0 and end % SECTOR == 0


def test_codec_area() -> None:
    with tempfile.TemporaryDirectory() as d:
        build = Path(d)
        # no codecs.flash: only the directory's sector, erased
        at, data = image.codec_area(build, False)
        assert at == image.XIP_CODEC_AREA + image.XIP_CODEC_AREA_SIZE - SECTOR
        assert data == b"\xff" * SECTOR
        # unless the build runs its codecs from flash
        try:
            image.codec_area(build, True)
        except image.ImageError:
            pass
        else:
            raise AssertionError("an XIP build ran without its codecs.flash")
        f = build / image.XIP_CODECS
        f.parent.mkdir(parents=True)
        f.write_bytes(bytes(range(256)) * (image.XIP_CODEC_AREA_SIZE // 256))
        assert image.codec_area(build, True) == (image.XIP_CODEC_AREA, f.read_bytes())
        f.write_bytes(b"\xff" * 0x70000)    # the YP3's area: refused
        try:
            image.codec_area(build, True)
        except image.ImageError:
            pass
        else:
            raise AssertionError("a codecs.flash of another size was taken")


def test_dev_image_of_build() -> None:
    if not ELF.exists():
        raise Skip(f"no {ELF}")
    img = image.dev_image(ELF, {"return": "60"})
    assert WRITABLE[0] <= img.firm_at and img.firm_at + len(img.firm) <= image.DEV_CONFIG
    assert WRITABLE[0] <= img.codecs_at and img.codecs_at + len(img.codecs) <= WRITABLE[1]
    if img.codecs_at == image.XIP_CODEC_AREA:
        magic, count = struct.unpack_from("<II", img.codecs, len(img.codecs) - DIR_SIZE)
        assert magic == DIR_MAGIC and count > 0, (hex(magic), count)
