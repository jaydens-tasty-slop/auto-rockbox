"""Which USB device is which player's. Players of one chip family look the
same on USB (every SL6801 boot ROM is 301a:2800 with the same iSerial, every
Actions one 10d6:10d6), so each player gets a fixed USB port
(`[targets.NAME] usb_port`, its sysfs name such as "5-3.1.2") and the tools
talk only to the device on it. The iSerial tells chip families apart where
the IDs do not (the SL6806's boot ROM is 301a:2800 too).

The same cable is the same port in every mode, so a player's dev shell
(tty()) and its disk are found by the port too. A player on the FNB58 meter
shows up on the meter's port instead ([fnb58] port, meter()).

A device the kernel gave up configuring (error -71 behind a marginal
passthrough: present, but no configuration, interfaces or tty) counts as
absent; the way-back waits give a pinned player's one a reset and its
configuration once before they give up (Deadline, unstick, revive).

Everything but open() and revive() reads sysfs (and /dev/disk/by-uuid's
links and udev's database of filesystem types) only, so it never disturbs
a device; open() hands the one found to
pyusb.
"""

from __future__ import annotations

import fcntl
import os
import re
import struct
import sys
import time
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import usb.core

from .errors import ArbError
from .lock import leased_to
from .workspace import Workspace

SYSFS = Path("/sys/bus/usb/devices")
TTYS = Path("/sys/class/tty")
BLOCKS = Path("/sys/block")
BY_UUID = Path("/dev/disk/by-uuid")
UDEV_DATA = Path("/run/udev/data")      # udev's probe results, b<major>:<minor>
PORT_NAME = re.compile(r"\d+-\d+(\.\d+)*")     # a device's sysfs name: bus, then the port path
METER = "fnb58"                     # the power meter's config section and lease
USBDEVFS_SETCONFIGURATION = 0x80045505  # _IOR('U', 5, unsigned int), linux/usbdevice_fs.h
USBDEVFS_RESET = 0x5514                 # _IO('U', 20), linux/usbdevice_fs.h
REVIVE_S = 5.0                      # how long revive() waits for the configuration to show
REVIVE_GRACE_S = 15.0               # how much longer a wait goes on after a revive that took


class PortError(ArbError):
    """No telling which device is the player's, or another device on its port"""


@dataclass(frozen=True)
class Port:
    """One USB device as sysfs names it; a re-enumeration gets a new devnum"""

    name: str                   # sysfs name, e.g. "5-3.1.2": bus, then the port path
    devnum: str
    serial: str                 # iSerial, "" if none

    @property
    def node(self) -> Path:
        """Its usbfs node, which udev grants access to a moment after it appears"""
        bus = int(self.name.partition("-")[0])
        return Path(f"/dev/bus/usb/{bus:03d}/{int(self.devnum):03d}")


def _attr(d: Path, name: str) -> str:
    """A sysfs attribute; "" if the device has none or has just left"""
    try:
        return (d / name).read_text().strip()
    except OSError:
        return ""


def _probe(d: Path, vid: int, pid: int) -> Port | None:
    """The device at sysfs D if it is VID:PID and configured (stuck())"""
    if (_attr(d, "idVendor"), _attr(d, "idProduct")) != (f"{vid:04x}", f"{pid:04x}") \
            or not _attr(d, "bConfigurationValue"):
        return None
    devnum = _attr(d, "devnum")
    return Port(d.name, devnum, _attr(d, "serial")) if devnum else None


def find(vid: int, pid: int, *, port: str | None = None,
         serial: str | None = None) -> Port | None:
    """The VID:PID device, None if the PC does not see it now (or the kernel
    could not configure it: stuck()). With PORT, the one on that port, and
    one with another iSerial than SERIAL there is refused. Without, the one
    on the bus (with SERIAL, if given), and two are refused: nothing tells
    which is the player's."""
    ids = f"{vid:04x}:{pid:04x}"
    if port is not None:
        found = _probe(SYSFS / port, vid, pid)
        if found and serial is not None and found.serial != serial:
            product = _attr(SYSFS / port, "product")
            raise PortError(f"USB port {port} has {ids}" + (f" ({product})" if product else "")
                            + f" serial {found.serial or 'none'}, not {serial}: "
                            "another chip's ROM")
        return found
    every = [p for d in sorted(SYSFS.iterdir()) if (p := _probe(d, vid, pid))
             and (serial is None or p.serial == serial)]
    if len(every) > 1:
        raise PortError(f"{ids} on USB ports {', '.join(p.name for p in every)}: more than "
                        "one player in that mode; set [targets.NAME] usb_port to this one's")
    return every[0] if every else None


def _name(dev: Any) -> str:
    """A pyusb device's sysfs name"""
    return f"{dev.bus}-{'.'.join(map(str, dev.port_numbers or ()))}"


def open(p: Port) -> usb.core.Device:
    """The device find() returned, through pyusb"""
    dev: Any = usb.core.find(custom_match=lambda d: _name(d) == p.name
                             and str(d.address) == p.devnum)
    if dev is None:
        raise PortError(f"the device on USB port {p.name} (device {p.devnum}) has gone")
    return dev


def owner(node: Path) -> str | None:
    """The sysfs name of the USB device that NODE (a tty, a disk in sysfs)
    hangs off, None if not a USB one"""
    for d in node.resolve().parents:
        if ":" not in d.name and (d / "idVendor").is_file():
            return d.name
    return None


def _ttys() -> list[tuple[str, str]]:
    """(serial port, its USB device's sysfs name) of every USB serial port"""
    return [(f"/dev/{t.name}", name) for t in sorted(TTYS.glob("ttyACM*"))
            + sorted(TTYS.glob("ttyUSB*")) if (name := owner(t))]


def tty(vid: int, pid: int, *, port: str | None = None) -> str | None:
    """The serial port (/dev/ttyACM*) of the VID:PID device: the one on PORT
    when pinned, else the first"""
    return next((dev for dev, name in _ttys() if (port is None or name == port)
                 and _probe(SYSFS / name, vid, pid)), None)


@dataclass(frozen=True)
class UsbDevice:
    """A USB device the PC sees, as `arb ports` lists it"""

    name: str                           # sysfs name, e.g. "5-3.1.2"
    ids: str                            # "301a:2800"
    product: str
    serial: str
    hub: bool
    classes: frozenset[str]             # its interfaces' (hex, "08": mass storage)
    ttys: tuple[str, ...]               # its serial ports
    disks: tuple[tuple[str, str], ...]  # (block device, filesystem UUID or "")
    configured: bool = True             # False: stuck()
    filesystems: tuple[tuple[str, str], ...] = ()   # (block device, type) where udev found one


def port_key(name: str) -> tuple[int, ...]:
    """Sorts sysfs port names by bus, then port path ("5-3.10" after "5-3.9");
    anything else last"""
    if not PORT_NAME.fullmatch(name):
        return (1 << 31,)
    return tuple(int(n) for n in re.split(r"[-.]", name))


def fstype(block: Path) -> str:
    """The filesystem type udev found on BLOCK (its sysfs node: vfat,
    exfat, ...), "" if none or unknown"""
    try:
        data = (UDEV_DATA / f"b{(block / 'dev').read_text().strip()}").read_text()
    except OSError:
        return ""
    m = re.search(r"^E:ID_FS_TYPE=(.*)$", data, re.M)
    return m[1] if m else ""


def devices() -> list[UsbDevice]:
    """Every USB device the PC sees (not the root hubs), by port"""
    ttys: dict[str, list[str]] = {}
    for dev, name in _ttys():
        ttys.setdefault(name, []).append(dev)
    uuids = {link.readlink().name: link.name for link in BY_UUID.glob("*")}
    disks: dict[str, list[tuple[str, str]]] = {}
    filesystems: dict[str, list[tuple[str, str]]] = {}
    for b in sorted(BLOCKS.glob("*")):
        if name := owner(b):
            parts = sorted(p.name for p in b.glob(f"{b.name}*") if (p / "partition").is_file())
            disks.setdefault(name, []).extend((f"/dev/{n}", uuids.get(n, ""))
                                              for n in (b.name, *parts))
            filesystems.setdefault(name, []).extend(
                (f"/dev/{n}", fs) for n in (b.name, *parts)
                if (fs := fstype(b if n == b.name else b / n)))
    out = []
    for d in sorted((d for d in SYSFS.glob("*") if PORT_NAME.fullmatch(d.name)),
                    key=lambda d: port_key(d.name)):
        if not (vid := _attr(d, "idVendor")):
            continue
        out.append(UsbDevice(
            d.name, f"{vid}:{_attr(d, 'idProduct')}", _attr(d, "product"), _attr(d, "serial"),
            _attr(d, "bDeviceClass") == "09",
            frozenset(_attr(i, "bInterfaceClass") for i in d.glob(f"{d.name}:*")),
            tuple(ttys.get(d.name, ())), tuple(disks.get(d.name, ())),
            bool(_attr(d, "bConfigurationValue")), tuple(filesystems.get(d.name, ()))))
    return out


@dataclass(frozen=True)
class Meter:
    port: str                           # where a player on the meter shows up
    player: str | None                  # the one its lease names


def meter(ws: Workspace) -> Meter | None:
    """The FNB58 meter's USB port ([fnb58] port): a USB passthrough, so the
    player on it shows up on the port its inline side plugs into; with the
    player its lease names (`arb fnb58 log --player`). None: no port set."""
    port = ws.section(METER).string("port", "")
    return Meter(port, leased_to(METER)) if port else None


def stuck(port: str) -> Port | None:
    """The device on PORT if it is there but unconfigured (an empty or no
    bConfigurationValue): the kernel gave up setting its configuration, so
    it has no interfaces, no tty and no disk. sysfs only."""
    d = SYSFS / port
    devnum = _attr(d, "devnum")
    if not devnum or not _attr(d, "idVendor") or _attr(d, "bConfigurationValue"):
        return None
    return Port(port, devnum, _attr(d, "serial"))


def revive(p: Port, config: int = 1) -> bool:
    """A USB reset and SET_CONFIGURATION CONFIG through P's usbfs node (the
    players' udev rules make it user-writable), then up to REVIVE_S for the
    configuration to show; True if it did. Touches that one node only. The
    reset may re-enumerate the device, which then fails the second ioctl:
    what counts is the configuration sysfs shows after."""
    fd = os.open(p.node, os.O_RDWR)
    try:
        with suppress(OSError):
            fcntl.ioctl(fd, USBDEVFS_RESET, 0)
        with suppress(OSError):
            fcntl.ioctl(fd, USBDEVFS_SETCONFIGURATION, struct.pack("I", config))
    finally:
        os.close(fd)
    end = time.monotonic() + REVIVE_S
    while not _attr(SYSFS / p.name, "bConfigurationValue"):
        if time.monotonic() > end:
            return False
        time.sleep(0.2)
    return True


def unstick(port: str | None) -> bool:
    """If a pinned player's device on PORT is stuck(), one revive(), and a
    line on stderr on what was done; True if it is configured now. Unpinned
    (None) or not stuck: nothing."""
    if port is None or (p := stuck(port)) is None:
        return False
    try:
        ok = revive(p)
        result = "configured" if ok else "still unconfigured"
    except OSError as e:
        ok, result = False, f"failed: {e}"
    print(f"{port} present but unconfigured: reset + set config 1 -> {result}",
          file=sys.stderr, flush=True)
    return ok


def _now() -> float:
    return time.monotonic()         # looked up at each call: a patched clock counts


class Deadline:
    """A way-back wait's end, AT on CLOCK (default time.monotonic), with one
    revive: when it passes, a pinned player's stuck device on PORT gets
    unstick() once, and one that took gives the wait REVIVE_GRACE_S more"""

    def __init__(self, at: float, port: str | None, clock: Callable[[], float] = _now) -> None:
        self.at, self.port, self.clock = at, port, clock
        self.tried = False

    def passed(self) -> bool:
        if self.clock() < self.at:
            return False
        if not self.tried:
            self.tried = True
            if unstick(self.port):
                self.at = self.clock() + REVIVE_GRACE_S
                return False
        return True
