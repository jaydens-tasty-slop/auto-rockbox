"""The card check on FAT images (fsck.fat, as with the uaccess rule): a clean
one, a damaged one's report, and a repair."""

from __future__ import annotations

import shutil
import struct
import subprocess
import tempfile
import unittest
from pathlib import Path

from auto_rockbox import card


def fat_image(path: Path, damaged: bool) -> None:
    """A 1 MiB FAT12 image; DAMAGED: its second FAT differs from the first"""
    path.unlink(missing_ok=True)        # mkfs.fat -C makes a new file only
    subprocess.run(["mkfs.fat", "-C", str(path), "1024"], check=True, capture_output=True)
    if damaged:
        b = bytearray(path.read_bytes())
        bps, _, reserved = struct.unpack_from("<HBH", b, 11)
        fat_sectors = struct.unpack_from("<H", b, 22)[0]
        b[(reserved + fat_sectors) * bps + 10] = 0xFF
        path.write_bytes(b)


class TestReleaseSettings(unittest.TestCase):
    """A dev build's leftovers (the shell's usb= saved as "usb mode: charge")
    leave the card's settings before a release boot; nothing else does"""

    def test_drop_cfg_lines(self) -> None:
        text = "# usb mode: charge\r\nvolume: -20\r\n Usb Mode : charge\r\nusb mode\r\n"
        kept, dropped = card.drop_cfg_lines(text, card.DEV_SETTINGS)
        assert kept == "# usb mode: charge\r\nvolume: -20\r\nusb mode\r\n"
        assert dropped == [" Usb Mode : charge"]

    def test_release_settings(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            assert card.release_settings(root) == []    # no /.rockbox: nothing to do
            rb = root / ".rockbox"
            rb.mkdir()
            (rb / "config.cfg").write_text("volume: -20\nusb mode: charge\nshow icons: on\n")
            (rb / "config.cfg.new").write_text("usb mode: charge\n")
            assert card.release_settings(root) == ["config.cfg: usb mode: charge",
                                                   "config.cfg.new: usb mode: charge"]
            assert (rb / "config.cfg").read_text() == "volume: -20\nshow icons: on\n"
            assert (rb / "config.cfg.new").read_text() == ""
            assert card.release_settings(root) == []


@unittest.skipUnless(shutil.which("mkfs.fat") and shutil.which("fsck.fat"), "dosfstools")
class TestCheck(unittest.TestCase):
    def test_clean_damaged_repaired(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            img = Path(d) / "card.img"
            fat_image(img, damaged=False)
            assert card.check(img).describe() == "fsck: clean"
            fat_image(img, damaged=True)
            c = card.check(img)
            assert not c.clean and "FATs differ" in c.report
            assert "FATs differ" in c.describe()
            c = card.check(img, repair=True)
            assert c.clean and "FATs differ" in c.repaired
            assert card.check(img).describe() == "fsck: clean"


if __name__ == "__main__":
    unittest.main()
