"""`arb webcam aim`: the camera's controls from v4l2-ctl, live changes, Save
into the workspace toml (comments kept) and Reset back to it, the page's
HTTP, and the publisher's saved controls, against a fake camera."""

from __future__ import annotations

import json
import tempfile
import threading
import tomllib
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

from auto_rockbox import webcam, webcam_aim
from auto_rockbox.workspace import ConfigError, Workspace

C525 = (   # `v4l2-ctl --list-ctrls-menus` on a Logitech C525, some controls
    "User Controls\n\n"
    "        brightness 0x00980900 (int)    : min=0 max=255 step=1 default=128 value=128 "
    "flags=has-min-max\n"
    "        white_balance_automatic 0x0098090c (bool)   : default=1 value=1\n"
    "        power_line_frequency 0x00980918 (menu)   : min=0 max=2 default=2 value=2 "
    "(60 Hz)\n"
    "\t\t\t\t0: Disabled\n\t\t\t\t1: 50 Hz\n\t\t\t\t2: 60 Hz\n"
    "        white_balance_temperature 0x0098091a (int)    : min=2800 max=6500 step=1 "
    "default=5500 value=3141 flags=inactive, has-min-max\n\n"
    "Camera Controls\n\n"
    "        auto_exposure 0x009a0901 (menu)   : min=0 max=3 default=3 value=3 "
    "(Aperture Priority Mode)\n"
    "\t\t\t\t1: Manual Mode\n\t\t\t\t3: Aperture Priority Mode\n"
    "        exposure_time_absolute 0x009a0902 (int)    : min=3 max=2047 step=1 default=166 "
    "value=664 flags=inactive, has-min-max\n"
    "        focus_absolute 0x009a090a (int)    : min=0 max=255 step=5 default=60 value=70 "
    "flags=has-min-max\n"
    "        focus_automatic_continuous 0x009a090c (bool)   : default=1 value=0\n"
)

TOML = """[webcam]
latest = "cam/latest.png"
focus = 70                      # the player's spot (a comment to keep)
size = "1920x1080"

[ports]
"5-3.4" = "H1"
"""


class FakeCamera:
    """v4l2-ctl over a C525-like camera: manual values are refused while
    their automatic mode is on"""

    def __init__(self) -> None:
        self.v = {"brightness": 128, "white_balance_automatic": 1, "power_line_frequency": 2,
                  "white_balance_temperature": 3141, "auto_exposure": 3,
                  "exposure_time_absolute": 664, "focus_absolute": 70,
                  "focus_automatic_continuous": 0}
        self.sets: list[tuple[str, int]] = []

    def inactive(self, name: str) -> bool:
        return ((name == "white_balance_temperature" and self.v["white_balance_automatic"] == 1)
                or (name == "exposure_time_absolute" and self.v["auto_exposure"] != 1))

    def listing(self) -> str:
        out = []
        for line in C525.splitlines():
            name = line.split()[0] if line.strip() and "0x" in line else ""
            if name in self.v:
                flags = " flags=inactive, has-min-max" if self.inactive(name) else ""
                out.append(line.split(" value=")[0] + f" value={self.v[name]}{flags}")
            else:
                out.append(line)
        return "\n".join(out) + "\n"

    def __call__(self, device: str, option: str) -> str:
        if option in ("--list-ctrls", "--list-ctrls-menus"):
            return self.listing()
        if option.startswith("--get-ctrl="):
            return "".join(f"{n}: {self.v[n]}\n" for n in option[11:].split(","))
        name, value = option.removeprefix("--set-ctrl=").split("=")
        if name not in self.v:
            raise webcam.ControlError(f"unknown control '{name}'")
        if self.inactive(name):
            raise webcam.ControlError("VIDIOC_S_EXT_CTRLS: failed: Permission denied")
        self.v[name] = int(value)
        self.sets.append((name, int(value)))
        return ""


class AimTest(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = tempfile.TemporaryDirectory()
        self.root = Path(self.dir.name)
        (self.root / "auto-rockbox.toml").write_text(TOML)
        self.cam = FakeCamera()
        for p in (mock.patch.object(webcam, "v4l2_ctl", self.cam), mock.patch("time.sleep")):
            p.start()
            self.addCleanup(p.stop)
        self.aim = webcam_aim.Aim(Workspace.find(self.root))

    def tearDown(self) -> None:
        self.dir.cleanup()

    def saved(self) -> dict:
        return tomllib.loads((self.root / "auto-rockbox.toml").read_text())["webcam"]


class TestParse(unittest.TestCase):
    def test_c525(self) -> None:
        by = {c.name: c for c in webcam_aim.parse_list(C525)}
        assert list(by) == ["brightness", "white_balance_automatic", "power_line_frequency",
                            "white_balance_temperature", "auto_exposure",
                            "exposure_time_absolute", "focus_absolute",
                            "focus_automatic_continuous"], list(by)
        assert by["power_line_frequency"].menu == {0: "Disabled", 1: "50 Hz", 2: "60 Hz"}
        assert by["white_balance_temperature"].inactive
        assert not by["brightness"].inactive
        b = by["white_balance_automatic"]
        assert (b.kind, b.minimum, b.maximum, b.default, b.value) == ("bool", 0, 1, 1, 1)
        assert by["focus_absolute"].step == 5


class TestSaveText(unittest.TestCase):
    def test_keys_and_controls(self) -> None:
        """A key's comment is kept, a None key goes, a missing one comes,
        and [webcam.controls] is rewritten whole"""
        t = webcam_aim.save_text(TOML, {"focus": 80, "exposure": 300}, {"gain": 100})
        assert "focus = 80                      # the player's spot (a comment to keep)" in t, t
        w = tomllib.loads(t)
        assert w["webcam"]["exposure"] == 300 and w["webcam"]["controls"] == {"gain": 100}
        assert w["ports"] == {"5-3.4": "H1"}
        t = webcam_aim.save_text(t, {"focus": "auto", "exposure": None}, {"brightness": 1})
        w = tomllib.loads(t)["webcam"]
        assert "exposure" not in w and w["focus"] == "auto", w
        assert w["controls"] == {"brightness": 1}
        assert t.count("[webcam.controls]") == 1

    def test_no_webcam_table(self) -> None:
        w = tomllib.loads(webcam_aim.save_text("", {"focus": 70}, {"gain": 64}))
        assert w == {"webcam": {"focus": 70, "controls": {"gain": 64}}}, w


class TestAim(AimTest):
    def test_set_save_reset(self) -> None:
        """Live changes, then Save writes them, and Reset brings them back"""
        self.aim.set("brightness", 140)
        self.aim.set("focus_absolute", 80)
        moves = [v for n, v in self.cam.sets if n == "focus_absolute"]
        assert moves == [0, 80], f"focus is reached from the minimum: {moves}"
        self.aim.set("auto_exposure", 1)
        self.aim.set("exposure_time_absolute", 300)
        assert "saved to" in self.aim.save()
        w = self.saved()
        assert (w["focus"], w["exposure"]) == (80, 300), w
        assert w["controls"] == {"brightness": 140, "power_line_frequency": 2,
                                 "white_balance_automatic": 1}, w["controls"]
        assert webcam.Settings.of(Workspace.find(self.root)).controls["brightness"] == 140

        self.aim.set("brightness", 200)
        self.aim.set("white_balance_automatic", 0)
        self.aim.set("white_balance_temperature", 4000)
        self.aim.set("auto_exposure", 3)
        message = self.aim.reset()
        assert "not set" not in message, message
        v = self.cam.v
        assert (v["brightness"], v["white_balance_automatic"], v["auto_exposure"],
                v["exposure_time_absolute"], v["focus_absolute"]) == (140, 1, 1, 300, 80), v

    def test_auto_exposure_saves_no_exposure(self) -> None:
        self.aim.save()
        w = self.saved()
        assert "exposure" not in w and w["focus"] == 70, w
        assert "white_balance_temperature" not in w["controls"], "inactive: not saved"

    def test_refusals(self) -> None:
        with self.assertRaisesRegex(webcam.ControlError, "no control"):
            self.aim.set("zoom_absolute", 2)
        with self.assertRaisesRegex(webcam.ControlError, "0 to 255"):
            self.aim.set("brightness", 300)

    def test_state(self) -> None:
        s = self.aim.state()
        assert s["frame"] is None and s["age_s"] is None, s
        assert [c["name"] for c in s["controls"][:2]] == ["focus_absolute",
                                                          "focus_automatic_continuous"]


class TestPage(AimTest):
    def test_http(self) -> None:
        httpd = webcam_aim.make_server(self.aim, 0)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        url = f"http://127.0.0.1:{httpd.server_address[1]}/"
        with urllib.request.urlopen(url) as r:
            assert b"Rotate 90" in r.read()
        with urllib.request.urlopen(url + "state.json") as r:
            assert json.load(r)["turn"] == 0
        req = urllib.request.Request(url + "set", method="POST",
                                     data=json.dumps({"name": "brightness", "value": 99}).encode())
        with urllib.request.urlopen(req) as r:
            assert "brightness 99" in json.load(r)["message"]
        assert self.cam.v["brightness"] == 99
        bad = urllib.request.Request(url + "set", method="POST", data=b'{"name": "nope"}')
        with self.assertRaises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(bad)
        assert e.exception.code == 400
        with self.assertRaises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(url + "frame.png")
        assert e.exception.code == 404, "no frame published yet"
        port = httpd.server_address[1]
        for refused in (urllib.request.Request(url + "state.json",
                                               headers={"Host": f"rebound.example:{port}"}),
                        urllib.request.Request(url + "set", method="POST",
                                               headers={"Origin": "http://other.example"},
                                               data=b'{"name": "brightness", "value": 1}')):
            with self.assertRaises(urllib.error.HTTPError) as e:
                urllib.request.urlopen(refused)
            assert e.exception.code == 403, refused.full_url
        assert self.cam.v["brightness"] == 99, "another site's POST set nothing"
        same = urllib.request.Request(f"http://localhost:{port}/set", method="POST",
                                      headers={"Origin": f"http://localhost:{port}"},
                                      data=b'{"name": "brightness", "value": 98}')
        with urllib.request.urlopen(same) as r:
            assert "brightness 98" in json.load(r)["message"]


class TestPublisher(unittest.TestCase):
    def test_settings_controls(self) -> None:
        ws = Workspace(Path("/w"), {"webcam": {"controls": {"gain": 100}}})
        assert webcam.Settings.of(ws).controls == {"gain": 100}
        with self.assertRaisesRegex(ConfigError, "gain"):
            webcam.Settings.of(Workspace(Path("/w"), {"webcam": {"controls": {"gain": True}}}))

    def test_set_controls_autos_first(self) -> None:
        cam = FakeCamera()
        with mock.patch.object(webcam, "v4l2_ctl", cam):
            failed = webcam.set_controls("/dev/video0", {
                "white_balance_temperature": 4000, "white_balance_automatic": 0, "nope": 1})
        assert cam.sets == [("white_balance_automatic", 0), ("white_balance_temperature", 4000)]
        assert len(failed) == 1 and failed[0].startswith("nope=1"), failed
