"""The albumart scenario's skin, covers and its reading of the cover box."""

from __future__ import annotations

import io
import unittest

from PIL import Image

from auto_rockbox.suites.rockbox_torture import (
    AA_FOLDER_RGB,
    AA_HEAP_TRACKS,
    AA_SHOWN,
    aa_box,
    aa_heap_media,
    aa_jpeg,
    aa_share,
    aa_wps,
    id3_cover,
)
from auto_rockbox.target import Lcd

from .test_backdrop import as_rgb565


class TestAlbumArt(unittest.TestCase):
    def test_box_in_the_skin(self) -> None:
        lcd = Lcd(240, 296)
        assert aa_box(lcd) == (60, 29, 120)
        assert "%V(60,29,120,120,-)\n%Cl(0,0,120,120,c,c)\n%Cd\n" in aa_wps(lcd)
        x, y, side = aa_box(Lcd(128, 160))
        assert x + side <= 128 and y + side <= 160

    def test_id3_cover(self) -> None:
        jpeg = aa_jpeg((10, 20, 30), 64)
        tag = id3_cover(jpeg, "t")
        assert tag[:6] == b"ID3\x03\x00\x00"
        size = sum(b << s for b, s in zip(tag[6:10], (21, 14, 7, 0), strict=True))
        assert size == len(tag) - 10 and all(b < 0x80 for b in tag[6:10])
        assert tag.endswith(jpeg) and b"APIC" in tag and b"image/jpeg\0\x03\0" in tag

    def test_share_of_the_box(self) -> None:
        lcd = Lcd(240, 296)
        x, y, side = aa_box(lcd)
        im = Image.new("RGB", (240, 296), (0, 0, 0))
        im.paste(Image.open(io.BytesIO(aa_jpeg(as_rgb565(AA_FOLDER_RGB), side))), (x, y))
        assert aa_share(im, lcd, AA_FOLDER_RGB) >= AA_SHOWN
        assert aa_share(Image.new("RGB", (240, 296), (0, 0, 0)), lcd, AA_FOLDER_RGB) == 0

    def test_heap_media(self) -> None:
        files = aa_heap_media()
        assert set(files) == {"cover.jpg", *(name for name, _, _ in AA_HEAP_TRACKS)}
        mp3, ogg = files["mp3_192.mp3"], files["vorbis_q5.ogg"]
        assert mp3[:3] == b"ID3" and b"APIC" in mp3[:2000]
        assert ogg[:4] == b"OggS" and b"APIC" not in ogg
        assert Image.open(io.BytesIO(files["cover.jpg"])).size == (500, 500)


if __name__ == "__main__":
    unittest.main()
