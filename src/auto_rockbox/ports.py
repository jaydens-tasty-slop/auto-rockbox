"""`arb ports`: every USB device this PC sees, by port, with what it is (a
player's boot ROM or dev build, the power meter, a disk and its card) and
the targets pinned to it: the bench's port-to-player map. `arb cards`: the
bench's microSD cards and where each is now. From sysfs only
(usbport.devices); no device is opened.

The workspace can name the sockets, so the map reads like the labels on
the hub; a labelled socket with nothing in it is listed too:

    [ports]
    "5-3.2" = "hub 2 (FNB58)"
    "5-4" = "PC front"

and the cards, which move between players and card readers, by filesystem
UUID (compared case-insensitively): label is the name written on the card,
player and note are optional:

    [cards]
    "4A21-0000" = { label = "M7", player = "m7", note = "stock, exFAT" }

A USB disk then shows its card wherever it is, on a reader or a player in
USB storage mode ("[card M7]"), next to the targets that pin it
(`[targets.NAME] card_uuid`: "(card of NAME)"); a disk neither names is an
"(unknown card)". Both commands point out a card_uuid two targets pin, and
a pin whose [cards] entry names another player.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field

from . import fnb58, usbport
from .card import ROCKBOX_VID
from .target import Target
from .usbport import UsbDevice
from .workspace import ConfigError, Workspace

# Recovery modes by IDs and iSerial (None: any): the boot ROMs' own
KINDS: dict[tuple[str, str | None], str] = {
    ("301a:2800", "20201111000001"): "SL6801 ROM",
    ("301a:2800", "20220320000001"): "SL6806 ROM",
    ("301a:2800", "20221008000002"): "SL6806 stock firmware (USB disk mode)",
    ("10d6:10d6", None): "Actions download mode",
}
MASS_STORAGE = "08"                 # bInterfaceClass
CARD_KEYS = {"label", "player", "note"}


@dataclass(frozen=True)
class Card:
    """A [cards] entry: a microSD card by the name written on it"""

    uuid: str                   # its filesystem UUID, as the workspace writes it
    label: str
    player: str = ""
    note: str = ""


def cards(ws: Workspace) -> dict[str, Card]:
    """The workspace's [cards], by UUID in lower case"""
    out: dict[str, Card] = {}
    for uuid, e in ws.section("cards").data.items():
        if not isinstance(e, dict) or not isinstance(e.get("label"), str) or not e["label"]:
            raise ConfigError(f'[cards] "{uuid}": a table with label, the name on the card, '
                              "is needed")
        if extra := e.keys() - CARD_KEYS:
            raise ConfigError(f'[cards] "{uuid}": {", ".join(sorted(extra))}? '
                              "label, player and note are all a card has")
        if not all(isinstance(e.get(k, ""), str) for k in CARD_KEYS):
            raise ConfigError(f'[cards] "{uuid}": label, player and note are strings')
        if other := out.get(uuid.lower()):
            raise ConfigError(f'[cards] "{other.uuid}" and "{uuid}": one UUID twice '
                              "(UUIDs compare case-insensitively)")
        out[uuid.lower()] = Card(uuid, e["label"], e.get("player", ""), e.get("note", ""))
    return out


@dataclass
class Bench:
    """What the workspace and the targets say about the ports and cards"""

    pins: dict[str, str] = field(default_factory=dict)          # target: its usb_port
    meter: usbport.Meter | None = None
    card_pins: dict[str, list[str]] = field(default_factory=dict)  # card UUID (lower): who pins it
    cards: dict[str, Card] = field(default_factory=dict)        # card UUID (lower case): [cards]
    builds: dict[str, list[str]] = field(default_factory=dict)  # Rockbox USB product: targets
    labels: dict[str, str] = field(default_factory=dict)        # port: its socket's label
    conflicts: list[str] = field(default_factory=list)          # between card_pins and cards

    @classmethod
    def of(cls, ws: Workspace, targets: Mapping[str, type[Target]]) -> Bench:
        b = cls(meter=usbport.meter(ws), cards=cards(ws),
                labels={k: v for k, v in ws.section("ports").data.items() if isinstance(v, str)})
        for name, conf in sorted(ws.section("targets").data.items()):
            if not isinstance(conf, dict):
                continue
            if isinstance(port := conf.get("usb_port"), str) and port:
                b.pins[name] = port
            if isinstance(uuid := conf.get("card_uuid"), str) and uuid:
                # the bench name: boards that share a target differ by `player`
                player = conf.get("player")
                b.card_pins.setdefault(uuid.lower(), []).append(
                    player if isinstance(player, str) and player else name)
        for key, names in sorted(b.card_pins.items()):
            if len(names) > 1:
                b.conflicts.append(f"{', '.join(names[:-1])} and {names[-1]} pin the same "
                                   f"card_uuid {key.upper()}")
            if (c := b.cards.get(key)) and c.player:
                b.conflicts += [f"{n}'s card_uuid {key.upper()} is card {c.label}, which "
                                f"[cards] gives to {c.player}" for n in names if n != c.player]
        for name, cls_ in targets.items():
            if cls_.usb_product:
                b.builds.setdefault(cls_.usb_product, []).append(name)
        return b

    def card(self, uuid: str) -> str:
        """What the bench knows of the disk with filesystem UUID: its [cards]
        label and the targets that pin it, else that it is an unknown card"""
        c, pins = self.cards.get(uuid.lower()), self.card_pins.get(uuid.lower())
        return " ".join(([f"[card {c.label}]"] if c else [])
                        + ([f"(card of {', '.join(pins)})"] if pins else [])) or "(unknown card)"


ROCKBOX_FS = "vfat"              # Rockbox mounts FAT (12/16/32) only


def fs_warning(fs: str) -> str:
    """What a card's filesystem FS means for Rockbox, "" when it can mount it"""
    if not fs or fs == ROCKBOX_FS:
        return ""
    return f"({fs}: Rockbox can't mount it; back it up and format FAT32)"


def disk_text(dev: str, uuid: str, fs: str, bench: Bench) -> str:
    """A disk as `arb ports` and `arb cards` show it"""
    return " ".join(f for f in (dev, uuid, fs, bench.card(uuid) if uuid else "",
                                fs_warning(fs) if uuid else "") if f)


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
        fss = dict(d.filesystems)
        disks = [disk_text(dev, uuid, fss.get(dev, ""), bench) for dev, uuid in d.disks]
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


def card_lines(devices: list[UsbDevice], bench: Bench) -> list[str]:
    """`arb cards`: the [cards] table by label, with where each card is now
    (its USB port, the port's label, the block device and what holds it),
    then, under "not in [cards]", the cards targets pin that the table
    lacks and every USB disk with a UUID neither names"""
    where: dict[str, list[str]] = {}            # UUID (lower case): where it is
    uuids: dict[str, str] = {}                  # UUID (lower case): as the disk gives it
    fss: dict[str, str] = {}                    # UUID (lower case): its filesystem type
    for d in devices:
        types = dict(d.filesystems)
        for dev, uuid in d.disks:
            if uuid:
                fss[uuid.lower()] = types.get(dev, "")
                label = f" [{bench.labels[d.name]}]" if d.name in bench.labels else ""
                where.setdefault(uuid.lower(), []).append(
                    f"{d.name}{label} {dev}" + (f' "{d.product}"' if d.product else ""))
                uuids.setdefault(uuid.lower(), uuid)

    def place(key: str) -> str:
        return " ".join(f for f in (", ".join(where.get(key, ["not on USB"])),
                                    fs_warning(fss.get(key, ""))) if f)

    rows = [["LABEL", "UUID", "FS", "PLAYER", "NOTE", "WHERE"]] + [
        [c.label, c.uuid, fss.get(key, ""), c.player, c.note, place(key)]
        for key, c in sorted(bench.cards.items(), key=lambda kc: kc[1].label.lower())]
    widths = [max(len(r[i]) for r in rows) for i in range(len(rows[0]) - 1)]
    out = ["  ".join([*(f.ljust(w) for f, w in zip(r, widths, strict=False)), r[-1]])
           for r in rows] if bench.cards else ["no [cards] in the workspace"]
    rest = sorted((bench.card_pins.keys() | where.keys()) - bench.cards.keys())
    if rest:
        out.append("not in [cards]:")
        out += ["  ".join(f for f in (f"  {uuids.get(key, key.upper())}", fss.get(key, ""),
                                       bench.card(key), place(key)) if f)
                for key in rest]
    return out
