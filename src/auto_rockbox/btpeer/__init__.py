"""Bluetooth test peers for Rockbox's own Bluetooth host stack (A2DP source,
AVRCP, HFP audio gateway, HID host), in the simulator or on a player.

Against the simulator, two Bumble virtual controllers share one LocalLink
(controller.py): controller A is served as H4 over TCP to the simulator,
which uses it as its HCI transport ($ROCKBOX_BT_HCI), and controller B is
the peer, run by Bumble's own host: an A2DP sink with an AVRCP controller
(sink.py) or a DualShock 4 or keyboard in the HID device role (hid.py), or
both at once on controllers B and C (sinkhid.py, multipoint). The
virtual controller is patched to behave like a real one and reports what a
real controller would refuse. Over the air, this PC's adapter is the peer:
an A2DP sink through BlueZ and the audio server (pcsink.py), a file sender
or receiver through BlueZ (oppair.py; pcreceive.py with bluez_opp.py, and
the player's scenario oppreceiveair.py), or, driven by Bumble over raw USB,
a headset that pages the player cycle after cycle (pcheadset.py) or an
input device (hid.py).

The Bumble modules need the optional dependency (`uv sync --extra bt`);
options.py, hidkeys.py, sbc.py, media.py, analysis.py, pcsink.py, oppair.py,
pcreceive.py and oppreceiveair.py do not (bluez_opp.py runs on the system's
Python, for its dbus-python).

One PC has one adapter, and lending it to Bumble cuts every link BlueZ has
on it, other runs' too. Two locks share it: RADIO, a lease, the right to
lend it (one torture run holds it for its run, or a bt-peer command); and
RADIO_USE, a SharedLock that every run with links through BlueZ holds
shared, and the lender takes exclusive for the lend.
"""

from __future__ import annotations

import importlib.util
from collections.abc import Generator
from contextlib import ExitStack, contextmanager

from ..errors import ArbError, UsageError
from ..lock import DeviceBusy, SharedLock, lease, leased_to

RADIO = "bt-radio"              # the lease of this PC's adapter: the right to lend it
RADIO_USE = "bt-radio-use"      # shared while BlueZ links use it, exclusive while lent


class BumbleMissing(ArbError):
    pass


def have_bumble() -> bool:
    return importlib.util.find_spec("bumble") is not None


def need_bumble() -> None:
    """Raises BumbleMissing unless Bumble is installed"""
    if not have_bumble():
        raise BumbleMissing("the Bluetooth peers need Bumble: uv sync --extra bt")


@contextmanager
def adapter_lent(player: str | None) -> Generator[None]:
    """This PC's adapter for a command's Bumble peer: its lease (naming
    PLAYER) and its use lock exclusive, neither waited for; UsageError if a
    torture run or another command has either"""
    with ExitStack() as held:
        try:
            held.enter_context(lease(RADIO, 0, player=player))
        except DeviceBusy:
            who = leased_to(RADIO)
            raise UsageError(f"this PC's adapter is leased to {who} (its torture or a bt-peer)"
                             if who else "this PC's adapter is leased to another run") from None
        use = SharedLock(RADIO_USE)
        held.callback(use.release)
        if not use.take(exclusive=True):
            raise UsageError("this PC's adapter carries another run's links through BlueZ "
                             "(a torture's bt-* steps): lending it would cut them")
        yield
