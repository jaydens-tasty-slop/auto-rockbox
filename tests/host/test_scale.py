import json
import tempfile
import unittest
from pathlib import Path

from auto_rockbox import scale
from auto_rockbox.suites import scale_torture


def tag_text(data: bytes) -> dict[str, str]:
    """The text frames of an ID3v2.3 tag at the start of DATA"""
    assert data[:5] == b"ID3\x03\x00"
    s = data[6:10]
    end = 10 + ((s[0] << 21) | (s[1] << 14) | (s[2] << 7) | s[3])
    out, p = {}, 10
    while p < end:
        fid, n = data[p:p + 4].decode(), int.from_bytes(data[p + 4:p + 8], "big")
        out[fid] = data[p + 11:p + 10 + n].decode("latin-1")
        p += 10 + n
    return out


class TestScale(unittest.TestCase):
    def test_set(self):
        with tempfile.TemporaryDirectory() as d:
            out = Path(d)
            m = scale.scale(out, tracks=50, folders=(3, 5), audio=b"\xff\xf3frames",
                            echo=lambda _: None)
            self.assertEqual((m["tracks"], m["albums"], m["artists"]), (50, 5, 2))
            files = sorted((out / "scale/library").rglob("*.mp3"))
            self.assertEqual(len(files), 50)
            tags = [tag_text(f.read_bytes()) for f in files]
            self.assertEqual(len({t["TIT2"] for t in tags}), 50)
            for f, t in zip(files, tags, strict=True):
                self.assertTrue(f.read_bytes().endswith(b"\xff\xf3frames"))
                self.assertEqual(f.parent.name, t["TALB"])
                self.assertEqual(f.parent.parent.name, t["TPE1"])
            for count in (3, 5):
                folder = out / f"scale/folders/{count:04d}"
                self.assertEqual(len(list(folder.iterdir())), count)
                self.assertTrue((folder / "database.ignore").is_file())
            self.assertEqual(json.loads((out / "scale/manifest.json").read_text()), m)


if __name__ == "__main__":
    unittest.main()


class TestScaleMessages(unittest.TestCase):
    """The scale scenarios' patterns against the firmware's message formats"""

    def test_db_full(self):
        m = scale_torture.DB_FULL.search("Database full: 2181 of 9500 tracks")
        assert m and (m[1], m[2]) == ("2181", "9500")

    def test_rfa_scan_end(self):
        for text in ("Done: 998 folders", "Scan stopped: 12 folders",
                     "998 folders, 3 not scanned (too deep)",
                     "Could not write the folder list (card full?): 40 folders kept"):
            assert scale_torture.RFA_SCAN_END.match(text), text
        assert not scale_torture.RFA_SCAN_END.match("Scanning...")
        assert scale_torture.RFA_TOO_MANY.match("Too many folders: 998 (room for 640)")

    def test_db_status(self):
        line = "db init 1 ready 1 delayed 0 commit_step 0 progress 0 processed 0 total 0"
        m = scale_torture.DB_STATUS.search(line)
        assert m and (m[2], m[3]) == ("1", "0")
