"""Signals wait while arb talks to a boot ROM.

A boot ROM stopped mid-conversation (a command sent but not its data, a
payload staged but not run, half a flash write) can stop answering until
someone resets the player by hand: a test loop stopped mid-flash wedged the
YP3-A's ROM (2026-12-16). Inside hold_signals(), SIGINT, SIGTERM and
SIGHUP wait until the outermost hold_signals() ends and then act as they
would have (a note on stderr says one is waiting). Child processes started
inside it (smtlink_dump) inherit the blocked mask, so a signal sent to the
whole process group waits in them too. SIGKILL cannot wait: stop loops of
hardware runs between rounds (skills/dev-loop.md).

Hold it over one exchange with the ROM, or over a whole flash write; never
over a wait for the player, which would make arb deaf to signals for that
long.
"""

from __future__ import annotations

import os
import signal
import threading
from collections.abc import Generator
from contextlib import contextmanager
from types import FrameType

HELD = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)


class _Hold:
    """The signal handler while the main thread is inside hold_signals()"""

    def __init__(self) -> None:
        self.active = False         # installed by the outermost hold_signals()
        self.caught: list[int] = []

    def __call__(self, signum: int, _frame: FrameType | None) -> None:
        if signum not in self.caught:
            self.caught.append(signum)
            os.write(2, f"arb: {signal.Signals(signum).name} waits until the boot ROM "
                        "call ends\n".encode())


_hold = _Hold()


@contextmanager
def hold_signals() -> Generator[None]:
    """HELD signals wait until the outermost hold_signals() ends (nests; also a
    decorator). The calling thread blocks them, so child processes started
    in it inherit the block; in the main thread a handler also catches one
    that another thread receives. Elsewhere only the mask applies, as Python's
    handlers belong to the main thread."""
    mask = signal.pthread_sigmask(signal.SIG_BLOCK, HELD)
    outer = threading.current_thread() is threading.main_thread() and not _hold.active
    saved = {s: signal.signal(s, _hold) for s in HELD} if outer else {}
    _hold.active = _hold.active or outer
    try:
        yield
    finally:
        # Unblocking delivers what waited to _hold, still installed
        signal.pthread_sigmask(signal.SIG_SETMASK, mask)
        if outer:
            _hold.active = False
            for s, h in saved.items():
                signal.signal(s, signal.SIG_DFL if h is None else h)
            caught, _hold.caught = _hold.caught, []
            for s in caught:
                signal.raise_signal(s)
