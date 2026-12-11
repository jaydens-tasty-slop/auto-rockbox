"""`arb ports`' lines (auto_rockbox.ports) from a made-up bench: what each
device is, the pins and the meter on it, and pins with nothing there. Lock
files go to a temporary directory: the bench's real meter lease is left
alone."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from auto_rockbox import ports
from auto_rockbox.targets.ts17 import Ts17
from auto_rockbox.targets.yp3 import Yp3
from auto_rockbox.usbport import Meter, UsbDevice
from auto_rockbox.workspace import Workspace


def dev(name: str, ids: str, product: str = "", serial: str = "", *,
        classes: tuple[str, ...] = ("ff",), ttys: tuple[str, ...] = (),
        disks: tuple[tuple[str, str], ...] = (), hub: bool = False) -> UsbDevice:
    return UsbDevice(name, ids, product, serial, hub, frozenset(classes), ttys, disks)


DEVICES = [
    dev("5-3", "05e3:0610", "USB2.1 Hub", classes=("09",), hub=True),
    dev("5-3.1", "301a:2800", "USB Boot", "20201111000001"),
    dev("5-3.2", "301a:2800", "USB Boot", "20220320000001"),
    dev("5-3.3", "1209:0001", "Rockbox media player", classes=("02", "0a"),
        ttys=("/dev/ttyACM0",)),
    dev("5-3.10", "1209:0002", "Rockbox media player", classes=("08",),
        disks=(("/dev/sdb", ""), ("/dev/sdb1", "BBE0-E65F"))),
    dev("1-14", "10d6:10d6", "general adapter", "ACTIONS1234"),
    dev("5-3.1.2", "2e3c:5558", "FNB-58", "078A49273DB1", classes=("03", "08")),
    dev("5-3.1.4", "14cd:1212", "Mass Storage Device", classes=("08",),
        disks=(("/dev/sdc", ""),)),
]


class Lines(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        patch = mock.patch.object(tempfile, "tempdir", tmp.name)
        patch.start()
        self.addCleanup(patch.stop)

    def test_bench(self) -> None:
        ws = Workspace(Path("/w"), {
            "fnb58": {"port": "5-3.3"},
            "targets": {"yp3": {"usb_port": "5-3.1", "card_uuid": "bbe0-e65f"},
                        "ts17": {"usb_port": "1-14"},
                        "yp3a": {"usb_port": "5-3.7"},
                        "ts28": {"card_uuid": "0035-EA7D"}}})
        bench = ports.Bench.of(ws, {"yp3": Yp3, "ts17": Ts17})
        assert bench.pins == {"ts17": "1-14", "yp3": "5-3.1", "yp3a": "5-3.7"}
        assert bench.cards == {"bbe0-e65f": "yp3", "0035-ea7d": "ts28"}
        assert bench.builds == {"0001": ["yp3"], "0002": ["ts17"]}
        assert bench.meter == Meter("5-3.3", None)
        bench.meter = Meter("5-3.3", "yp3")     # as `arb fnb58 log --player yp3` leases it
        got = ports.lines(DEVICES, bench)
        assert got == [
            '1-14         10d6:10d6  Actions download mode  "general adapter"  '
            'serial ACTIONS1234  pinned: ts17',
            '5-3          05e3:0610  hub  "USB2.1 Hub"',
            '5-3.1        301a:2800  SL6801 ROM  "USB Boot"  serial 20201111000001  pinned: yp3',
            '5-3.1.2      2e3c:5558  FNB58; mass storage, no disk  "FNB-58"  '
            'serial 078A49273DB1',
            '5-3.1.4      14cd:1212  USB disk: /dev/sdc  "Mass Storage Device"',
            '5-3.2        301a:2800  SL6806 ROM  "USB Boot"  serial 20220320000001',
            '5-3.3        1209:0001  Rockbox dev build (yp3) on /dev/ttyACM0  '
            '"Rockbox media player"  meter: yp3',
            '5-3.7        (nothing there)  pinned: yp3a',
            '5-3.10       1209:0002  Rockbox dev build (ts17); USB disk: /dev/sdb, '
            '/dev/sdb1 BBE0-E65F (card of yp3)  "Rockbox media player"',
        ], "\n".join(got)

    def test_labels(self) -> None:
        """[ports] names the sockets: on a device's line, and a labelled
        socket with nothing in it gets a line of its own"""
        ws = Workspace(Path("/w"), {"ports": {"5-3.1": "hub 1", "5-3.9": "hub 7"}})
        bench = ports.Bench.of(ws, {})
        got = ports.lines(DEVICES[1:2], bench)
        assert got == [
            '5-3.1        [hub 1]  301a:2800  SL6801 ROM  "USB Boot"  serial 20201111000001',
            '5-3.9        [hub 7]  (nothing there)',
        ], got
        stock = dev("5-4", "301a:2800", "USB2.0 Device", "20221008000002", classes=("08",))
        assert ports.what(stock, bench)[0] == "SL6806 stock firmware (USB disk mode)"

    def test_meter_alone(self) -> None:
        got = ports.lines([], ports.Bench(meter=Meter("5-3.6", None)))
        assert got == ["5-3.6        (nothing there)  meter"], got


if __name__ == "__main__":
    unittest.main()
