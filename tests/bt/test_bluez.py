"""BlueZ and audio server helpers with their tools faked: conn-info parsing,
the player's stream through pactl (PipeWire and PulseAudio), stream routing,
and the watch loop's paging."""

from __future__ import annotations

import functools
import subprocess
import unittest
from collections.abc import Callable
from unittest import mock

from auto_rockbox.bt import bluez
from auto_rockbox.commands import core
from auto_rockbox.target import Target

from . import pactl

ADDR = pactl.PLAYER
OTHER = "AA:BB:CC:DD:EE:03"


def done(stdout: str, rc: int = 0) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess([], rc, stdout, "")


class ConnInfoTest(unittest.TestCase):
    def test_parse(self) -> None:
        ok = (f"Connection Information for {ADDR} (BR/EDR) \tRSSI -13\tTX power 4\t"
              "maximum TX power -24 ")
        assert bluez.parse_conn_info(ok) == bluez.ConnInfo(-13, 4, -24)
        failed = (f"\x1b[0;91mGet Conn Info for {ADDR} (BR/EDR) failed. status 0x02 "
                  "(Not Connected) \x1b[0m")
        assert bluez.parse_conn_info(failed) is None

    def test_rssi_line_round_trip(self) -> None:
        c = bluez.ConnInfo(-7, 0, 4)
        assert bluez.parse_rssi_line(c.line()) == c
        assert bluez.parse_rssi_line("none") is None


class AudioServerTest(unittest.TestCase):
    """The player's stream through pactl, on PipeWire and on PulseAudio"""

    def test_pipewire_stream(self) -> None:
        """PipeWire's default: the player is a playback stream (a sink
        input); a headset's monitor source names Bluetooth too, and is no
        input"""
        with mock.patch.object(bluez, "_run", pactl.server(pactl.PW_SOURCES,
                                                           pactl.PW_SINK_INPUTS)):
            inp = bluez.a2dp_input(ADDR)
            assert inp == bluez.Input("bluez_input.AA_BB_CC_DD_EE_01.2", 4102, True), inp
            assert inp.parec() == "--monitor-stream=4102"
            assert bluez.a2dp_input() == inp
            assert bluez.a2dp_input(pactl.HEADSET) is None
            assert bluez.a2dp_input("AA:BB:CC:DD:EE:03") is None

    def test_pipewire_source(self) -> None:
        """bluez5.media-source-role = input: the player is a source"""
        with mock.patch.object(bluez, "_run", pactl.server([pactl.MIC, pactl.PW_SOURCE],
                                                           [pactl.FIREFOX])):
            inp = bluez.a2dp_input(ADDR)
        assert inp == bluez.Input("bluez_input.AA_BB_CC_DD_EE_01.2", 4102, False), inp
        assert inp.parec() == "--device=bluez_input.AA_BB_CC_DD_EE_01.2"

    def test_pulseaudio_source(self) -> None:
        """PulseAudio: the player is a source; its loopback's sink input
        does not count"""
        with mock.patch.object(bluez, "_run", pactl.server(pactl.PA_SOURCES,
                                                           pactl.PA_SINK_INPUTS)):
            inp = bluez.a2dp_input(ADDR)
            assert inp == bluez.Input(pactl.PA_NAME, 7, False), inp
            assert inp.parec() == f"--device={pactl.PA_NAME}"
            assert bluez.a2dp_input() == inp
            assert bluez.a2dp_input(OTHER) is None

    def test_no_server(self) -> None:
        with mock.patch.object(bluez, "_run", return_value=None):
            assert bluez.a2dp_input(ADDR) is None
            assert not bluez.present(bluez.Input(pactl.PA_NAME, 7, False))
        with mock.patch.object(bluez, "_run", return_value=done("Connection refused", 1)):
            assert bluez.a2dp_input(ADDR) is None
        with mock.patch.object(bluez, "_run", return_value=done("not json")):
            assert bluez.a2dp_input(ADDR) is None

    def test_present(self) -> None:
        """Still listed, by index: a stream recreated under the same name
        is another one"""
        source, stream = bluez.Input(pactl.PA_NAME, 7, False), bluez.Input("x", 4102, True)
        with mock.patch.object(bluez, "_run", pactl.server(pactl.PA_SOURCES, [])):
            assert bluez.present(source)
            assert not bluez.present(stream)
            assert not bluez.present(bluez.Input(pactl.PA_NAME, 8, False))
        with mock.patch.object(bluez, "_run", pactl.server(pactl.PW_SOURCES,
                                                           pactl.PW_SINK_INPUTS)):
            assert bluez.present(stream)
            assert not bluez.present(source)

    def test_route_pipewire(self) -> None:
        """PipeWire: the player's own playback stream names it"""
        calls: list[list[str]] = []
        stray = dict(pactl.PW_STREAM, index=4110, sink=60)     # on arb_null already
        sinks = pactl.PW_SINKS + "60\tarb_null\tPipeWire\ts16le 2ch 44100Hz\tIDLE\n"
        with mock.patch.object(bluez, "_run", pactl.server(
                pactl.PW_SOURCES, [*pactl.PW_SINK_INPUTS, stray], sinks, calls=calls)):
            bluez.route(ADDR, "arb_null")
        moves = [c for c in calls if c[:2] == ["pactl", "move-sink-input"]]
        assert moves == [["pactl", "move-sink-input", "4102", "arb_null"]]

    def test_route_pulseaudio(self) -> None:
        """PulseAudio: the loopback from the player's source names it only
        in its module's argument"""
        calls: list[list[str]] = []
        with mock.patch.object(bluez, "_run", pactl.server(
                pactl.PA_SOURCES, pactl.PA_SINK_INPUTS, pactl.PA_SINKS, pactl.PA_MODULES,
                calls)):
            bluez.route(ADDR, "arb_null")
            bluez.route(OTHER, "arb_null")
        moves = [c for c in calls if c[:2] == ["pactl", "move-sink-input"]]
        assert moves == [["pactl", "move-sink-input", "12", "arb_null"]]


class FakeTime:
    def __init__(self) -> None:
        self.now = 0.0

    def monotonic(self) -> float:
        return self.now

    def sleep(self, s: float) -> None:
        self.now += s


class WatchTest(unittest.TestCase):
    def watch(self, states: list[bool | None], page_for: float,
              stop: Callable[[str], bool]) -> list[tuple[str, bool]]:
        """The events until STOP says so; connected() answers STATES in turn"""
        answers = iter(states)
        clock = FakeTime()
        pages: list[str] = []

        def connect(addr: str, timeout: float = 0) -> bool:
            pages.append(addr)
            clock.sleep(5)
            return False

        out = []
        with (mock.patch.object(bluez, "connected", lambda a: next(answers)),
              mock.patch.object(bluez, "connect", connect),
              mock.patch.object(bluez, "time", clock)):
            for ev in bluez.watch_link(ADDR, page_for=page_for):
                out.append((ev.kind, ev.connected))
                if stop(ev.kind):
                    break
        self.pages = pages
        return out

    def test_drop_and_back(self) -> None:
        ev = self.watch([False, True, True, False, False, True], 300, lambda k: k == "back")
        assert ev == [("poll", False), ("poll", True), ("up", True), ("poll", True),
                      ("poll", False), ("down", False), ("page", False), ("poll", False),
                      ("page", False), ("poll", True), ("back", True)]
        assert self.pages == [ADDR, ADDR]

    def test_over(self) -> None:
        ev = self.watch([True, False] + [False] * 100, 60, lambda k: False)
        assert ev[-1] == ("over", False)
        # a page (5 s) every 25 s from the drop; the one 75 s after it ends past 60
        assert [k for k, _ in ev].count("page") == 4

    def test_no_paging(self) -> None:
        ev = self.watch([True, False, False, None, True], 0, lambda k: k == "back")
        assert [k for k, _ in ev] == ["poll", "up", "poll", "down", "poll", "poll", "poll",
                                      "back"]
        assert self.pages == []



class DropTest(unittest.TestCase):
    """A player's link cut from this PC before it goes to its loader (arb
    sh rom, recovery, to_rom), and only if BlueZ has one"""

    def drop(self, linked: bool) -> tuple[bool, list[list[str]]]:
        calls: list[list[str]] = []

        def run(argv: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
            calls.append(argv)
            return done(f"Device {ADDR}\n\tConnected: {'yes' if linked else 'no'}\n")
        with mock.patch.object(bluez, "_run", run):
            return bluez.drop(ADDR), calls

    def test_linked(self) -> None:
        had, calls = self.drop(True)
        assert had and calls[-1] == ["bluetoothctl", "disconnect", ADDR], calls

    def test_not_linked(self) -> None:
        had, calls = self.drop(False)
        assert not had and all("disconnect" not in c for c in calls), calls

    def test_sh_rom(self) -> None:
        """`arb NAME sh rom` drops a configured player's link first; other
        lines, or no bt_address, leave BlueZ alone"""
        for line, addr, want in ((["rom"], ADDR, [ADDR]), (["!rom"], ADDR, [ADDR]),
                                 (["health"], ADDR, []), (["rom"], None, [])):
            ctx = mock.Mock()
            ctx.t.conf.get.return_value = addr
            ctx.t.drop_bt = functools.partial(Target.drop_bt, ctx.t)
            ctx.t.shell.return_value.return_value = mock.Mock(timed_out=False, ok=True)
            with mock.patch.object(bluez, "drop", return_value=True) as drop:
                core.sh(ctx, mock.Mock(line=line, timeout=1.0))
            assert [c.args[0] for c in drop.call_args_list] == want, (line, addr)

    def test_run_done(self) -> None:
        """Every run's end cuts a configured player's link before after_run,
        returned or not: a build back by its return time left it to die"""
        for addr, returned, want in ((ADDR, True, [ADDR]), (ADDR, False, [ADDR]),
                                     (None, True, [])):
            t = mock.Mock()
            t.conf.get.return_value = addr
            t.drop_bt = functools.partial(Target.drop_bt, t)
            calls = mock.Mock()
            t.after_run = calls.after_run
            with mock.patch.object(bluez, "drop", calls.drop):
                Target.run_done(t, req := mock.Mock(), returned)
            assert calls.mock_calls == [*(mock.call.drop(a) for a in want),
                                        mock.call.after_run(req, returned)], (addr, returned)

if __name__ == "__main__":
    unittest.main()
