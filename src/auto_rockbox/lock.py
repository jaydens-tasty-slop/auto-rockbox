"""One process at a time per device: a bench has one cable per player, and two
tools talking to it at once corrupt both conversations."""

from __future__ import annotations

import fcntl
import os
import tempfile
import time
from pathlib import Path
from types import TracebackType

from .errors import ArbError

# Where other tools keep a chip family's lock file (Target.family_lock), by
# this literal path whatever TMPDIR says: rockslop opens /tmp/KINDdev.lock
FAMILY_DIR = Path("/tmp")


class DeviceBusy(ArbError):
    pass


class DeviceLock:
    """An flock on a per-device file in the temp dir; waits up to TIMEOUT s.
    FILE names another lock file (relative to the temp dir): a tool that
    flocks the same file then excludes arb and the other way round. The
    holder writes its pid into the file, and NOTE on the next line. SHARED
    names a file that other tools flock exclusively (a chip family's,
    Target.family_lock): it is held shared alongside, and created if missing,
    so those tools keep off while any number of arb locks share it; not when
    a process this one descends from holds it already (held_above)."""

    def __init__(self, name: str, timeout: float = 600.0, file: str | None = None,
                 note: str = "", shared: Path | None = None) -> None:
        self.path = Path(tempfile.gettempdir()) / (file or f"auto-rockbox-{name}.lock")
        self.timeout = timeout
        self.note = note
        self.shared = shared
        self.fd: int | None = None
        self.shared_fd: int | None = None

    def __enter__(self) -> DeviceLock:
        end = time.monotonic() + self.timeout
        self.fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o666)
        if not _flock(self.fd, fcntl.LOCK_EX, self.timeout):
            os.close(self.fd)
            self.fd = None
            raise DeviceBusy(f"{self.path} is held by another process")
        if self.shared and not held_above(self.shared):
            self.shared_fd = os.open(self.shared, os.O_RDONLY | os.O_CREAT, 0o666)
            if not _flock(self.shared_fd, fcntl.LOCK_SH, max(0.0, end - time.monotonic())):
                self.__exit__(None, None, None)
                raise DeviceBusy(f"{self.shared} is held by another tool")
        os.ftruncate(self.fd, 0)
        os.write(self.fd, (f"{os.getpid()}\n" + (f"{self.note}\n" if self.note else "")).encode())
        return self

    def __exit__(self, et: type[BaseException] | None, ev: BaseException | None,
                 tb: TracebackType | None) -> None:
        if self.shared_fd is not None:
            os.close(self.shared_fd)    # and with it the flock
            self.shared_fd = None
        if self.fd is not None:
            fcntl.flock(self.fd, fcntl.LOCK_UN)
            os.close(self.fd)
            self.fd = None


def held_above(path: Path) -> bool:
    """Whether a process this one descends from holds an flock on PATH (a
    wrapper's `flock PATH arb ...`, or arb running this one): a flock here
    would wait for it, and it keeps the file's other users off already.
    From /proc/locks, which names the process that took each lock."""
    try:
        st = path.stat()
        locks = Path("/proc/locks").read_text()
    except OSError:
        return False
    file = f"{os.major(st.st_dev):02x}:{os.minor(st.st_dev):02x}:{st.st_ino}"
    holders = {int(f[4]) for f in (line.split() for line in locks.splitlines())
               if len(f) > 5 and f[1] == "FLOCK" and f[5] == file}   # waiters have "->"
    return bool(holders & _ancestors())


def _ancestors() -> set[int]:
    pids: set[int] = set()
    pid = os.getppid()
    while pid > 1 and pid not in pids:
        pids.add(pid)
        try:
            pid = int(Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[1])
        except (OSError, IndexError, ValueError):
            break
    return pids


def _flock(fd: int, mode: int, timeout: float) -> bool:
    """FD flocked in MODE (LOCK_SH or LOCK_EX) within TIMEOUT s (0: one try)"""
    end = time.monotonic() + timeout
    while True:
        try:
            fcntl.flock(fd, mode | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            if time.monotonic() >= end:
                return False
            time.sleep(0.2)


class SharedLock:
    """A reader/writer flock on NAME's file beside DeviceLock's: any number of
    processes hold it shared, or one holds it exclusive. take() converts a
    hold already taken; flock converts by letting go first, so a conversion
    that fails may leave no hold at all."""

    def __init__(self, name: str) -> None:
        self.path = DeviceLock(name).path
        self.fd: int | None = None

    def take(self, exclusive: bool, timeout: float = 0.0) -> bool:
        """Whether it got the lock shared or EXCLUSIVE within TIMEOUT s"""
        if self.fd is None:
            self.fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o666)
        return _flock(self.fd, fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH, timeout)

    def release(self) -> None:
        if self.fd is not None:
            os.close(self.fd)           # and with it the flock
            self.fd = None


def lease(instrument: str, timeout: float = 5.0, player: str | None = None) -> DeviceLock:
    """A shared bench instrument (fnb58, webcam, linein-host, ...): one user at
    a time, by the same flock as a device. PLAYER names the player on the
    instrument while the lease is held (leased_to)."""
    return DeviceLock(f"lease-{instrument}", timeout, note=f"player {player}" if player else "")


def leased_to(instrument: str) -> str | None:
    """The player a held lease of INSTRUMENT names; None if no process holds
    it (a file left behind does not count) or it names none. Probes with a
    shared flock that is let go at once."""
    path = DeviceLock(f"lease-{instrument}").path
    try:
        fd = os.open(path, os.O_RDONLY)
    except FileNotFoundError:
        return None
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            text = os.read(fd, 4096).decode(errors="replace")
            return next((ln.removeprefix("player ") for ln in text.splitlines()
                         if ln.startswith("player ")), None)
        fcntl.flock(fd, fcntl.LOCK_UN)
        return None
    finally:
        os.close(fd)
