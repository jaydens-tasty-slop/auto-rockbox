"""Metronome, the plugin on the user timer (timer.h): its clicks on Line In
at its tempo, the kernel tick at the host's pace while the timer runs, and
its own keys. A player without a user timer never clicks (rockbox issue 6:
the SL6801 had none, and Metronome's start was a key the YP3 lacks).
Weight 0: its keys are the YP3's; a test pass or `--only` runs it.

    arb yp3 test build/x/rockbox.elf build/test/RUN --only metronome
"""

from __future__ import annotations

import re
import time
from datetime import UTC, datetime, timedelta

import numpy as np

from .. import linein
from .rockbox_torture import ROCKS, RockboxTorture, ls_entries, rockbox_scenario

METRONOME = f"{ROCKS}/apps/metronome.rock"
METRONOME_BPM = 120                 # its tempo when it starts
METRONOME_RUN_S = 15                # clicking, between the tick readings
METRONOME_QUIET_S = 4               # after the stop: no click
HZ = 100                            # the kernel tick (firmware/export/kernel.h)
TICK_PACE = 0.02                    # the tick's rate against the host's, at most this off
CLICK_FLOOR = 0.01                  # a click's peak reaches this (-40 dBFS)
CLICK_TOLERANCE = 0.01              # an interval within this of the beat's
CLICKS_ON_BEAT = 0.8                # of the intervals, at least
UPTIME = re.compile(r"tick (\d+)")


def click_onsets(x: np.ndarray, rate: int, gap_s: float) -> list[float]:
    """The seconds at which clicks start in the frames X: where the signal
    rises past a third of its peak after GAP_S under it; none when its peak
    stays under CLICK_FLOOR"""
    if not len(x):
        return []
    env = np.abs(x).max(axis=1)
    peak = float(env.max())
    if peak < CLICK_FLOOR:
        return []
    onsets: list[float] = []
    last = -gap_s * rate
    for i in np.flatnonzero(env >= peak / 3):
        if i - last >= gap_s * rate:
            onsets.append(i / rate)
        last = i
    return onsets


def tick_now(t: RockboxTorture) -> tuple[int, float] | None:
    """The player's current_tick and the host's monotonic time at the
    middle of the request"""
    t0 = time.monotonic()
    reply = " ".join(t.sh("uptime"))
    t1 = time.monotonic()
    m = UPTIME.search(reply)
    return (int(m[1]), (t0 + t1) / 2) if m else None


@rockbox_scenario("metronome", area="plugins", weight=0)
def metronome(t: RockboxTorture) -> str | None:
    """Metronome started by a short Select clicks at its 120 BPM (Line In,
    when its capture runs: the intervals at 500 ms), the kernel tick keeps
    the host's pace meanwhile (the user timer shares its interrupt on the
    SL6801), a short Select stops the clicks and a long one quits (the YP3's
    keys: a long Select is the plugins' exit there)"""
    if "metronome.rock" not in ls_entries(t.sh(f"ls {ROCKS}/apps")):
        return t.skip("no Metronome on the card")
    directory = linein.directory(t.target.ws)
    heard = linein.running(directory)
    beat = 60 / METRONOME_BPM
    with t.wired():
        t.sh(f"vol {t.volume_db}")
        t.run_plugin(METRONOME)
        if not t.wait_in_plugin():
            t.fail(f"did not start ({t.screen('metronome')})")
            return None
        time.sleep(1)
        t.plugin_keys(["S"])
        since = datetime.now(UTC)
        first = tick_now(t)
        time.sleep(METRONOME_RUN_S)
        last = tick_now(t)
        until = datetime.now(UTC)
        t.plugin_keys(["S"])
        quiet = datetime.now(UTC) + timedelta(seconds=1)
        time.sleep(METRONOME_QUIET_S)
        quiet_until = datetime.now(UTC)
        t.plugin_keys(["S*"])
        time.sleep(1)
        quit_ = not t.in_plugin()
        if not quit_:
            t.fail(f"a long Select did not quit ({t.screen('metronome')})")
            if not t.close_plugin():
                t.boot()
    notes = []
    if first is None or last is None:
        t.fail("no tick from `uptime`")
    else:
        pace = (last[0] - first[0]) / HZ / (last[1] - first[1])
        notes.append(f"tick at {pace:.3f}x the host's pace")
        if abs(pace - 1) > TICK_PACE:
            t.fail(f"the kernel tick ran at {pace:.3f}x the host's pace while it clicked")
    if not heard:
        notes.append("no Line In capture running (arb linein serve): clicks not checked")
    else:
        time.sleep(linein.LAG_S + 1.5)  # the capture publishes each second after it
        x, rate = linein.recording(directory, since, until)
        onsets = click_onsets(x, rate, beat / 2) if rate else []
        gaps = np.diff(onsets)
        if len(gaps) < 2:
            t.fail(f"{len(onsets)} clicks on Line In in {METRONOME_RUN_S} s")
        else:
            on_beat = int((abs(gaps - beat) <= beat * CLICK_TOLERANCE).sum())
            heard_bpm = 60 / float(np.median(gaps))
            notes.append(f"{len(onsets)} clicks, {heard_bpm:.1f} BPM, "
                         f"{on_beat}/{len(gaps)} intervals on the beat")
            if abs(heard_bpm - METRONOME_BPM) > METRONOME_BPM * CLICK_TOLERANCE \
                    or on_beat < CLICKS_ON_BEAT * len(gaps):
                t.fail(f"clicks off the beat: {notes[-1]} (want {METRONOME_BPM})")
        x, rate = linein.recording(directory, quiet, quiet_until)
        if rate and click_onsets(x, rate, beat / 2):
            t.fail("clicks after a short Select stopped it")
    return "; ".join(notes) + ("; a long Select quit" if quit_ else "")
