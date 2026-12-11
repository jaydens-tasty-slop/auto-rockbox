"""Rockbox's recovery request: a USB vendor request that restarts a running
player in its recovery (download) mode, where it can be flashed, with no
key chord. Builds with HAVE_REBOOT_RECOVERY answer it in any USB mode
(firmware/usbstack/usb_core.c, system_reboot_recovery()); in disk mode the
host owns the card, so unmount it first, as for an eject."""

from __future__ import annotations

import usb.core

from . import usbport
from .card import ROCKBOX_VID
from .elf import Elf

REQUEST_TYPE = 0x40             # host to device, vendor, device
REQUEST = 0x52                  # 'R'
KEY_VALUE, KEY_INDEX = 0x5242, 0x5243   # "RB", "RC": no other request carries them
SYMBOL = "system_reboot_recovery"       # in every build that answers it


class RecoveryRequestError(RuntimeError):
    pass


def answers_request(elf: Elf) -> bool:
    return SYMBOL in elf.symbols


def present(product: str, vendor: str = ROCKBOX_VID, port: str | None = None) -> bool:
    """A running player with VENDOR:PRODUCT is on USB (on PORT, the target's
    usb_port, if given)"""
    try:
        return usbport.find(int(vendor, 16), int(product, 16), port=port) is not None
    except usbport.PortError:       # more than one, unpinned
        return True


def request_recovery(product: str, vendor: str = ROCKBOX_VID, port: str | None = None) -> None:
    """Send the request to the running player with VENDOR:PRODUCT: the one on
    PORT (the target's usb_port), else the one on USB. The player
    acknowledges it, then restarts in recovery."""
    try:
        found = usbport.find(int(vendor, 16), int(product, 16), port=port)
        if found is None:
            raise RecoveryRequestError(f"no {vendor}:{product} on USB"
                                       + (f" port {port}" if port else ""))
        dev = usbport.open(found)
        dev.ctrl_transfer(REQUEST_TYPE, REQUEST, KEY_VALUE, KEY_INDEX, None, timeout=2000)
    except usbport.PortError as e:
        raise RecoveryRequestError(str(e)) from e
    except usb.core.USBError as e:
        raise RecoveryRequestError(f"the request failed: {e}") from e
