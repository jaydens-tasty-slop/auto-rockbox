"""`arb ports`: every USB device this PC sees, by port, with what it is (a
player's boot ROM or dev build, the power meter, a disk and its card) and
the targets pinned to it: the bench's port-to-player map. From sysfs only
(usbport.devices); no device is opened.

The workspace can name the sockets, so the map reads like the labels on
the hub; a labelled socket with nothing in it is listed too:

    [ports]
    "5-3.2" = "hub 2 (FNB58)"
    "5-4" = "PC front"
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field

from . import fnb58, usbport
from .card import ROCKBOX_VID
from .target import Target
from .usbport import UsbDevice
from .workspace import Workspace

# Recovery modes by IDs and iSerial (None: any): the boot ROMs' own
KINDS: dict[tuple[str, str | None], str] = {
    ("301a:2800", "20201111000001"): "SL6801 ROM",
    ("301a:2800", "20220320000001"): "SL6806 ROM",
    ("301a:2800", "20221008000002"): "SL6806 stock firmware (USB disk mode)",
    ("10d6:10d6", None): "Actions download mode",
}
MASS_STORAGE = "08"                 # bInterfaceClass


@dataclass
class Bench:
    """What the workspace and the targets say about the ports"""

    pins: dict[str, str] = field(default_factory=dict)          # target: its usb_port
    meter: usbport.Meter | None = None
    cards: dict[str, str] = field(default_factory=dict)         # card UUID (lower case): target
    builds: dict[str, list[str]] = field(default_factory=dict)  # Rockbox USB product: targets
    labels: dict[str, str] = field(default_factory=dict)        # port: its socket's label

    @classmethod
    def of(cls, ws: Workspace, targets: Mapping[str, type[Target]]) -> Bench:
        b = cls(meter=usbport.meter(ws),
                labels={k: v for k, v in ws.section("ports").data.items() if isinstance(v, str)})
        for name, conf in sorted(ws.section("targets").data.items()):
            if not isinstance(conf, dict):
                continue
            if isinstance(port := conf.get("usb_port"), str) and port:
                b.pins[name] = port
            if isinstance(uuid := conf.get("card_uuid"), str) and uuid:
                b.cards[uuid.lower()] = name
        for name, cls_ in targets.items():
            if cls_.usb_product:
                b.builds.setdefault(cls_.usb_product, []).append(name)
        return b


def what(d: UsbDevice, bench: Bench) -> list[str]:
    """What D is, as far as its IDs, interfaces and the bench tell"""
    out = []
    if kind := KINDS.get((d.ids, d.serial)) or KINDS.get((d.ids, None)):
        out.append(kind)
    vid, pid = d.ids.split(":")
    ttys = ", ".join(d.ttys)
    if vid == ROCKBOX_VID and pid in bench.builds:
        out.append(f"Rockbox dev build ({'/'.join(bench.builds[pid])})"
                   + (f" on {ttys}" if ttys else ""))
    elif ttys:
        out.append(f"serial {ttys}")
    if int(vid, 16) == fnb58.VID and (model := fnb58.MODELS.get(int(pid, 16))):
        out.append(model)
    if MASS_STORAGE in d.classes:
        disks = [dev + (f" {uuid}" if uuid else "")
                 + (f" (card of {bench.cards[uuid.lower()]})" if uuid.lower() in bench.cards
                    else "") for dev, uuid in d.disks]
        out.append(f"USB disk: {', '.join(disks)}" if disks else "mass storage, no disk")
    if d.hub:
        out.append("hub")
    if not d.configured:
        out.append("unconfigured: the kernel gave up on it")
    return out


def lines(devices: list[UsbDevice], bench: Bench) -> list[str]:
    """A line per port, in port order: each device the PC sees, and each
    port a target is pinned to, the meter is on or a label names, with
    nothing there"""
    marks: dict[str, list[str]] = {port: [] for port in bench.labels}
    for name, port in bench.pins.items():
        marks.setdefault(port, []).append(f"pinned: {name}")
    if m := bench.meter:
        marks.setdefault(m.port, []).append(f"meter: {m.player}" if m.player else "meter")
    seen = {d.name: d for d in devices}
    out = []
    for port in sorted(seen.keys() | marks.keys(), key=usbport.port_key):
        fields = [f"{port:<11}"] + ([f"[{bench.labels[port]}]"] if port in bench.labels else [])
        if d := seen.get(port):
            fields += [d.ids, "; ".join(what(d, bench)),
                       f'"{d.product}"' if d.product else "",
                       f"serial {d.serial}" if d.serial else ""]
        else:
            fields.append("(nothing there)")
        out.append("  ".join(f for f in [*fields, *marks.get(port, [])] if f))
    return out
