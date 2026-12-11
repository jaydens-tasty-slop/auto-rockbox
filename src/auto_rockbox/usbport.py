"""Which USB device is which player's. Players of one chip family look the
same on USB (every SL6801 boot ROM is 301a:2800 with the same iSerial, every
Actions one 10d6:10d6), so each player gets a fixed USB port
(`[targets.NAME] usb_port`, its sysfs name such as "5-3.1.2") and the tools
talk only to the device on it. The iSerial tells chip families apart where
the IDs do not (the SL6806's boot ROM is 301a:2800 too).

find() reads sysfs only, so it never disturbs a device; open() hands the one
found to pyusb.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import usb.core

from .errors import ArbError

SYSFS = Path("/sys/bus/usb/devices")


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
    """The device at sysfs D if it is VID:PID"""
    if (_attr(d, "idVendor"), _attr(d, "idProduct")) != (f"{vid:04x}", f"{pid:04x}"):
        return None
    devnum = _attr(d, "devnum")
    return Port(d.name, devnum, _attr(d, "serial")) if devnum else None


def find(vid: int, pid: int, *, port: str | None = None,
         serial: str | None = None) -> Port | None:
    """The VID:PID device, None if the PC does not see it now. With PORT, the
    one on that port, and one with another iSerial than SERIAL there is
    refused. Without, the one on the bus (with SERIAL, if given), and two
    are refused: nothing tells which is the player's."""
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
