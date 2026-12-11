"""The FNB58 meter's packet format and the logger's arithmetic, without a meter."""

from __future__ import annotations

import csv
import io
import unittest
from collections.abc import Iterator

from auto_rockbox import fnb58
from auto_rockbox.fnb58 import MeterError, Sample


def packet(samples: list[tuple[float, float]], kind: int = fnb58.DATA) -> bytes:
    """A data packet of 4 (volts, amps) samples, D+ 0.6 V, D- 0.5 V, 25.3 C"""
    body = bytearray([kind])
    for v, a in samples:
        body += round(v * 1e5).to_bytes(4, "little") + round(a * 1e5).to_bytes(4, "little")
        body += (600).to_bytes(2, "little") + (500).to_bytes(2, "little") + b"\x01"
        body += (253).to_bytes(2, "little")
    body += b"\x00"                                 # byte 62, of unknown meaning
    return b"\xaa" + bytes(body) + bytes([fnb58.crc8(bytes(body))])


def rows_of(out: io.StringIO) -> list[dict[str, str]]:
    return list(csv.DictReader(io.StringIO(out.getvalue())))


class PacketTest(unittest.TestCase):
    def test_crc_check_value(self) -> None:
        self.assertEqual(fnb58.crc8(b"123456789"), 0x4B)

    def test_requests_match_the_known_packets(self) -> None:
        for code, last in ((0x81, 0x8E), (0x82, 0x96), (0x83, 0x9E)):
            self.assertEqual(fnb58.request(code), bytes([0xAA, code]) + bytes(61) + bytes([last]))

    def test_decode_a_data_packet(self) -> None:
        got = fnb58.decode(packet([(5.0, 0.1), (5.01, 0.2), (4.99, 0.0), (5.12345, 1.5)]))
        assert got is not None
        self.assertEqual(len(got), 4)
        self.assertEqual(got[0], Sample(5.0, 0.1, 0.6, 0.5, 25.3))
        self.assertAlmostEqual(got[3].volts, 5.12345)
        self.assertAlmostEqual(got[3].amps, 1.5)

    def test_other_packets_are_skipped_and_bad_crc_refused(self) -> None:
        self.assertIsNone(fnb58.decode(packet([(5.0, 0.1)] * 4, kind=0x03)))
        bad = bytearray(packet([(5.0, 0.1)] * 4))
        bad[10] ^= 1
        with self.assertRaisesRegex(MeterError, "CRC"):
            fnb58.decode(bytes(bad))


class RecordTest(unittest.TestCase):
    def test_rows_and_totals(self) -> None:
        # 2 s at 5 V: 100 mA for the first second, 300 mA for the second
        samples = [Sample(5.0, 0.1, 0, 0, 25)] * 100 + [Sample(5.0, 0.3, 0, 0, 25)] * 100
        out = io.StringIO()
        s = fnb58.record(iter(samples), out, clock=iter([0.0, 2.5]).__next__)
        rows = rows_of(out)
        self.assertEqual([float(r["ma"]) for r in rows], [100.0, 300.0])
        self.assertAlmostEqual(float(rows[1]["mw"]), 1500)
        self.assertEqual((s.samples, s.meter_s, s.host_s), (200, 2.0, 2.5))
        self.assertAlmostEqual(s.mean_ma, 200)
        self.assertAlmostEqual(s.mah, 200 * 2 / 3600, places=4)
        self.assertAlmostEqual(s.mwh, 1000 * 2 / 3600, places=3)
        self.assertEqual(s.stopped, "end of stream")

    def test_stops_after_seconds_and_keeps_a_partial_row(self) -> None:
        out = io.StringIO()
        s = fnb58.record(iter([Sample(5.0, 0.1, 0, 0, 25)] * 500), out, every_s=2.0, seconds=3)
        self.assertEqual((s.samples, s.stopped), (300, "3 s logged"))
        self.assertEqual([r["t_s"] for r in rows_of(out)], ["2.00", "3.00"])

    def test_stops_at_the_stop_time(self) -> None:
        ticks = iter(range(100))        # the clock: read at start, then a second of samples
        s = fnb58.record(iter([Sample(5.0, 0.1, 0, 0, 25)] * 1000), io.StringIO(),
                         stop_at=3, clock=lambda: float(next(ticks)))
        self.assertEqual((s.samples, s.stopped), (300, "stop time reached"))

    def test_ends_cleanly_when_the_meter_goes_away(self) -> None:
        def unplugged() -> Iterator[Sample]:
            yield from [Sample(5.0, 0.1, 0, 0, 25)] * 150
            raise MeterError("the FNB58 sent nothing for 5000 ms")

        out = io.StringIO()
        s = fnb58.record(unplugged(), out)
        self.assertEqual(s.samples, 150)
        self.assertIn("sent nothing", s.stopped)
        self.assertEqual(len(rows_of(out)), 2)

    def test_raw_rows(self) -> None:
        out = io.StringIO()
        fnb58.record(iter([Sample(5.0, 0.1, 0.6, 0.5, 25.3)] * 3), out, raw=True)
        rows = rows_of(out)
        self.assertEqual(len(rows), 3)
        self.assertEqual(rows[2], {"t_s": "0.03", "volts": "5.00000", "ma": "100.00",
                                   "dp_v": "0.600", "dn_v": "0.500", "temp_c": "25.3"})


class ReopenTest(unittest.TestCase):
    class Flaky(fnb58.Meter):
        """Streams 2 samples, loses the meter, comes back for 2 more, then is
        lost for good"""

        def __init__(self, reopen_s: float) -> None:
            super().__init__(reopen_s=reopen_s)
            self.runs = [2, 2]
            self.opened = 0

        def _open(self, wait_s: float) -> None:
            self.opened += 1

        def _reenumerated(self, lost: tuple[int, int], wait_s: float) -> bool:
            return self.opened == 0         # back once, then it stays frozen

        def _stream(self) -> Iterator[Sample]:
            yield from [Sample(5.0, 0.1, 0, 0, 25)] * self.runs.pop(0)
            raise MeterError("the FNB58 sent nothing for 5000 ms")

    def test_a_lost_meter_is_reopened(self) -> None:
        m = self.Flaky(reopen_s=60)
        out = io.StringIO()
        s = fnb58.record(m.samples(), out)
        self.assertEqual((s.samples, m.reopens, m.opened), (4, 1, 1))
        self.assertIn("without re-enumerating", s.stopped)

    def test_reopens_are_capped(self) -> None:
        class Bouncy(self.Flaky):
            def _reenumerated(self, lost: tuple[int, int], wait_s: float) -> bool:
                return True

        m = Bouncy(reopen_s=60)
        m.runs = [1] * 10
        s = fnb58.record(m.samples(), io.StringIO())
        self.assertEqual((s.samples, m.reopens), (fnb58.MAX_REOPENS + 1, fnb58.MAX_REOPENS))
        self.assertIn("sent nothing", s.stopped)

    def test_without_reopen_a_loss_ends_the_stream(self) -> None:
        s = fnb58.record(self.Flaky(reopen_s=0).samples(), io.StringIO())
        self.assertEqual(s.samples, 2)
        self.assertIn("sent nothing", s.stopped)
