"""pcsink's recording of the null sink's monitor against a stand-in parec:
the WAV written from the raw stream, whole frames only, its length, and a
parec that stalls or ends early."""

from __future__ import annotations

import sys
import tempfile
import wave
from pathlib import Path
from unittest import mock

import numpy as np

from auto_rockbox.btpeer import pcsink

RATE = pcsink.RATE

# parec as the server would run it: argv[1]'s bytes in pieces that cut
# frames, then (argv[2]) an exit, or a stall that only the caller ends
PAREC = """\
import sys, time
data, out = open(sys.argv[1], "rb").read(), sys.stdout.buffer
for i in range(0, len(data), 1001):
    out.write(data[i:i + 1001])
    out.flush()
    time.sleep(0.0005)
if sys.argv[2] == "stall":
    time.sleep(60)
"""


def stream(frames: int) -> np.ndarray:
    return (np.arange(frames * 2) % 30000).astype(np.int16).reshape(-1, 2)


def record(data: bytes, then: str, seconds: float) -> tuple[np.ndarray, list[tuple]]:
    """What record() writes for SECONDS s of a parec that delivers DATA and
    then exits or stalls; and the parec_argv calls"""
    calls: list[tuple] = []
    with tempfile.TemporaryDirectory() as d:
        raw, wav = Path(d) / "in.raw", Path(d) / "stream.wav"
        raw.write_bytes(data)

        def parec_argv(*args: object) -> list[str]:
            calls.append(args)
            return [sys.executable, "-I", "-c", PAREC, str(raw), then]

        with (mock.patch.object(pcsink.linein, "parec_argv", parec_argv),
              mock.patch.object(pcsink, "STALL_S", 0.3)):
            pcsink.record(wav, "arb_null", seconds)
        with wave.open(str(wav)) as w:
            assert (w.getnchannels(), w.getsampwidth(), w.getframerate()) == (2, 2, RATE)
            got = np.frombuffer(w.readframes(w.getnframes()), "<i2").reshape(-1, 2)
    return got, calls


def test_length() -> None:
    """Exactly SECONDS s of the monitor, though parec delivers more"""
    audio = stream(RATE * 3 // 2)
    got, calls = record(audio.tobytes(), "exit", 1.0)
    assert calls == [("--device=arb_null.monitor", RATE, pcsink.LATENCY_MS)]
    assert len(got) == RATE
    assert np.array_equal(got, audio[:RATE])


def test_stall() -> None:
    """A parec that stops delivering ends the recording after STALL_S, with
    the whole frames it gave"""
    audio = stream(RATE // 4)
    got, _ = record(audio.tobytes(), "stall", 2.0)
    assert np.array_equal(got, audio)


def test_early_end() -> None:
    """A parec that ends early, half a frame into its last: the whole frames"""
    audio = stream(RATE // 4)
    got, _ = record(audio.tobytes() + b"\x01\x02", "exit", 2.0)
    assert np.array_equal(got, audio)
