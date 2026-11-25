"""Rockbox's recovery request: a USB vendor request that restarts a running
player in its recovery (download) mode, where it can be flashed, with no
key chord. Builds with HAVE_REBOOT_RECOVERY answer it in any USB mode
(firmware/usbstack/usb_core.c, system_reboot_recovery()); in disk mode the
host owns the card, so unmount it first, as for an eject."""

from __future__ import annotations

from typing import Any

import usb.core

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


def present(product: str, vendor: str = ROCKBOX_VID) -> bool:
    return usb.core.find(idVendor=int(vendor, 16), idProduct=int(product, 16)) is not None


def request_recovery(product: str, vendor: str = ROCKBOX_VID) -> None:
    """Send the request to the one running player with VENDOR:PRODUCT. The
    player acknowledges it, then restarts in recovery."""
    vid, pid = int(vendor, 16), int(product, 16)
    found: list[Any] = list(usb.core.find(find_all=True, idVendor=vid, idProduct=pid) or [])
    if len(found) != 1:
        raise RecoveryRequestError(f"{len(found)} devices {vendor}:{product}, need exactly one")
    try:
        found[0].ctrl_transfer(REQUEST_TYPE, REQUEST, KEY_VALUE, KEY_INDEX, None, timeout=2000)
    except usb.core.USBError as e:
        raise RecoveryRequestError(f"the request failed: {e}") from e
