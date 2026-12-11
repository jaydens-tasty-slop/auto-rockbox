"""pactl's answers on the two audio servers, cut down to the fields that
matter, with a player streaming A2DP into this PC: PipeWire with
pipewire-pulse (its playback stream bluez_input.*, a sink input; or a source
with bluez5.media-source-role = input) and PulseAudio 17 (the source
bluez_source.*.a2dp_source and module-bluetooth-policy's loopback). Both
servers answer through the same pactl (17), so the JSON has the same shape;
the properties differ."""

from __future__ import annotations

import json
import subprocess
from collections.abc import Callable

PLAYER = "AA:BB:CC:DD:EE:01"
HEADSET = "AA:BB:CC:DD:EE:02"       # a headset this PC plays to (its sink's monitor)


def _source(index: int, name: str, driver: str, props: dict[str, str]) -> dict[str, object]:
    return {"index": index, "state": "RUNNING", "name": name,
            "description": props.get("device.description", name), "driver": driver,
            "sample_specification": "s16le 2ch 44100Hz", "channel_map": "front-left,front-right",
            "owner_module": 4294967295, "mute": False, "monitor_source": "",
            "properties": props, "ports": [], "active_port": None, "formats": ["pcm"]}


def _sink_input(index: int, sink: int, owner: int | None,
                props: dict[str, str]) -> dict[str, object]:
    return {"index": index, "driver": "PipeWire" if owner is None else "module-loopback.c",
            "owner_module": owner, "client": "-", "sink": sink,
            "sample_specification": "s16le 2ch 44100Hz", "corked": False, "mute": False,
            "properties": props}


MIC = _source(49, "alsa_input.usb-046d_HD_Webcam_C525-00.mono-fallback", "PipeWire", {
    "device.api": "alsa", "device.class": "sound", "media.class": "Audio/Source",
    "node.name": "alsa_input.usb-046d_HD_Webcam_C525-00.mono-fallback"})

FIREFOX = _sink_input(3195, 50, None, {
    "application.name": "Firefox", "media.class": "Stream/Output/Audio",
    "node.name": "Firefox", "object.serial": "3195"})

# ---------------------------------------------------------------- PipeWire

PW_HEADSET_MONITOR = _source(4090, f"bluez_output.{HEADSET.replace(':', '_')}.1.monitor",
                             "PipeWire", {
    "api.bluez5.address": HEADSET, "api.bluez5.profile": "a2dp-sink", "device.api": "bluez5",
    "device.class": "monitor", "media.class": "Audio/Sink",
    "node.name": f"bluez_output.{HEADSET.replace(':', '_')}.1"})

_PW_PLAYER = {
    "api.bluez5.address": PLAYER, "api.bluez5.codec": "sbc", "api.bluez5.profile": "a2dp-source",
    "device.api": "bluez5", "device.description": "Rockbox YP3", "device.id": "97",
    "factory.name": "api.bluez5.a2dp.source", "media.name": "Rockbox YP3",
    "node.description": "Rockbox YP3", "node.name": f"bluez_input.{PLAYER.replace(':', '_')}.2",
    "node.rate": "1/44100", "object.serial": "4102"}

# the default media-source role, playback: a sink input linked to the default sink
PW_STREAM = _sink_input(4102, 50, None, _PW_PLAYER | {"media.class": "Stream/Output/Audio"})

# bluez5.media-source-role = input: a source
PW_SOURCE = _source(4102, f"bluez_input.{PLAYER.replace(':', '_')}.2", "PipeWire",
                    _PW_PLAYER | {"device.class": "sound", "media.class": "Audio/Source"})

PW_SOURCES = [MIC, PW_HEADSET_MONITOR]
PW_SINK_INPUTS = [FIREFOX, PW_STREAM]
PW_SINKS = "50\talsa_output.pci-0000_0c_00.4.analog-stereo\tPipeWire\ts32le 2ch 48000Hz\tRUNNING\n"
PW_MODULES = "536870916\tmodule-null-sink\tsink_name=arb_null\t\n"

# ---------------------------------------------------------------- PulseAudio

PA_NAME = f"bluez_source.{PLAYER.replace(':', '_')}.a2dp_source"

PA_SOURCE = _source(7, PA_NAME, "module-bluez5-device.c", {
    "bluetooth.protocol": "a2dp_source", "device.description": "Rockbox YP3",
    "device.string": PLAYER, "device.api": "bluez", "device.class": "sound",
    "device.bus": "bluetooth", "device.form_factor": "phone",
    "bluez.path": f"/org/bluez/hci0/dev_{PLAYER.replace(':', '_')}", "bluez.class": "0x240414",
    "bluez.alias": "Rockbox YP3", "device.icon_name": "audio-card-bluetooth"})

PA_MONITOR = _source(0, "alsa_output.pci-0000_00_1f.3.analog-stereo.monitor", "module-alsa-card.c",
                     {"device.description": "Monitor of Built-in Audio Analog Stereo",
                      "device.class": "monitor"})

# module-bluetooth-policy's loopback from the player's source to the default sink
PA_LOOPBACK = _sink_input(12, 0, 25, {
    "media.role": "music", "media.name": "Loopback from Rockbox YP3",
    "media.icon_name": "audio-card-bluetooth", "module-stream-restore.id":
    "sink-input-by-media-role:music"})

PA_SOURCES = [PA_MONITOR, PA_SOURCE]
PA_SINK_INPUTS = [PA_LOOPBACK]
PA_SINKS = ("0\talsa_output.pci-0000_00_1f.3.analog-stereo\tmodule-alsa-card.c\t"
            "s16le 2ch 44100Hz\tRUNNING\n"
            "3\tarb_null\tmodule-null-sink.c\ts16le 2ch 44100Hz\tIDLE\n")
PA_MODULES = (
    "24\tmodule-bluez5-device\tpath=/org/bluez/hci0/dev_AA_BB_CC_DD_EE_01\t\n"
    f'25\tmodule-loopback\tsource="{PA_NAME}" source_dont_move="true" '
    'sink_input_properties="media.role=music"\t\n'
    "26\tmodule-null-sink\tsink_name=arb_null\t\n")


def short(items: list[dict[str, object]]) -> str:
    """`pactl list short` of sources (index, name, ...) or sink inputs
    (index, sink, ...)"""
    return "".join(f"{i['index']}\t{i.get('name', i.get('sink'))}\t-\t-\t-\n" for i in items)


def server(sources: list[dict[str, object]], sink_inputs: list[dict[str, object]],
           sinks: str = PW_SINKS, modules: str = PW_MODULES,
           calls: list[list[str]] | None = None
           ) -> Callable[[list[str], float], subprocess.CompletedProcess[str]]:
    """A stand-in for bluez._run that answers pactl as a server with these
    objects would; CALLS gets each argv"""
    answers = {
        ("--format=json", "list", "sources"): json.dumps(sources),
        ("--format=json", "list", "sink-inputs"): json.dumps(sink_inputs),
        ("list", "short", "sources"): short(sources),
        ("list", "short", "sink-inputs"): short(sink_inputs),
        ("list", "short", "sinks"): sinks,
        ("list", "short", "modules"): modules,
    }

    def run(argv: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
        if calls is not None:
            calls.append(argv)
        out = answers.get(tuple(argv[1:]), "") if argv[0] == "pactl" else ""
        return subprocess.CompletedProcess(argv, 0, out, "")

    return run
