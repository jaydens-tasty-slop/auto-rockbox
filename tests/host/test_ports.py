"""`arb ports`' and `arb cards`' lines (auto_rockbox.ports) from a made-up
bench: what each device is, the pins and the meter on it, pins with nothing
there, the cards [cards] names and the conflicts with card_uuid pins. Lock
files go to a temporary directory: the bench's real meter lease is left
alone."""

from __future__ import annotations

import contextlib
import io
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import auto_rockbox.commands.ports  # noqa: F401  (registers `arb ports` and `arb cards`)
from auto_rockbox import cli, ports
from auto_rockbox.registry import Context
from auto_rockbox.targets.ts17 import Ts17
from auto_rockbox.targets.yp3 import Yp3
from auto_rockbox.usbport import Meter, UsbDevice
from auto_rockbox.workspace import ConfigError, Workspace


def dev(name: str, ids: str, product: str = "", serial: str = "", *,
        classes: tuple[str, ...] = ("ff",), ttys: tuple[str, ...] = (),
        disks: tuple[tuple[str, str], ...] = (), hub: bool = False,
        filesystems: tuple[tuple[str, str], ...] = ()) -> UsbDevice:
    return UsbDevice(name, ids, product, serial, hub, frozenset(classes), ttys, disks,
                     filesystems=filesystems)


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
        assert bench.card_pins == {"bbe0-e65f": ["yp3"], "0035-ea7d": ["ts28"]}
        assert bench.cards == {} and bench.conflicts == []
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


CARDS = {"4A21-0000": {"label": "M7", "player": "m7", "note": "stock, exFAT"},
         "bbe0-e65f": {"label": "YP3", "player": "yp3"},
         "D7F3-0677": {"label": "YP3-S", "player": "yp3s"},
         "0C47-FBCA": {"label": "TS17"}}
CARD_DEVICES = [
    dev("5-3.4", "14cd:1212", "Mass Storage Device", classes=("08",),
        disks=(("/dev/sdd", ""), ("/dev/sdd1", "4A21-0000")),
        filesystems=(("/dev/sdd1", "exfat"),)),
    dev("5-3.5", "14cd:1212", "Mass Storage Device", classes=("08",),
        disks=(("/dev/sde", ""), ("/dev/sde1", "1234-ABCD")),
        filesystems=(("/dev/sde1", "vfat"),)),
    dev("5-3.10", "1209:0002", "Rockbox media player", classes=("08",),
        disks=(("/dev/sdb", ""), ("/dev/sdb1", "BBE0-E65F")),
        filesystems=(("/dev/sdb1", "vfat"),)),
]


def card_bench(**targets: dict[str, str]) -> ports.Bench:
    return ports.Bench.of(Workspace(Path("/w"), {
        "cards": CARDS, "ports": {"5-3.4": "H1"},
        "targets": targets or {"yp3": {"card_uuid": "BBE0-E65F"},
                               "ts28": {"card_uuid": "0035-EA7D"}}}), {})


def arb(ws: Workspace, *argv: str) -> str:
    out = io.StringIO()
    args = cli.parser(ws).parse_args(list(argv))
    with contextlib.redirect_stdout(out):
        assert args._command.fn(Context(ws), args) == 0
    return out.getvalue()


class Cards(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        patch = mock.patch.object(tempfile, "tempdir", tmp.name)
        patch.start()
        self.addCleanup(patch.stop)

    def test_lines(self) -> None:
        """A [cards] card is named wherever its disk is, next to the
        card_uuid pins; a UUID in neither is an unknown card"""
        bench = card_bench()
        assert bench.conflicts == [], bench.conflicts
        got = ports.lines(CARD_DEVICES, bench)
        assert got == [
            '5-3.4        [H1]  14cd:1212  USB disk: /dev/sdd, /dev/sdd1 4A21-0000 exfat '
            "[card M7] (exfat: Rockbox can't mount it; back it up and format FAT32)  "
            '"Mass Storage Device"',
            '5-3.5        14cd:1212  USB disk: /dev/sde, /dev/sde1 1234-ABCD vfat (unknown card)  '
            '"Mass Storage Device"',
            '5-3.10       1209:0002  USB disk: /dev/sdb, /dev/sdb1 BBE0-E65F vfat [card YP3] '
            '(card of yp3)  "Rockbox media player"',
        ], "\n".join(got)

    def test_table(self) -> None:
        """`arb cards`: [cards] by label and where each card is, then the
        pinned and unknown UUIDs [cards] lacks"""
        got = ports.card_lines(CARD_DEVICES, card_bench())
        assert got == [
            'LABEL  UUID       FS     PLAYER  NOTE          WHERE',
            'M7     4A21-0000  exfat  m7      stock, exFAT  5-3.4 [H1] /dev/sdd1 '
            '"Mass Storage Device" '
            "(exfat: Rockbox can't mount it; back it up and format FAT32)",
            'TS17   0C47-FBCA                               not on USB',
            'YP3    bbe0-e65f  vfat   yp3                   5-3.10 /dev/sdb1 '
            '"Rockbox media player"',
            'YP3-S  D7F3-0677         yp3s                  not on USB',
            'not in [cards]:',
            '  0035-EA7D  (card of ts28)  not on USB',
            '  1234-ABCD  vfat  (unknown card)  5-3.5 /dev/sde1 "Mass Storage Device"',
        ], "\n".join(got)
        assert ports.card_lines([], ports.Bench()) == ["no [cards] in the workspace"]

    def test_conflicts(self) -> None:
        """Two targets pinning one card, and a pin whose [cards] entry names
        another player"""
        bench = card_bench(yp3a={"card_uuid": "d7f3-0677"}, yp3s={"card_uuid": "D7F3-0677"},
                           ts17={"card_uuid": "0C47-FBCA"})
        assert bench.conflicts == [
            "yp3a and yp3s pin the same card_uuid D7F3-0677",
            "yp3a's card_uuid D7F3-0677 is card YP3-S, which [cards] gives to yp3s",
        ], bench.conflicts
        # boards that share a target (one workspace each) are known by `player`
        assert card_bench(yp3={"card_uuid": "D7F3-0677", "player": "yp3s"}).conflicts == []

    def test_commands(self) -> None:
        """Both commands print their lines, then the conflicts"""
        ws = Workspace(Path("/w"), {"cards": CARDS, "targets": {
            "yp3": {"card_uuid": "D7F3-0677"}}})
        conflict = "conflict: yp3's card_uuid D7F3-0677 is card YP3-S, which [cards] gives to yp3s"
        with mock.patch.object(ports.usbport, "devices", return_value=CARD_DEVICES[:1]):
            out = arb(ws, "ports").splitlines()
            assert out[0].startswith("5-3.4        14cd:1212  USB disk: /dev/sdd, "
                                     "/dev/sdd1 4A21-0000 exfat [card M7]"), out
            assert out[-1] == conflict, out
            out = arb(ws, "cards").splitlines()
            assert out[1].endswith('5-3.4 /dev/sdd1 "Mass Storage Device" (exfat: Rockbox '
                                   "can't mount it; back it up and format FAT32)"), out
            assert out[-1] == conflict, out

    def test_bad_table(self) -> None:
        for entry in [{"4A21-0000": "M7"}, {"4A21-0000": {"player": "m7"}},
                      {"4A21-0000": {"label": "M7", "owner": "m7"}},
                      {"4A21-0000": {"label": "M7", "note": 1}},
                      {"4A21-0000": {"label": "M7"}, "4a21-0000": {"label": "M7b"}}]:
            with self.assertRaises(ConfigError, msg=str(entry)):
                ports.cards(Workspace(Path("/w"), {"cards": entry}))


if __name__ == "__main__":
    unittest.main()
