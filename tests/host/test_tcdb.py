import tempfile
import unittest
from collections.abc import Sequence
from pathlib import Path

from auto_rockbox import tcdb


def tag_file(strings: list[str]) -> tuple[bytes, list[int]]:
    """A tag file of STRINGS in that order, and each one's seek"""
    body, seeks = b"", []
    for s in strings:
        data = s.encode() + b"\0"
        data += b"X" * (-(len(data) + tcdb.TAGFILE.size) % 8)
        seeks.append(tcdb.HEADER.size + len(body))
        body += tcdb.TAGFILE.pack(len(data), -1) + data
    return tcdb.HEADER.pack(tcdb.MAGIC, len(body), len(strings)) + body, seeks


def write_db(d: Path, tracks: Sequence[dict[int, str]], order=sorted) -> None:
    """A database of TRACKS (each sorted tag's string), its tag files in
    ORDER (of the distinct strings; title: each track's own)"""
    seek = [[0] * tcdb.TAG_COUNT for _ in tracks]
    for t in tcdb.SORTED:
        strings = [tr[t] for tr in tracks]
        if t in tcdb.UNIQUE:
            strings = list(dict.fromkeys(strings))
        strings = order(strings, key=tcdb.sort_key)
        data, seeks = tag_file(strings)
        (d / f"database_{t}.tcd").write_bytes(data)
        used: set[int] = set()
        for i, tr in enumerate(tracks):
            k = next(k for k, s in enumerate(strings)
                     if s == tr[t] and (t in tcdb.UNIQUE or k not in used))
            used.add(k)
            seek[i][t] = seeks[k]
    master = tcdb.MASTER.pack(tcdb.MAGIC, 0, len(tracks), 0, 1, 0)
    master += b"".join(tcdb.INDEX.pack(*s, 0) for s in seek)
    (d / "database_idx.tcd").write_bytes(master)


def track(n: int, artist: str) -> dict[int, str]:
    return {t: f"{tcdb.TAGS[t]} {n}" for t in tcdb.SORTED} | {0: artist, 12: artist}


TRACKS = (track(2, "beta"), track(1, "Alpha"), track(3, "beta"), track(4, tcdb.UNTAGGED))


class TestCheck(unittest.TestCase):
    tracks = TRACKS

    def check(self, order=sorted, temp=None):
        with tempfile.TemporaryDirectory() as d:
            write_db(Path(d), self.tracks, order)
            return tcdb.check(tcdb.read_db(Path(d)), temp)

    def test_good(self):
        self.assertEqual(self.check(temp=list(self.tracks)), [])

    def test_out_of_order(self):
        bad = self.check(order=lambda s, key: sorted(s, key=key, reverse=True))
        self.assertIn("artist: tag file not in order", bad)

    def test_twice(self):
        bad = self.check(order=lambda s, key: sorted(s + s[:1], key=key))
        self.assertIn("artist: a string twice in a unique tag", bad)

    def test_against_scan(self):
        scanned = [dict(tr) for tr in self.tracks]
        scanned[2][3] = "another title"
        bad = self.check(temp=scanned)
        self.assertTrue(any(b.startswith("entry 2: title") for b in bad), bad)

    def test_untagged_first(self):
        self.assertLess(tcdb.sort_key(tcdb.UNTAGGED), tcdb.sort_key("!"))
        self.assertEqual(tcdb.sort_key("ABC"), tcdb.sort_key("abc"))
