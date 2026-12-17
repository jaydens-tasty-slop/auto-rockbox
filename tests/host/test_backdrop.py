"""The backdrop scenario's image and its reading of the framebuffer."""

from __future__ import annotations

import io
import unittest

from PIL import Image

from auto_rockbox.suites.rockbox_torture import BDROP_RGB, backdrop_share, bdrop_bmp
from auto_rockbox.target import Lcd


def as_rgb565(rgb: tuple[int, int, int]) -> tuple[int, int, int]:
    """RGB through RGB565 and back, as the framebuffer's screenshot reads it"""
    r, g, b = rgb[0] >> 3, rgb[1] >> 2, rgb[2] >> 3
    return (r << 3 | r >> 2, g << 2 | g >> 4, b << 3 | b >> 2)


class TestBackdrop(unittest.TestCase):
    def test_bmp_is_the_screen(self) -> None:
        im = Image.open(io.BytesIO(bdrop_bmp(Lcd(240, 296))))
        assert im.format == "BMP" and im.size == (240, 296)
        assert im.convert("RGB").getpixel((5, 5)) == BDROP_RGB

    def test_share_through_rgb565(self) -> None:
        im = Image.new("RGB", (240, 296), (0, 0, 0))
        im.paste(Image.new("RGB", (240, 74), as_rgb565(BDROP_RGB)), (0, 0))
        assert backdrop_share(im) == 0.25
        assert backdrop_share(Image.new("RGB", (240, 296), (255, 255, 255))) == 0


if __name__ == "__main__":
    unittest.main()
