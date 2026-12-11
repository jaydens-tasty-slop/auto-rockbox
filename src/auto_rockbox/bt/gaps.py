"""Gaps in a player's A2DP stream as this PC receives it (the PC as the
sink): runs of exact-zero samples on both channels.

BlueZ and the audio server (PipeWire or PulseAudio) fill what the link did
not deliver with digital silence, and music has exact-zero runs only at
track boundaries (where the level around them is low), so a zero run of a
few ms or more is a dropout. The live logger records the player's A2DP
stream into this PC (bluez.a2dp_input: a source or a sink input) with parec
and keeps no audio; the offline scan reads a recording. Both write the same
log (rundir.GAPS):

    STAMP node NAME              recording started on NAME
    STAMP level N DBFS ZERO_MS   second N: RMS level (both channels), ms of zeros
    STAMP gap MS                 a zero run of MS ms that started at STAMP
    STAMP lost NAME              the stream went away (the link or stream is gone)

Live stamps come from the wall clock as each second arrives, so they are as
good as parec's delivery (LATENCY_MS fragments); a recording's come from its
start time and the sample count.
"""

from __future__ import annotations

import os
import re
import selectors
import subprocess
import time
import wave
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np

from .. import linein
from ..errors import ArbError
from . import bluez, rundir

RATE = 44100            # SBC's rate on these players; zeros stay zeros if the server resamples
CHANNELS = 2
MIN_MS = 10
LATENCY_MS = 50         # parec's fragments: the live stamps' resolution
CHECK_S = 1.0           # the stream is looked for at least this often (record)

Write = Callable[[str, datetime], None]
_HEADER = re.compile(r"gaps: zero runs >= (\d+) ms")


class GapError(ArbError):
    pass


def header(min_ms: int) -> str:
    """The log's first comment: what counts as a gap"""
    return f"gaps: zero runs >= {min_ms} ms on both channels"


def logged_min_ms(text: str) -> int | None:
    m = _HEADER.search(text)
    return int(m.group(1)) if m else None


@dataclass
class Tracker:
    """Zero runs and per-second levels of a stream fed one second at a time;
    a run may span seconds"""

    write: Write
    rate: int = RATE
    min_ms: int = MIN_MS
    gaps: list[tuple[datetime, int]] = field(default_factory=list)
    seconds: int = 0
    frames: int = 0
    _run: int = 0                       # frames in the zero run still open
    _run_start: datetime | None = None

    def feed(self, block: np.ndarray, start: datetime) -> None:
        """BLOCK: int16 frames x channels, its first sample at START"""
        n = len(block)
        if not n:
            return
        z = (block == 0).all(axis=1)
        edges = np.diff(np.concatenate(([self._run > 0], z, [False])).astype(np.int8))
        starts: list[int | None] = [int(i) for i in np.flatnonzero(edges == 1)]
        ends = [int(i) for i in np.flatnonzero(edges == -1)]
        if self._run:
            starts.insert(0, None)              # the run open from the last block
        carried, carried_start = 0, None
        for s, e in zip(starts, ends, strict=True):
            if s is None:
                length, t0 = self._run + e, self._run_start
            else:
                length, t0 = e - s, start + timedelta(seconds=s / self.rate)
            assert t0 is not None
            if e == n:
                carried, carried_start = length, t0
            else:
                self._end_run(length, t0)
        self._run, self._run_start = carried, carried_start
        x = block.astype(np.float64)
        rms = 10 * np.log10(float(np.mean(x * x)) / 32768**2 + 1e-12)
        zero_ms = int(z.sum()) * 1000 // self.rate
        self.write(f"level {self.seconds} {rms:.1f} {zero_ms}", start)
        self.seconds += 1
        self.frames += n

    def close(self) -> None:
        """Ends a zero run still open: the stream stopped inside it"""
        if self._run and self._run_start is not None:
            self._end_run(self._run, self._run_start)
        self._run, self._run_start = 0, None

    def _end_run(self, frames: int, t0: datetime) -> None:
        if frames * 1000 >= self.min_ms * self.rate:
            ms = frames * 1000 // self.rate
            self.gaps.append((t0, ms))
            self.write(f"gap {ms}", t0)

    def summary(self) -> str:
        silent = sum(ms for _, ms in self.gaps)
        return (f"{self.frames / self.rate:.1f} s recorded, {len(self.gaps)} gaps >= "
                f"{self.min_ms} ms, {silent / 1000:.1f} s silent")


def scan_wav(path: Path, start: datetime, write: Write, min_ms: int = MIN_MS) -> Tracker:
    """The gaps in a 16-bit recording whose first sample was at START"""
    try:
        with path.open("rb") as f, wave.open(f) as w:
            if w.getsampwidth() != 2:
                raise GapError(f"{path}: {8 * w.getsampwidth()}-bit samples, 16 needed")
            rate, channels = w.getframerate(), w.getnchannels()
            t = Tracker(write, rate, min_ms)
            done = 0
            while raw := w.readframes(rate):
                block = np.frombuffer(raw, "<i2").reshape(-1, channels)
                t.feed(block, start + timedelta(seconds=done / rate))
                done += len(block)
    except (wave.Error, EOFError) as e:
        raise GapError(f"{path}: not a usable WAV file ({e})") from None
    t.close()
    return t


def record(inp: bluez.Input, tracker: Tracker) -> None:
    """Feeds TRACKER one-second blocks of INP until it goes away (or is no
    longer listed: see the WARNING below)"""
    second = tracker.rate * CHANNELS * 2
    argv = linein.parec_argv(inp.parec(), tracker.rate, LATENCY_MS)
    with subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as rec:
        assert rec.stdout is not None and rec.stderr is not None
        fd = rec.stdout.fileno()
        sel = selectors.DefaultSelector()
        sel.register(fd, selectors.EVENT_READ)
        buf = bytearray()
        end = rundir.now()
        checked = time.monotonic()
        try:
            while True:
                if sel.select(CHECK_S):
                    data = os.read(fd, second - len(buf))
                    if not data:        # the server ended the capture, or refused it
                        if rec.wait() and bluez.present(inp):
                            err = rec.stderr.read().decode(errors="replace").strip()
                            raise GapError(f"parec {inp.parec()}: "
                                           f"{err or f'exit {rec.returncode}'}")
                        return
                    buf += data
                    end = rundir.now()
                full = len(buf) == second
                if not full and time.monotonic() - checked < CHECK_S:
                    continue
                # WARNING: parec cannot be pinned to its source. The server
                # moves a capture stream to the default source (a microphone)
                # when its own source is removed (PulseAudio always; PipeWire
                # unless the stream says node.dont-reconnect), and parec
                # records on as if nothing happened: only the server's list
                # shows that the player's stream is gone. So a second is fed
                # only if INP was still listed after its last byte was read,
                # and INP is looked for at least every CHECK_S while nothing
                # arrives. No other source's audio may ever count as the
                # player's.
                if not bluez.present(inp):
                    return
                checked = time.monotonic()
                if full:
                    block = np.frombuffer(bytes(buf), "<i2").reshape(-1, CHANNELS)
                    tracker.feed(block, end - timedelta(seconds=1))
                    buf.clear()
        finally:
            sel.close()
            rec.terminate()


def gaplog(out: Path, addr: str | None, min_ms: int = MIN_MS,
           echo: Callable[[str], object] | None = print) -> None:
    """Logs the gaps of the player's stream (ADDR's, or any Bluetooth
    device's) into OUT/gaps.txt until Ctrl-C, waiting for it whenever it is
    gone"""
    with rundir.Log(out / rundir.GAPS, echo) as log:
        log.comment(header(min_ms))

        def write(text: str, at: datetime) -> None:
            log(text, at, quiet=text.startswith("level"))

        waiting = False
        while True:
            inp = bluez.a2dp_input(addr)
            if inp is None:
                if not waiting and echo:
                    echo("waiting for the player's stream")
                waiting = True
                time.sleep(1)
                continue
            waiting = False
            log(f"node {inp.name}")
            tracker = Tracker(write, RATE, min_ms)
            record(inp, tracker)
            tracker.close()
            log(f"lost {inp.name}")
