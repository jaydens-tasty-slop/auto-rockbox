"""`arb ports` and `arb cards`: the USB devices this PC sees, by port, and
the bench's microSD cards (auto_rockbox.ports)."""

from __future__ import annotations

from argparse import Namespace

from .. import ports, registry, usbport
from ..registry import Context, command


@command("ports", target=False,
         help="every USB device by port: what it is, its card, and the targets pinned to it")
def ports_cmd(ctx: Context, args: Namespace) -> int:
    """A line per port: the device's IDs, what it is (SL6801 or SL6806 ROM,
    Actions download mode, a Rockbox dev build and its serial port, the
    FNB58, a USB disk with its filesystem UUIDs and whose card it is), its
    product and serial; then "pinned: NAME" for each target pinned there
    ([targets.NAME] usb_port) and "meter: NAME" on the meter's port ([fnb58]
    port, with the player `arb fnb58 log --player` names). Pinned ports
    with nothing on them are listed too. A disk's card is "[card LABEL]"
    from the [cards] table and "(card of NAME)" for the targets that pin
    its UUID ([targets.NAME] card_uuid); a UUID in neither is an "(unknown
    card)". Last, any conflict between card_uuid pins and [cards]. Reads
    sysfs only."""
    bench = ports.Bench.of(ctx.ws, registry.targets())
    for line in ports.lines(usbport.devices(), bench):
        print(line)
    for c in bench.conflicts:
        print(f"conflict: {c}")
    return 0


@command("cards", target=False,
         help="the bench's microSD cards ([cards]): label, player, note and where each is now")
def cards_cmd(ctx: Context, args: Namespace) -> int:
    """The workspace's [cards] table, keyed by filesystem UUID:

        [cards]
        "4A21-0000" = { label = "M7", player = "m7", note = "stock, exFAT" }

    A line per card, by label: its UUID, player and note, and where it is
    now, on a card reader or a player in USB storage mode (USB port, the
    port's [ports] label, block device, the device's product), else "not
    on USB". Then the cards the targets pin ([targets.NAME] card_uuid) that
    [cards] lacks, and every USB disk whose UUID neither names, to read a
    new card's UUID off the reader and name it. Last, any conflict: two
    targets pinning one card_uuid, or a pin whose [cards] entry names
    another player. Reads sysfs only: nothing is mounted or opened."""
    bench = ports.Bench.of(ctx.ws, registry.targets())
    for line in ports.card_lines(usbport.devices(), bench):
        print(line)
    for c in bench.conflicts:
        print(f"conflict: {c}")
    return 0
