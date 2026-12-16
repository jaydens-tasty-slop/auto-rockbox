"""File integrity in bt-peer oppsend: counter-pattern files, the runs of
wrong bytes a damaged copy has and where they came from, and controller A's
ACL to the stack in pieces as the YP3's driver gives them (512 and the
rest), or cut at random."""

from __future__ import annotations

import hashlib
import importlib.util
import random
import struct
import tempfile
from pathlib import Path

from auto_rockbox.btpeer.obex import SUCCESS, Sent, damage, make_file, pattern_bytes
from auto_rockbox.btpeer.oppair import judge
from auto_rockbox.btpeer.options import OppAirOptions
from tests import Skip

FRAME = 666                     # an RFCOMM frame's payload


def test_pattern_words_hold_their_offsets() -> None:
    data = pattern_bytes(4099)
    assert len(data) == 4099
    assert struct.unpack_from("<I", data, 0)[0] == 0
    assert struct.unpack_from("<I", data, 4092)[0] == 4092
    assert data[4096:] == (4096).to_bytes(4, "little")[:3]
    with tempfile.TemporaryDirectory() as tmp:
        path = make_file(Path(tmp), 1000, pattern=True)
        assert path.name == "pattern-1000.bin" and path.read_bytes() == pattern_bytes(1000)
        assert make_file(Path(tmp), 1000).name == "random-1000.bin"


def test_a_stale_run_is_found_with_its_source() -> None:
    """A copy with 64 bytes of the frame before (the YP3 soak's damage)"""
    good = pattern_bytes(200_000)
    bad = bytearray(good)
    at = 0x130C1 + 60
    bad[at:at + 64] = good[at - FRAME:at - FRAME + 64]
    runs = damage(good, bytes(bad))
    assert len(runs) == 1
    start, end = runs[0].split(" ")[0].split("..")
    assert at <= int(start, 16) and int(end, 16) <= at + 63
    assert f"({-FRAME:+d})" in runs[0]


def test_damage_also_in_random_files_and_lengths() -> None:
    good = random.Random(1).randbytes(50_000)
    bad = bytearray(good)
    bad[1000:1010] = bytes(10)
    runs = damage(good, bytes(bad[:-5]))
    assert runs[0].startswith("0x3e8..0x3f1 (10 B) not found in the file")
    assert runs[-1] == "49995 bytes, not 50000"
    assert damage(good, good) == []


def test_read_back_names_the_damage() -> None:
    good = pattern_bytes(10_000)
    with tempfile.TemporaryDirectory() as tmp:
        src, downloads = Path(tmp) / "src.bin", Path(tmp) / "Downloads"
        downloads.mkdir()
        src.write_bytes(good)
        bad = bytearray(good)
        bad[5000:5032] = good[5000 - FRAME:5032 - FRAME]
        (downloads / "src.bin").write_bytes(bad)
        f = Sent(src, "src.bin", len(good), hashlib.sha256(good).hexdigest(), code=SUCCESS)
        opts = OppAirOptions(out=Path(tmp), player="00:00:00:00:00:00")
        reasons = judge(opts, [f], downloads)
        assert len(reasons) == 1 and f"({-FRAME:+d})" in reasons[0], reasons
        assert (downloads / "src.bin").exists()      # kept to look at


def _pieces(n: int, frag: int, fuzz: random.Random | None = None) -> list[int]:
    if importlib.util.find_spec("bumble") is None:
        raise Skip("Bumble is not installed (uv sync --extra bt)")
    from auto_rockbox.btpeer.controller import rx_pieces  # noqa: PLC0415
    return rx_pieces(n, frag, fuzz)


def test_acl_to_the_stack_in_yp3_pieces() -> None:
    assert _pieces(675, 512) == [512, 163]
    assert _pieces(512, 512) == [512]
    assert _pieces(1100, 512) == [512, 512, 76]
    assert _pieces(40, 1021) == [40]


def test_fuzzed_pieces_keep_the_l2cap_header_whole() -> None:
    fuzz = random.Random(7)
    seen = set()
    for _ in range(2000):
        n = fuzz.randrange(5, 1100)
        p = _pieces(n, 512, fuzz)
        assert sum(p) == n and p[0] >= 4 and all(0 < k <= 512 for k in p), p
        seen.add(len(p))
    assert {1, 2, 3, 4} <= seen
