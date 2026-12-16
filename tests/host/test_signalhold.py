"""Signals wait while arb talks to a boot ROM (signalhold.py): a stand-in
smtlink_dump that takes a second per call, stopped mid-write."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from auto_rockbox.signalhold import HELD, hold_signals

# Logs each call's start and end; a stop before "done" is a ROM left mid-call
FAKE_SMTLINK = """#!/bin/sh
echo "start $*" >> "$FAKE_LOG"
sleep 1
echo done >> "$FAKE_LOG"
"""

# Two calls under one hold, as Rom.flash holds over its sectors
WRITE = """
import signal, sys
from pathlib import Path
from auto_rockbox.signalhold import hold_signals
from auto_rockbox.targets.yp3.rom import Rom

signal.signal(signal.SIGINT, signal.default_int_handler)
signal.signal(signal.SIGTERM, signal.SIG_DFL)
tool = Path(sys.argv[1])
rom = Rom(tool, lambda: tool)
rom.check = lambda: None
try:
    with hold_signals():
        rom.smtlink("write_mem", "0x20000000", 0, 0, tool)
        rom.smtlink("exec_ret", "0x20000001", 64)
except KeyboardInterrupt:
    print("interrupted after the calls", flush=True)
    sys.exit(3)
print("went on", flush=True)
"""

# In-process transfers (a Lark link) with another thread running, which
# does not block the signal: the kernel hands it that thread
THREAD = """
import signal, threading, time
from auto_rockbox.signalhold import hold_signals

signal.signal(signal.SIGTERM, signal.SIG_DFL)
threading.Thread(target=time.sleep, args=(60,), daemon=True).start()
with hold_signals():
    print("holding", flush=True)
    time.sleep(1)
    print("finished", flush=True)
print("went on", flush=True)
"""


def _stop_mid_write(sig: signal.Signals) -> tuple[int, str, str, str]:
    """WRITE through the stand-in, SIG to its whole process group (as a
    terminal's ^C or a task stop sends it) during the first call"""
    with tempfile.TemporaryDirectory(prefix="arb-test-") as d:
        log, tool = Path(d) / "log", Path(d) / "smtlink_dump"
        tool.write_text(FAKE_SMTLINK)
        tool.chmod(0o755)
        p = subprocess.Popen([sys.executable, "-c", WRITE, str(tool)],
                             env={**os.environ, "FAKE_LOG": str(log)}, start_new_session=True,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        deadline = time.monotonic() + 30
        while not (log.exists() and log.read_text()):
            assert time.monotonic() < deadline and p.poll() is None, p.communicate()
            time.sleep(0.02)
        os.killpg(p.pid, sig)
        out, err = p.communicate(timeout=30)
        return p.returncode, out, err, log.read_text()


def test_sigterm_waits_for_the_write() -> None:
    """Both calls run to their end; then SIGTERM acts as it would have"""
    rc, out, err, log = _stop_mid_write(signal.SIGTERM)
    assert log.splitlines()[1::2] == ["done", "done"] and "exec_ret" in log, log
    assert rc == -signal.SIGTERM, (rc, out, err)
    assert "SIGTERM waits until the boot ROM call ends" in err
    assert out == ""


def test_sigint_after_the_write() -> None:
    """^C ends the hold as a KeyboardInterrupt, after the calls"""
    rc, out, err, log = _stop_mid_write(signal.SIGINT)
    assert log.count("done") == 2, log
    assert (rc, out) == (3, "interrupted after the calls\n"), (rc, out, err)


def test_another_thread_gets_it() -> None:
    """A signal the kernel gives an unblocked thread still waits"""
    p = subprocess.Popen([sys.executable, "-c", THREAD], stdout=subprocess.PIPE,
                         stderr=subprocess.PIPE, text=True)
    assert p.stdout is not None
    assert p.stdout.readline() == "holding\n"
    os.kill(p.pid, signal.SIGTERM)
    out, err = p.communicate(timeout=30)
    assert (p.returncode, out) == (-signal.SIGTERM, "finished\n"), (p.returncode, out, err)


def test_restored() -> None:
    """Nested holds with no signal leave the handlers and the mask as they were"""
    handlers = [signal.getsignal(s) for s in HELD]
    mask = signal.pthread_sigmask(signal.SIG_BLOCK, [])
    with hold_signals():
        with hold_signals():
            assert set(HELD) <= signal.pthread_sigmask(signal.SIG_BLOCK, [])
        assert set(HELD) <= signal.pthread_sigmask(signal.SIG_BLOCK, [])
    assert [signal.getsignal(s) for s in HELD] == handlers
    assert signal.pthread_sigmask(signal.SIG_BLOCK, []) == mask
