"""A pinned target's port lock also holds its chip family's lock file shared
(lock.py, Target.lock): a tool that takes the whole family exclusively, as
rockslop's charger guard does, keeps off while arb runs, and arb runs on two
ports still go side by side."""

from __future__ import annotations

import fcntl
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from auto_rockbox.lock import FAMILY_DIR, DeviceBusy, DeviceLock
from auto_rockbox.targets.m7 import M7
from auto_rockbox.targets.ts17 import Ts17
from auto_rockbox.targets.ts28 import Ts28
from auto_rockbox.targets.yp3 import Yp3
from auto_rockbox.targets.yp3t28m import Yp3T28m
from auto_rockbox.targets.yp4 import Yp4
from auto_rockbox.workspace import Workspace

# rockslop's dev_lock, in its own process: the file opened without creating
# it (absent: it locks nothing), then one exclusive try
GUARD = """
import fcntl, os, sys
try:
    fd = os.open(sys.argv[1], os.O_WRONLY)
except FileNotFoundError:
    sys.exit(2)
try:
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
except BlockingIOError:
    sys.exit(1)
"""
TOOK, REFUSED, NO_FILE = 0, 1, 2

# card-run's lock (mass_storage takes Target.lock()) in a process of its own,
# with the port's and the family's files in ARGV[1]; it prints whether it left
# the family's file to a process above it
PINNED_RUN = """
import sys, tempfile
from pathlib import Path
import auto_rockbox.target as target
from auto_rockbox.targets.yp3 import Yp3
from auto_rockbox.workspace import Workspace
d = Path(sys.argv[1])
tempfile.tempdir = str(d)
target.FAMILY_DIR = d
lock = Yp3(Workspace(d, {"targets": {"yp3": {"usb_port": "9-9"}}})).lock()
lock.timeout = 2.0
with lock:
    print("left to a parent" if lock.shared_fd is None else "held shared", flush=True)
"""


def pinned_run(d: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run([sys.executable, "-c", PINNED_RUN, d], capture_output=True, text=True,
                          check=False, timeout=30)


def guard(path: Path) -> int:
    return subprocess.run([sys.executable, "-c", GUARD, str(path)], check=False).returncode


class FamilyLock(unittest.TestCase):
    def test_two_ports_keep_the_guard_off(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            family = Path(d) / "yp3dev.lock"
            self.assertEqual(guard(family), NO_FILE)
            with (DeviceLock("p1", file=f"{d}/usb-1.lock", shared=family),
                  DeviceLock("p2", file=f"{d}/usb-2.lock", shared=family, timeout=0)):
                self.assertTrue(family.exists())
                self.assertEqual(guard(family), REFUSED)
            self.assertEqual(guard(family), TOOK)

    def test_waits_for_a_whole_family_tool(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            family = Path(d) / "yp3dev.lock"
            port = f"{d}/usb-1.lock"
            fd = os.open(family, os.O_RDWR | os.O_CREAT)     # yp3dev's exclusive hold
            fcntl.flock(fd, fcntl.LOCK_EX)
            try:
                with self.assertRaises(DeviceBusy) as e, \
                        DeviceLock("p1", file=port, shared=family, timeout=0.5):
                    pass
                self.assertIn(str(family), str(e.exception))
                with DeviceLock("p1", file=port, timeout=0):    # the port was let go
                    pass
            finally:
                os.close(fd)
            with DeviceLock("p1", file=port, shared=family, timeout=0):
                self.assertEqual(guard(family), REFUSED)

    def test_under_a_parents_hold(self) -> None:
        """A wrapper's `flock /tmp/yp3dev.lock arb ...` (here this test, the
        run's parent) holds the family's file: the run must not wait for it"""
        with tempfile.TemporaryDirectory() as d:
            fd = os.open(Path(d) / "yp3dev.lock", os.O_RDWR | os.O_CREAT)
            fcntl.flock(fd, fcntl.LOCK_EX)
            try:
                r = pinned_run(d)
            finally:
                os.close(fd)
            self.assertEqual((r.returncode, r.stdout.strip()), (0, "left to a parent"), r.stderr)
            r = pinned_run(d)                   # on its own it takes it
            self.assertEqual((r.returncode, r.stdout.strip()), (0, "held shared"), r.stderr)

    def test_targets(self) -> None:
        """Each family's file is rockslop's for its kind; pinned only"""
        for cls, kind in ((Yp3, "yp3"), (Yp3T28m, "yp3"), (Ts17, "ts17"), (Ts28, "ts17"),
                          (Yp4, "yp4"), (M7, "yp4")):
            self.assertEqual(cls.family_lock, f"{kind}dev.lock", cls.__name__)
        with tempfile.TemporaryDirectory() as d:
            pinned = Yp3(Workspace(Path(d), {"targets": {"yp3": {"usb_port": "9-9"}}}))
            lock = pinned.lock()
            self.assertEqual(lock.path.name, "auto-rockbox-usb-9-9.lock")
            self.assertEqual(lock.shared, FAMILY_DIR / "yp3dev.lock")
            self.assertIsNone(Yp3(Workspace(Path(d), {})).lock().shared)


if __name__ == "__main__":
    unittest.main()
