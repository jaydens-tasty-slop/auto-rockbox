"""BlueZ's HCI traffic while a step runs, as a btsnoop file (Wireshark,
`btmon -r`), kept only when the step failed.

btmon needs CAP_NET_RAW for the kernel's HCI monitor socket. A bench gives
arb a copy that has it, runnable by the bluetooth group only, and names it
in [bluetooth] btmon (skills/bluetooth-range.md, HCI traces):

    sudo install -o root -g bluetooth -m 0750 /usr/bin/btmon /usr/local/bin/btmon-bench
    sudo setcap cap_net_raw+ep /usr/local/bin/btmon-bench

It sees only adapters BlueZ owns: a Bumble peer's traffic (bt-headset,
bt-hid) goes into the peer's own btsnoop.
"""

from __future__ import annotations

import subprocess
import time
from collections.abc import Callable, Generator
from contextlib import contextmanager
from pathlib import Path

START_S = 0.3                   # btmon refusing (no capability) exits within this


class Trace:
    """One trace's outcome: PATH while it records, or why there is none"""

    def __init__(self, path: Path | None, error: str = "") -> None:
        self.path = path
        self.error = error


@contextmanager
def trace(btmon: str, path: Path, keep: Callable[[], bool]) -> Generator[Trace]:
    """btmon -w PATH while the block runs; PATH stays when KEEP() says so
    at the end or the block raised, else it is removed. No BTMON: nothing."""
    if not btmon:
        yield Trace(None)
        return
    try:
        p = subprocess.Popen([btmon, "-w", str(path)], stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
    except OSError as e:
        yield Trace(None, f"{btmon}: {e.strerror}")
        return
    time.sleep(START_S)
    if p.poll() is not None:
        err = (p.stderr.read() if p.stderr else "").strip().splitlines()
        path.unlink(missing_ok=True)
        yield Trace(None, f"{btmon} exited {p.returncode}: {err[-1] if err else 'no output'}")
        return
    kept = True
    try:
        yield Trace(path)
        kept = keep()
    finally:
        p.terminate()                   # btmon writes each packet as it comes
        try:
            p.wait(5)
        except subprocess.TimeoutExpired:
            p.kill()
            p.wait()
        if p.stderr:
            p.stderr.close()
        if not kept:
            path.unlink(missing_ok=True)
