"""`arb ports`: the USB devices this PC sees, by port (auto_rockbox.ports)."""

from __future__ import annotations

from argparse import Namespace

from .. import ports, registry, usbport
from ..registry import Context, command


@command("ports", target=False,
         help="every USB device by port: what it is, and the targets pinned to it")
def ports_cmd(ctx: Context, args: Namespace) -> int:
    """A line per port: the device's IDs, what it is (SL6801 or SL6806 ROM,
    Actions download mode, a Rockbox dev build and its serial port, the
    FNB58, a USB disk with its filesystem UUIDs and whose card it is), its
    product and serial; then "pinned: NAME" for each target pinned there
    ([targets.NAME] usb_port) and "meter: NAME" on the meter's port ([fnb58]
    port, with the player `arb fnb58 log --player` names). Pinned ports
    with nothing on them are listed too. Reads sysfs only."""
    for line in ports.lines(usbport.devices(), ports.Bench.of(ctx.ws, registry.targets())):
        print(line)
    return 0
