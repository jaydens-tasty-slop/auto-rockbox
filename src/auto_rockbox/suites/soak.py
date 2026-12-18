"""The soak suite: every step boots the image afresh with a key script and
judges the log it leaves, so it needs no dev shell and covers what a shell
cannot: cold boots, real key paths, alarms, power-off and USB attach.

Generic scenarios (here) need nothing of the player's menus: they use the
run settings every dev build takes (apps/dev_shell.c dev_boot: sdtest,
crash, poweroff, volume, play, sh, bluetooth) and the Target API, so a
player runs them as soon as its dev loop works, long before its dev shell
does. A player's own scenarios (targets/<name>/soak.py) know its menu
layout and card; one of the same name replaces the generic one.

    arb ts17 soak build/ts17/rockbox.elf build/soak --until 20:00 --shots
"""

from __future__ import annotations

import hashlib
import itertools
import re
import shutil
import sys
import threading
import time
import wave
from argparse import Namespace
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import cast

import numpy as np
from PIL import Image

from .. import camera, card, engine, fmcheck, linein, webcam
from ..elf import Elf
from ..engine import Outcome, StepContext, Suite, scenario
from ..errors import ArbError
from ..recovery_request import RecoveryRequestError, answers_request, present, request_recovery
from ..registry import Context, arg, command
from ..run import parse_settings, run
from ..target import RunRequest, Target

# Rockbox's own log lines that mean a failure, whatever the player
FAULTS = (r"PANIC|\bfault\b|stkov|Undefined|\babort|keys: bad token|"
          r"codec load \d+ failed|codec start failed|codec header error|"
          r"no file, or over|returned error|not loaded|"
          r"arena (request refused|not acquired)|leaks file handles")

BOOT_S = 30             # a step's run time when it only needs the boot
WIRED = {"bluetooth": "off"}    # a player that pairs at boot sends its audio elsewhere
TONE_DB = "-20"         # the tone step's volume (dB): the level the torture's tone plays at
CRASH = "crash test"    # dev_boot's lines for crash=panic: "crash test: panic", the panic's
CRASH_PANIC = "dev crash test 42"
FAILSAFE = "failsafe"   # Target.failsafe: a hang or panic powers the build off
FAILSAFE_ALARM_MIN = 3  # failsafe: the alarm this many minutes on (its minute's start): past
                        # a hang's heartbeat limit and watchdog bite with a minute to spare
FAILSAFE_BACK_S = 240   # ...and the run this long past it: the cold boot and its return
ALARM_WOKE = "alarm woke 1"     # the boot log's RTC line after the alarm's wake
POWEROFF = ("poweroff test: posting SYS_POWEROFF", "power_off() (dry run): back to the host")
SDTEST = re.compile(r"sdtest \d+ KiB.* errors (-?\d+)")
# The card's time on this PC for its check: a dev build's session ends as
# soon as the work is done (the recovery request), so this only bounds a slow
# one. fsck.fat over full-speed USB on the S's 63 GB card with ~25,000 files
# ran past 120 s (12/17): the return cut it off mid-read.
STORAGE_S = 900
RECOVERY_S = 120        # the recovery step's run time, should the request go unanswered
RECOVERY_SETTLE_S = 5   # the request this long after the player shows up on USB
RECOVERY_BACK_S = 45    # request to the step's end (the return, then the log read), at most
FLICK_ROWS = 60         # the flick step's list: empty folders in /flick
FLICK_FPS = 30          # a coast's floor (a refresh is 45 to 60 a second)
FLING = re.compile(r"^fling (-?\d+) px/s( \(boosted\))?", re.M)
COAST = re.compile(r"^coast (-?\d+) px/s: (-?\d+) px in (\d+) ms, (\d+) frames(, at the end)?",
                   re.M)
CAUGHT = re.compile(r"^(?:coast -?\d+ px/s|spring -?\d+ px): caught at", re.M)
# a list's end let go (bitmap/list.c): from X px past it at V, at most OUT px past, back in MS
SPRING = re.compile(r"^spring (-?\d+) px, (-?\d+) px/s: (-?\d+) px out, back in (\d+) ms, "
                    r"(\d+) frames", re.M)
SPRING_MS = 1500        # a spring that ran this long never settled (list.c SPRING_US)
FLICK_FLINGS = 7        # releases in the flick step's script: the pull and six flicks
FMSTAT = re.compile(r"^fmstat (\d+) kHz: present (\d) tuned (\d) stereo (\d) "
                    r"rssi (\d+( \(backlight off\))?); rds pi ([0-9a-f]{4}) '(.*)'$", re.M)
FMSCAN = re.compile(r"^fmscan (\d+) kHz$", re.M)
FMSCAN_DONE = re.compile(r"^fmscan: (\d+) stations$", re.M)
FM_SCAN_MAX = 40        # more "stations" than this in a band of ~100 steps: a test that passes all
FM_RECORD_S = 10        # the fm-record step's recording
FM_RECORD_NAME = "arb-fmrec"    # its file in the dev folder (.wav)
MIC_RECORD_S = 12       # the mic-record step's recording
MIC_RECORD_NAME = "arb-mic"
# A powered mic's own noise at the default gain sits above a dead input's (the
# TS28, 2026-11-19: -50 dBFS RMS with the bias on, -74 with it off). Rockbox
# plays nothing while it records (pcm_mixer.c), so the player can't sound a
# tone into its own mic.
MIC_FLOOR_DBFS = -65.0
REC_DONE = re.compile(r"^rec: (\d+) ms recorded$", re.M)
ROCKS = "/.rockbox/rocks"
USB_HASH_MIB = 16       # the usb-hash step's file
UDELAY = re.compile(r"^udelay (\d+) us x \d+ at (\d+) MHz: -?\d+ ticks, (\d+\.\d+) us a call$",
                    re.M)
UDELAY_LENGTHS = 7      # the shell's udelay: 1 us to 1 s by tens
BACKLIGHT = re.compile(r"^backlight (\d+) at tick (\d+)$", re.M)
BACKLIGHT_HOLD_S = 10   # the shell's backlight: seconds a step
BACKLIGHT_LIT = 40      # grey levels from off to full that make a camera pixel the panel's
BACKLIGHT_PANEL = 1000  # fewer such pixels (frames shrunk 4 times): the panel never lit
HZ = 100                # Rockbox's tick
KEYLOG = re.compile(r"^buttons ([0-9a-f]+)(?: \(adc -?\d+\))?(?: at tick (\d+))?$", re.M)
USB_HASH_FILE = "arb-usbhash.bin"
GAME_S = 45             # a game step's run time: the boot, the script and a margin


class SoakSuite(Suite):
    name = "soak"

    def __init__(self, target: Target, image: Path, shots: bool,
                 settings: dict[str, str] | None = None,
                 every_boot: tuple[str, ...] = ()) -> None:
        super().__init__(target)
        target.check_settings(image, settings or {})
        self.image = image
        self.shots = shots
        # lines every boot's log must have (--expect), and how boots show
        self.every_boot = tuple(re.compile(e, re.M) for e in every_boot)
        self.boot_line = re.compile(target.boot_line, re.M) if target.boot_line else None
        # every boot's, under the step's own
        self.settings = {**target.soak_settings, **(settings or {})}
        extra = target.log_faults
        self.faults = re.compile(FAULTS + (f"|{extra}" if extra else ""), re.I)
        if target.failsafe(image):
            self.features = self.features | {FAILSAFE}

    def start(self, out: Path) -> None:
        if self.shots:      # every step would fail on it at once
            camera.check_fresh(self.target.ws)


def suite(step: StepContext) -> SoakSuite:
    return cast(SoakSuite, step.suite)


@dataclass
class Boot:
    """One boot of a soak step: its outcome and when it ran (UTC, for Line In)"""

    outcome: Outcome
    t0: datetime
    t1: datetime
    log: str = ""
    shots: Path | None = None       # its webcam frames (t000.png, t005.png, ...) and fb.png


def boot(step: StepContext, seconds: int, keys: str = "", *, settings: dict[str, str] | None = None,
         expect: tuple[str, ...] = (), allow: tuple[str, ...] = (), ends_early: bool = False,
         cold: bool = False, shots: bool = False) -> Boot:
    """Run the image for SECONDS with KEYS and judge its log: lost, an early
    return (no `return_line`) unless the step ENDS_EARLY on purpose, failure
    lines but those that contain one of ALLOW, lines EXPECT names missing.
    Webcam frames with --shots, or when the step needs them (SHOTS)"""
    s = suite(step)
    t = step.target
    req = RunRequest(s.image, seconds, keys, {**s.settings, **(settings or {})}, cold)
    shots_dir = step.out / "shots" / f"{step.index:03d}" if s.shots or shots else None
    t0 = datetime.now(UTC)
    r = run(t, req, shots_dir)
    t1 = datetime.now(UTC)
    probs: list[str] = []
    if r.returned and t.return_line and t.return_line not in r.log and not ends_early:
        probs.append("early return (hang, reset or power-off)")
    probs += [ln.strip() for ln in r.log.splitlines()
              if s.faults.search(ln) and not ln.startswith(("keys: done", "track: "))
              and not any(a in ln for a in allow)]
    probs += [f"missing: {e}" for e in expect if e not in r.log]
    probs += every_boot(s, r.log)
    out = Outcome(probs, output=r.log, lost=not r.returned, sheet=r.sheet)
    return Boot(out, t0, t1, r.log, shots_dir)


def every_boot(s: SoakSuite, log: str) -> list[str]:
    """--expect: each pattern on a line once per boot the log shows (once
    when the player marks no boots). A log without its boot line (a reset
    that took the log) has nothing to judge"""
    boots = len(s.boot_line.findall(log)) if s.boot_line else 1
    probs = []
    for rx in s.every_boot:
        n = len(rx.findall(log))
        if n < boots:
            probs.append(f"every boot: {rx.pattern} in {n} of {boots} boots")
    return probs


# ---------------------------------------------------------------- every player's scenarios

@scenario("boot", suite="soak", area="boot", weight=2)
def plain_boot(step: StepContext) -> Outcome:
    """A boot and nothing else: it runs its time with a clean log and returns
    on time"""
    return boot(step, BOOT_S).outcome


@scenario("crash", suite="soak", area="boot", weight=1)
def crash(step: StepContext) -> Outcome:
    """A panic at boot (crash=panic): the log keeps it and the player comes
    back to the host by itself, as it must for runs to collect a crash. A
    failsafe build powers off instead (failsafe)"""
    if FAILSAFE in suite(step).features:
        return Outcome(note="skipped: the build powers off on a panic (failsafe)", skipped=True)
    return boot(step, BOOT_S, settings={"crash": "panic"}, expect=(CRASH_PANIC,),
                allow=(CRASH,), ends_early=True).outcome


@scenario("failsafe", suite="soak", area="power", weight=1, needs={FAILSAFE})
def failsafe(step: StepContext) -> Outcome:
    """A release build's failsafe (release.failsafe) in a dev build that has
    it: a hang (`hang irq` or `hang`) or a panic, at random, powers the player
    off, with USB in: no return to the host, no reboot. The alarm, set first,
    wakes it into a cold boot that returns by itself, its log naming the
    alarm's wake; a player that stayed on logs the alarm while on instead. One
    that never wakes is lost until its on/off key is pressed."""
    how = step.rng.choice(["hang irq", "hang", "panic"])
    alarm = f"alarm {FAILSAFE_ALARM_MIN}"
    settings = ({"sh": alarm, "crash": "panic"} if how == "panic"
                else {"sh": f"{alarm}; {how}"})
    b = boot(step, BOOT_S + FAILSAFE_ALARM_MIN * 60 + FAILSAFE_BACK_S, settings=settings,
             expect=(ALARM_WOKE,), allow=(CRASH,))
    ok = not b.outcome.problems and not b.outcome.lost
    b.outcome.note = f"{how}: powered off, woken by the alarm" if ok else how
    return b.outcome


@scenario("poweroff", suite="soak", area="power", weight=1, needs={"usb-poweroff"})
def poweroff(step: StepContext) -> Outcome:
    """A power-off as the menu's (poweroff=, dry): the shutdown runs to its
    end and the player returns to the host instead of switching off. Only
    a build that powers off on a charger can do it on the bench (Rockbox's
    default shows the charging splash instead)"""
    return boot(step, 60, settings={"poweroff": "1"}, expect=POWEROFF, ends_early=True).outcome


@scenario("sdtest", suite="soak", area="storage", weight=2)
def sdtest(step: StepContext) -> Outcome:
    """SD write, fsync and read-back at boot (sdtest=), half the time
    through the unaligned path: no errors"""
    bufkb = step.rng.choice([4, 16, 32])
    kb = bufkb * step.rng.randint(16, 128)
    odd = " odd" if step.rng.random() < 0.5 else ""
    out = boot(step, 90, settings={"sdtest": f"{kb} {bufkb}{odd}"}).outcome
    out.note = f"{kb} KiB {bufkb}{odd}"
    if not out.lost:
        m = SDTEST.search(out.output)
        if not m:
            out.problems.append("no sdtest result in the log")
        elif m[1] != "0":
            out.problems.append(m[0])
    return out


def sd_recovery_problems(log: str, addr: int, recoverable: bool) -> list[str]:
    """Judge sd-recovery's log, pass by pass (a pass starts at its poke; a
    build with USB serial runs `sh=` twice): every pass used its faults up
    (the counter peeks 0), and its sdtests all passed, or with faults the
    driver can't get past, its last one (the request after them)"""
    probs: list[str] = []
    passes = re.split(rf"^poke {addr:08x} = .*$", log, flags=re.M)[1:]
    if not passes:
        return ["no fault injected (no poke in the log)"]
    peek = re.compile(rf"^{addr:08x}: ([0-9a-f]{{8}})", re.M)
    for n, text in enumerate(passes, 1):
        left = peek.findall(text)
        if not left:
            probs.append(f"pass {n}: no peek of the fault counter")
        elif int(left[0], 16) & 0xff:
            probs.append(f"pass {n}: {int(left[0], 16) & 0xff} injected faults never fired")
        results = SDTEST.findall(text)
        if not results:
            probs.append(f"pass {n}: no sdtest result")
            continue
        judged = results if recoverable else results[-1:]
        if any(r != "0" for r in judged):
            probs.append(f"pass {n}: sdtest errors {', '.join(judged)}")
    return probs


@scenario("sd-recovery", suite="soak", area="storage", weight=1)
def sd_recovery(step: StepContext) -> Outcome:
    """SD transfers that fail, injected through a dev build's dev_sd_fault
    (bits 7:0 transfers to fail; bit 8: reads on a 1-bit host bus, for the
    controller to catch; bit 9: writes only): one or two are retried with
    the data verified; three 1-bit reads fail their request, and the next
    one works. The counter must reach 0, so the faults really fired"""
    image = suite(step).image
    sym = Elf(image).symbols.get("dev_sd_fault") if image.suffix == ".elf" else None
    if sym is None:
        return Outcome(note="skipped: the build has no dev_sd_fault", skipped=True)
    addr = sym[0]
    value = step.rng.choice([1, 2, 0x201, 0x202, 0x101, 0x102, 0x103])
    tests = "sdtest 256 16" if value != 0x103 else "sdtest 256 16;sdtest 256 16"
    sh = f"poke {addr:08x} {value:x};{tests};peek {addr:08x}"
    out = boot(step, 60, settings={"sh": sh}, allow=("sd fault",)).outcome
    out.note = f"dev_sd_fault {value:#x}"
    if not out.lost:
        out.problems += sd_recovery_problems(out.output, addr, value & 0xff < 3)
    return out


@scenario("fsck", suite="soak", area="storage", weight=1, needs={"storage"})
def fsck(step: StepContext) -> Outcome:
    """The card on this PC as USB mass storage: a clean filesystem check
    (whatever the steps before wrote)"""
    t0 = time.monotonic()
    try:
        with step.target.mass_storage(STORAGE_S, suite(step).image) as dev:
            c = card.check(dev)
    except ArbError as e:
        return Outcome([f"no card check: {e}"])
    if not c.clean and time.monotonic() - t0 >= STORAGE_S:
        # the player went back to ROM under the check: its errors are the
        # device leaving the bus, not the card's
        why = f"fsck cut off by the player's return at {STORAGE_S} s: {c.describe()}"
        return Outcome([why], why)
    return Outcome([] if c.clean else [c.describe()], c.describe())


@scenario("usb-hash", suite="soak", area="usb", weight=1, needs={"storage"})
def usb_hash(step: StepContext) -> Outcome:
    """USB mass storage moves data intact: a random file written to the
    card in one session reads back with its SHA-256 in the next, the player
    booted again in between (no cache on either side serves the read)"""
    data = step.rng.randbytes(USB_HASH_MIB << 20)
    want = hashlib.sha256(data).hexdigest()
    t, image = step.target, suite(step).image
    try:
        with t.mass_storage(STORAGE_S, image) as dev:
            t0 = time.monotonic()
            with card.mounted(dev) as mp:
                (mp / USB_HASH_FILE).write_bytes(data)
            write_s = time.monotonic() - t0
        with t.mass_storage(STORAGE_S, image) as dev:
            t0 = time.monotonic()
            with card.mounted(dev) as mp:
                got = hashlib.sha256((mp / USB_HASH_FILE).read_bytes()).hexdigest()
                read_s = time.monotonic() - t0
                (mp / USB_HASH_FILE).unlink()
    except (ArbError, OSError) as e:
        return Outcome([f"mass storage: {e}"])
    note = (f"{USB_HASH_MIB} MiB written in {write_s:.1f} s, read in {read_s:.1f} s "
            "(with the mount)")
    return Outcome([] if got == want else [f"read back sha256 {got[:16]}, wrote {want[:16]}"],
                   note=note, output=f"{note}\nwrote {want}\nread  {got}\n")


@scenario("recovery", suite="soak", area="usb", weight=1, needs={"usb"})
def recovery(step: StepContext) -> Outcome:
    """The host's recovery request (builds with HAVE_REBOOT_RECOVERY) with
    the dev shell or the card on USB, at random: acknowledged, and the
    player back in its recovery mode long before its return time (the
    reset may take the dev log with it)"""
    t, image = step.target, suite(step).image
    product = t.usb_product
    if product is None or image.suffix != ".elf" or not answers_request(Elf(image)):
        return Outcome(note="skipped: the build does not answer the recovery request",
                       skipped=True)
    mode = step.rng.choice(["1", "storage"])
    stop = threading.Event()
    sent: list[datetime] = []
    failed: list[str] = []

    def request() -> None:
        while not present(product, port=t.usb_port):
            if stop.wait(0.5):
                return
        if stop.wait(RECOVERY_SETTLE_S):
            return
        try:
            request_recovery(product, port=t.usb_port)
            sent.append(datetime.now(UTC))
        except RecoveryRequestError as e:
            failed.append(str(e))

    sender = threading.Thread(target=request, daemon=True)
    sender.start()
    try:
        b = boot(step, RECOVERY_S, settings={"usb": mode}, ends_early=True)
    finally:
        stop.set()
        sender.join()
    out = b.outcome
    out.note = f"usb={mode}"
    if out.lost:
        return out
    if failed:
        out.problems.append(f"request: {failed[0]}")
    elif not sent:
        out.problems.append("the player never showed up on USB")
    else:
        back_s = (b.t1 - sent[0]).total_seconds()
        out.note += f": done {back_s:.0f} s after the request"
        if back_s > RECOVERY_BACK_S:
            out.problems.append(f"back {back_s:.0f} s after the request (at most "
                                f"{RECOVERY_BACK_S} s; the return time is {RECOVERY_S} s)")
    return out


@scenario("udelay", suite="soak", area="boot", weight=1)
def udelay(step: StepContext) -> Outcome:
    """udelay from 1 us to 1 s by tens, at the normal clock and boosted,
    timed against the tick by the shell's udelay: never short by more than
    the tick's 1% of the second each length runs, and over by no more than
    a microsecond or 2%"""
    out = boot(step, 45, settings={"sh": "udelay;cpu max;udelay"}).outcome
    if out.lost:
        return out
    if "sh: udelay: err" in out.output:
        return Outcome(note="skipped: the build's shell has no udelay", skipped=True,
                       output=out.output)
    got = UDELAY.findall(out.output)
    if len(got) != 2 * UDELAY_LENGTHS:
        out.problems.append(f"{len(got)} udelay lines of {2 * UDELAY_LENGTHS}")
    for us, mhz, took in got:
        asked, t = int(us), float(took)
        if t < asked * 0.99 or t > asked + max(1, asked * 0.02):
            out.problems.append(f"udelay({asked}) at {mhz} MHz took {took} us")
    out.note = ", ".join(f"udelay(1) {t} us at {mhz} MHz" for us, mhz, t in got if us == "1")
    return out


def backlight_curve(frames: dict[int, np.ndarray], steps: list[tuple[int, float]],
                    hold: float = BACKLIGHT_HOLD_S) -> tuple[list[tuple[int, float | None]], int]:
    """Each backlight step's brightness on camera, from FRAMES (each pixel's
    brightest channel, by their second in the run) and STEPS (level, its start in seconds): the
    mean over the panel, the pixels lit by more than BACKLIGHT_LIT between
    the first (off) step and the last, of the frames wholly inside the step
    (a frame shows the panel up to 2 s before its second); None where no
    frame is. Also the panel's pixel count."""
    def inside(i: int) -> list[np.ndarray]:
        a = steps[i][1]
        b = steps[i + 1][1] if i + 1 < len(steps) else a + hold
        return [frames[t] for t in sorted(frames) if a + 2.5 <= t <= b - 0.5]
    picks = [inside(i) for i in range(len(steps))]
    mask = np.zeros((1, 1), bool)
    if picks[0] and picks[-1]:
        mask = np.mean(picks[-1], axis=0) - np.mean(picks[0], axis=0) > BACKLIGHT_LIT
    if not mask.any():
        return [(level, None) for level, _ in steps], 0
    return ([(level, float(np.mean([f[mask].mean() for f in p])) if p else None)
             for (level, _), p in zip(steps, picks, strict=True)], int(mask.sum()))


@scenario("backlight", suite="soak", area="lcd", weight=1)
def backlight(step: StepContext) -> Outcome:
    """The backlight from off to full on camera: the shell's backlight
    shows a white screen with the backlight off, then at each brightness,
    10 s a step; the panel gets no darker from one step to the next, the
    lowest brightness is clearly lit and full is far from off. The camera's
    exposure is held at [webcam] backlight_exposure meanwhile: its own
    follows the room's light."""
    try:
        camera.check_fresh(step.target.ws)
    except camera.CameraError as e:
        return Outcome(note=f"skipped: {e}", skipped=True)
    cam = webcam.Settings.of(step.target.ws)
    with webcam.held_exposure(cam.device, cam.backlight_exposure):
        b = boot(step, 150, "12000", settings={"then": "backlight"}, shots=True)
    out = b.outcome
    if out.lost or b.shots is None:
        return out
    if "sh: backlight: err" in out.output:
        return Outcome(note="skipped: the build's shell has no backlight", skipped=True,
                       output=out.output)
    steps = [(int(level), int(tick) / HZ) for level, tick in BACKLIGHT.findall(out.output)]
    if len(steps) < 3:
        out.problems.append(f"{len(steps)} backlight steps logged")
        return out
    # each pixel's brightest channel, not its grey: a panel tinted blue at a
    # low backlight (the TS17's) reads as nearly off in grey
    frames = {int(p.stem[1:]):
              np.asarray(Image.open(p).convert("RGB").reduce(4), np.float32).max(axis=2)
              for p in sorted(b.shots.glob("t[0-9]*.png"))}
    curve, panel = backlight_curve(frames, steps)
    if panel < BACKLIGHT_PANEL:
        out.problems.append("the panel never lit on camera (no frame, or off and full alike)")
        return out
    out.note = ", ".join(f"{level}: {v:.0f}" if v is not None else f"{level}: -"
                         for level, v in curve) + f" (panel {panel} px)"
    out.problems += [f"no frame inside brightness {level}" for level, v in curve if v is None]
    seen = [(level, v) for level, v in curve if v is not None]
    for (l0, v0), (l1, v1) in itertools.pairwise(seen):
        if v1 < v0 - 0.5:
            out.problems.append(f"brightness {l1} darker on camera than {l0} ({v1:.1f} < {v0:.1f})")
    if len(seen) > 1 and seen[1][1] - seen[0][1] < 10:
        out.problems.append(f"brightness {seen[1][0]} hardly lit ({seen[1][1] - seen[0][1]:.1f} "
                            "over off)")
    return out


def key_presses(log: str) -> list[tuple[int, int | None]]:
    """The presses in a keylog: each state the buttons took from none until
    they were none again, with how long in ticks (None without ticks)"""
    out: list[tuple[int, int | None]] = []
    start: tuple[int, int | None] | None = None
    for state, tick in ((int(x, 16), int(t) if t else None) for x, t in KEYLOG.findall(log)):
        if state and start is None:
            start = (state, tick)
        elif not state and start is not None:
            out.append((start[0], tick - start[1] if tick is not None and start[1] is not None
                        else None))
            start = None
    return out


@scenario("keys", suite="soak", area="keys", weight=1)
def keys(step: StepContext) -> Outcome:
    """Every key through the key script as the button driver reports it
    (the shell's keylog at boot, before the UI takes keys): each tap a state
    of its own that goes back to none, the first key held a second"""
    letters = list(dict.fromkeys(step.target.key_letters))
    script = "3000 " + " 400 ".join(letters) + f" 600 {letters[0]}+ 1000"
    out = boot(step, 40, script, settings={"sh": "keylog 20"}).outcome
    if out.lost:
        return out
    presses = key_presses(out.output)
    if len(presses) != len(letters) + 1:
        out.problems.append(f"{len(presses)} presses in the keylog of {len(letters) + 1}")
        return out
    taps = {c: state for c, (state, _) in zip(letters, presses, strict=False)}
    out.note = ", ".join(f"{c} {state:x}" for c, state in taps.items())
    for c, state in taps.items():
        if same := [d for d, other in taps.items() if other == state and d < c]:
            out.problems.append(f"{c} reads as {same[0]} ({state:x})")
    held, ticks = presses[-1]
    if held != taps[letters[0]]:
        out.problems.append(f"{letters[0]} held read {held:x}, tapped {taps[letters[0]]:x}")
    if ticks is not None and not 0.9 * HZ <= ticks <= 1.5 * HZ:
        out.problems.append(f"{letters[0]} held {ticks} ticks, not a second")
    return out


@scenario("tone", suite="soak", area="audio", weight=2)
def tone(step: StepContext) -> Outcome:
    """The dev folder's tone.mp3 played at boot (play=, a fixed volume,
    Bluetooth off): both tones whole on Line In"""
    t = step.target
    directory = linein.directory(t.ws)
    if not t.dev_dir:
        return Outcome(note=f"skipped: {t.name} has no dev_dir", skipped=True)
    if not linein.running(directory):
        return Outcome(note="skipped: no Line In capture running (arb linein serve)",
                       skipped=True)
    b = boot(step, 40, settings={**WIRED, "volume": TONE_DB, "play": f"{t.dev_dir}/tone.mp3"})
    if b.outcome.lost:
        return b.outcome
    c = linein.tone_check(directory, b.t0, b.t1)
    out = b.outcome
    out.problems += c.problems
    out.note = c.note
    out.output = f"{b.log}\n{c.report()}\n"
    return out


def _flick_folder(step: StepContext) -> str | None:
    """/flick with its rows on the card, made where missing: a problem, or None"""
    try:
        with (step.target.mass_storage(STORAGE_S, suite(step).image) as dev,
              card.mounted(dev) as mp):
            for i in range(1, FLICK_ROWS + 1):
                (mp / "flick" / f"Row {i:02d}").mkdir(parents=True, exist_ok=True)
    except (ArbError, OSError) as e:
        return f"no /flick on the card: {e}"
    return None


@scenario("flick", suite="soak", area="ui", weight=1, needs={"touch", "storage"})
def flick(step: StepContext) -> Outcome:
    """Lists under the finger (HAVE_TOUCH_FLING's log): in a list of 60
    rows, half the time with the tone repeating (whole on Line In, when
    it runs), a slow pull down at its top gives and springs back; a flick
    down and one up each coast and end; a short flick scrolls instead of
    opening a row; taps on coasting lists catch them and open nothing; a
    flick right after a catch is boosted; coasts and springs keep
    FLICK_FPS. Touches stay off the screen's edges and its bottom fifth (a
    mini player)"""
    if problem := _flick_folder(step):
        return Outcome([problem])
    t = step.target
    x, h = t.lcd.width // 2, t.lcd.height
    low, high, mid = h * 3 // 4, h * 22 // 100, h // 2
    up, down = f"@{x}:{low}>{x}:{high}~", f"@{x}:{high + 20}>{x}:{low + 10}~"
    pull = f"@{x}:{high}>{x}:{low}+"       # a second's drag past the top
    # Select at boot opens Files (the main menu's first item; the default
    # start screen), on the row `browse` set
    keys = (f"12000 S 3000 {pull} 2500 {up} 3000 {down} 3000 "
            f"@{x}:{low}>{x}:{low - h * 3 // 32}~ 2000 {up} @{x}:{mid} 2000 {up} {up} 4000")
    music = step.rng.random() < 0.5 and bool(t.dev_dir)
    settings = {"sh": "browse /flick/Row 01"}
    if music:
        # repeated: the tone's loud half (the part judged) under the flicks too
        settings = {**WIRED, "volume": TONE_DB, "play": f"{t.dev_dir}/tone.mp3",
                    "sh": settings["sh"] + ";repeat 2"}
    b = boot(step, 40, keys, settings=settings)
    out = b.outcome
    out.note = "with music" if music else "quiet"
    if out.lost:
        return out
    if music and linein.running(directory := linein.directory(t.ws)):
        c = linein.tone_check(directory, b.t0, b.t1)
        out.problems += c.problems
        out.note += f" ({c.note})"
    note, problems = judge_flick(out.output)
    out.note += note
    out.problems += problems
    return out


def judge_flick(output: str) -> tuple[str, list[str]]:
    """The flick step's log (FLING, COAST, CAUGHT, SPRING): its note's
    rates and its problems"""
    problems = []
    flings, coasts = FLING.findall(output), COAST.findall(output)
    springs = [(int(x), int(out), int(ms), int(frames))
               for x, _, out, ms, frames in SPRING.findall(output)]
    if len(flings) != FLICK_FLINGS:
        problems.append(f"{len(flings)} flings of {FLICK_FLINGS} (a flick taken for a tap?)")
    if not any(b for _, b in flings):
        problems.append("no boosted fling")
    if (caught := len(CAUGHT.findall(output))) != 2:
        problems.append(f"{caught} of 2 touches caught a moving list (a tap, the last flick)")
    if "transition push" in output:
        problems.append("a row opened")
    if not any(x > 0 for x, _, _, _ in springs):
        problems.append("the pull at the top drew the list no way past it (no spring)")
    problems += [f"a spring from {x} px ran {ms} ms: never settled" for x, _, ms, _ in springs
                 if ms >= SPRING_MS]
    rates = [(f"coast {v} px/s", int(frames) * 1000 // int(ms))
             for v, _, ms, frames, end in coasts if int(ms) >= 500 and not end]
    rates += [(f"spring from {x} px", frames * 1000 // ms) for x, _, ms, frames in springs
              if ms >= 250]
    problems += [f"{what} at {fps} fps" for what, fps in rates if fps < FLICK_FPS]
    if len(coasts) < 3:
        problems.append(f"{len(coasts)} coasts ended of 3 or more")
    far = max((abs(o) for _, o, _, _ in springs), default=0)
    note = ("; coasts and springs at " + ", ".join(f"{fps}" for _, fps in rates) + " fps"
            f"; {len(springs)} springs, at most {far} px past an end")
    return note, problems


@scenario("fm-station", suite="soak", area="fm", weight=1, needs={"fm"})
def fm_station(step: StepContext) -> Outcome:
    """The radio screen on the workspace's reference station ([fm] station
    in kHz, pi its RDS PI): tuned there with the station's PI decoded, which
    proves the tuner's reference clock (fm-radio.md); on Line In, when it
    runs, the monitor at 0 dB without an ADC overload wrap (fmcheck)"""
    conf = step.target.ws.section("fm")
    khz, pi = conf.integer("station", 0), conf.string("pi", "").lower()
    if not khz:
        return Outcome(note="skipped: no [fm] station in the workspace", skipped=True)
    # read before the backlight goes off, which leaves the RSSI unread
    b = boot(step, 40, "12000",
             settings={**WIRED, "volume": "0", "sh": f"radio {khz}", "then": "fmstat"})
    out = b.outcome
    if out.lost:
        return out
    if not (m := FMSTAT.search(out.output)):
        out.problems.append("no fmstat line")
        return out
    _, present, tuned, stereo, rssi, _, got, name = m.groups()
    out.note = f"rssi {rssi}, stereo {stereo}, pi {got} {name.strip()!r}"
    if present != "1" or tuned != "1":
        out.problems.append(f"not tuned to {khz} kHz (present {present}, tuned {tuned})")
    if pi and got != pi:
        out.problems.append(f"RDS PI {got} at {khz} kHz, not {pi}: the reference clock?")
    if linein.running(directory := linein.directory(step.target.ws)):
        x, rate = linein.recording(directory, b.t0, b.t1, floor_dbfs=fmcheck.FM_FLOOR_DBFS)
        if not rate:
            out.problems.append("no radio on Line In")
            return out
        c = fmcheck.check_frames(x, rate)
        out.note += f"; Line In {c.seconds:.0f} s, peak {c.peak_dbfs:.1f} dBFS"
        if c.wraps:
            out.problems.append(f"{c.wraps} overload wraps (at {c.wrap_times} s)")
    return out


@scenario("fm-scan", suite="soak", area="fm", weight=1, needs={"fm"})
def fm_scan(step: StepContext) -> Outcome:
    """The tuner's station test across the band (the shell's fmscan, the FM
    screen's preset scan): it finds the workspace's reference station ([fm]
    station, kHz). With [fm] stations, the local stations in kHz, it finds
    those and only those; without, no more than 40 (a test that passes
    anything). A wrong reference clock finds none (fm-radio.md)"""
    conf = step.target.ws.section("fm")
    khz = conf.integer("station", 0)
    if not khz:
        return Outcome(note="skipped: no [fm] station in the workspace", skipped=True)
    local = set(conf.integers("stations", []))
    b = boot(step, 60, "8000", settings={**WIRED, "sh": f"radio {khz}", "then": "fmscan"})
    out = b.outcome
    if out.lost:
        return out
    if not FMSCAN_DONE.search(out.output):
        out.problems.append("no fmscan result")
        return out
    found = [int(f) for f in FMSCAN.findall(out.output)]
    out.note = f"{len(found)} stations: " + " ".join(f"{f / 1000:g}" for f in found)
    if khz not in found:
        out.problems.append(f"the reference station {khz} kHz not found: the reference clock?")
    if local:
        if missing := sorted(local - set(found) - {khz}):
            out.problems.append(f"not found: {missing}")
        if extra := sorted(set(found) - local - {khz}):
            out.problems.append(f"found off the station list: {extra}")
    elif len(found) > FM_SCAN_MAX:
        out.problems.append(f"{len(found)} stations: the station test passes anything?")
    return out


@scenario("games", suite="soak", area="plugins", weight=1)
def games(step: StepContext) -> Outcome:
    """One of the player's games (Target.games, in turn by step), run from
    the shell at boot and played by its script, which quits it with the
    player's keys: the plugin returns PLUGIN_OK (a game that the keys
    cannot leave is a keymap bug) and the log stays clean"""
    t = step.target
    if not t.games:
        return Outcome(note=f"skipped: {t.name} lists no games", skipped=True)
    rock, script = sorted(t.games.items())[(step.index - 1) % len(t.games)]
    path = f"{ROCKS}/{rock}"
    b = boot(step, GAME_S, script, settings={"sh": f"run {path}"})
    out = b.outcome
    out.note = rock
    if out.lost:
        return out
    run = re.escape(f"run {path}")      # dev_shell.c ui_run_request's lines
    rc = re.search(rf"^{run}: rc (-?\d+)$", out.output, re.M)
    if not re.search(rf"^{run}$", out.output, re.M):
        out.problems.append("the game did not start")
    elif not rc:
        out.problems.append("did not quit with the player's keys (a keymap bug?)")
    elif rc.group(1) != "0":
        out.problems.append(f"returned {rc.group(1)}, not PLUGIN_OK")
    return out


PAD_ROCK = f"{ROCKS}/games/padsnake.rock"
# What Target.pad_keys taps on the pad, as the pad logs it held (OSP_*):
# down, left, up, right, A, the power key
PAD_HELD = ("002", "004", "001", "008", "010", "100")


@scenario("pad", suite="soak", area="plugins", weight=1, needs={"touch"})
def pad(step: StepContext) -> Outcome:
    """The on-screen pad (Target.pad_keys) under Snake from the shell at
    boot: the script taps the d-pad's four arms, A and the power key on the
    pad, resumes from the menu the power key opens, and leaves Snake with
    the player's keys. The pad logs each control it shows held, goes off
    for the menu and comes back after it, and Snake returns PLUGIN_OK"""
    t = step.target
    if not t.pad_keys:
        return Outcome(note=f"skipped: {t.name} has no pad key script", skipped=True)
    b = boot(step, GAME_S, t.pad_keys, settings={"sh": f"run {PAD_ROCK}"})
    out = b.outcome
    if out.lost:
        return out
    if not re.search(r"^padgame: ", out.output, re.M):
        out.note = "skipped: this build has no pad game"
        out.skipped = True
        return out
    if not re.search(r"^padgame: on \d+$", out.output, re.M):
        out.problems.append("the pad did not come on")
    lines = [f"held {h}" for h in PAD_HELD] + ["back", "off"]
    out.problems += [f"no \"padgame: {line}\"" for line in lines
                     if not re.search(rf"^padgame: {line}$", out.output, re.M)]
    # Snake's start menu, the power key's and Back's: a dead power key
    # leaves two
    menus = len(re.findall(r"^padgame: menu$", out.output, re.M))
    if menus < 3:
        out.problems.append(f"{menus} menus with the pad off, not 3: the power key?")
    run = re.escape(f"run {PAD_ROCK}")
    rc = re.search(rf"^{run}: rc (-?\d+)$", out.output, re.M)
    if not rc:
        out.problems.append("Snake did not return")
    elif rc.group(1) != "0":
        out.problems.append(f"Snake returned {rc.group(1)}, not PLUGIN_OK")
    return out


CLOCK_ROCK = f"{ROCKS}/apps/clock.rock"
# The Clock app's log lines (apps/plugins/clockapp, CLOG) the key script must
# bring: each tool's screen, the stopwatch run, the leave
CLOCK_LINES = ("screen stopwatch", "sw start", "sw stop", "screen timer", "screen alarms",
               "screen game", "leave back")


@scenario("clock", suite="soak", area="plugins", weight=1)
def clock(step: StepContext) -> Outcome:
    """The Clock app (Target.clock_keys) from the shell at boot: the script
    opens each tool and the face (Set the time while the time is unset)
    from the dashboard, starts and stops the stopwatch, and leaves Clock
    with the player's keys; every screen logs, and the plugin returns
    PLUGIN_OK. A touch player's script may pull the Now Playing sheet down
    from the top and push it back: the sheet must close again"""
    t = step.target
    if not t.clock_keys:
        return Outcome(note=f"skipped: {t.name} has no Clock key script", skipped=True)
    b = boot(step, GAME_S, t.clock_keys, settings={"sh": f"run {CLOCK_ROCK}"})
    out = b.outcome
    if out.lost:
        return out
    run = re.escape(f"run {CLOCK_ROCK}")
    if not re.search(rf"^{run}$", out.output, re.M):
        out.problems.append("Clock did not start")
        return out
    if not re.search(r"^clock: screen dash$", out.output, re.M):
        # the stock clock plugin of builds before the Clock app logs nothing
        out.note = "skipped: this build's clock.rock is not the Clock app"
        out.skipped = True
        return out
    out.problems += [f"no \"clock: {line}\""
                     for line in CLOCK_LINES
                     if not re.search(rf"^clock: {line}$", out.output, re.M)]
    if not re.search(r"^clock: screen (face|settime)$", out.output, re.M):
        out.problems.append("the dashboard's time opened neither the face nor Set the time")
    sheets = len(re.findall(r"^clock: screen np$", out.output, re.M))
    closes = len(re.findall(r"^clock: np (close|wps|home)$", out.output, re.M))
    if closes < sheets:
        out.problems.append("the Now Playing sheet did not close")
    rc = re.search(rf"^{run}: rc (-?\d+)$", out.output, re.M)
    if not rc:
        out.problems.append("Clock did not return (a keymap bug?)")
    elif rc.group(1) != "0":
        out.problems.append(f"Clock returned {rc.group(1)}, not PLUGIN_OK")
    return out


@scenario("fm-record", suite="soak", area="record", weight=1, needs={"fm", "storage"})
def fm_record(step: StepContext) -> Outcome:
    """The radio recorded: on the workspace's reference station the shell's
    rec takes 10 s of FM to a WAV in the dev folder without warnings; on the
    card the file holds that long, at the radio's level, without an ADC
    overload wrap (fmcheck); then it is removed"""
    t = step.target
    khz = t.ws.section("fm").integer("station", 0)
    if not khz or not t.dev_dir:
        return Outcome(note="skipped: no [fm] station in the workspace, or no dev_dir",
                       skipped=True)
    b = boot(step, 50, "12000", settings={**WIRED, "volume": "0", "sh": f"radio {khz}",
                                          "then": f"rec {FM_RECORD_S} {FM_RECORD_NAME}"})

    def judge(wav: Path, recorded: float, out: Outcome) -> None:
        c = recording_checked(wav, recorded, out)
        if c.rms_dbfs < fmcheck.FM_FLOOR_DBFS:
            out.problems.append(f"the recording is quiet (RMS {c.rms_dbfs:.1f} dBFS): "
                                "no radio in it?")
    return recording_judged(step, b.outcome, FM_RECORD_NAME, judge)


@scenario("mic-record", suite="soak", area="record", weight=1, needs={"mic", "storage"})
def mic_record(step: StepContext) -> Outcome:
    """The mic records: the shell's rec takes 12 s from the mic (mono) to a
    WAV in the dev folder without warnings; on the card the file holds that
    long, without an overload wrap, its noise over a dead input's (a mic
    without its bias, another input). Then the file is removed"""
    t = step.target
    if not t.dev_dir:
        return Outcome(note="skipped: no dev_dir", skipped=True)
    b = boot(step, 40, settings={**WIRED,
                                 "sh": f"rec {MIC_RECORD_S} {MIC_RECORD_NAME} mic mono"})

    def judge(wav: Path, recorded: float, out: Outcome) -> None:
        c = recording_checked(wav, recorded, out)
        if c.rms_dbfs < MIC_FLOOR_DBFS:
            out.problems.append(f"the recording is quiet (RMS {c.rms_dbfs:.1f} dBFS): "
                                "the mic unpowered, or another input?")
    return recording_judged(step, b.outcome, MIC_RECORD_NAME, judge)


def recording_checked(wav: Path, recorded: float, out: Outcome) -> fmcheck.FmCheck:
    """WAV's levels as OUT's note; problems for a length off the RECORDED
    seconds and for overload wraps"""
    c = fmcheck.check(wav)
    out.note = f"{c.seconds:.1f} s, RMS {c.rms_dbfs:.1f} dBFS, peak {c.peak_dbfs:.1f} dBFS"
    if abs(c.seconds - recorded) > 1:
        out.problems.append(f"the file holds {c.seconds:.1f} s of the {recorded:.1f} s recorded")
    if c.wraps:
        out.problems.append(f"{c.wraps} overload wraps (at {c.wrap_times} s)")
    return c


def recording_judged(step: StepContext, out: Outcome, name: str,
                     judge: Callable[[Path, float, Outcome], None]) -> Outcome:
    """After a boot whose shell recorded NAME.wav into the dev folder: the
    recording finished without warnings, and JUDGE(the file on the card, the
    seconds the log says were recorded, OUT) passes. The file is removed, or
    kept beside the step's files when anything failed"""
    if out.lost:
        return out
    t = step.target
    out.problems += [ln for ln in out.output.splitlines() if ln.startswith("rec: warnings")]
    if not (done := REC_DONE.search(out.output)):
        out.problems.append("no recording finished (sh: rec)")
        return out
    try:
        with (t.mass_storage(STORAGE_S, suite(step).image) as dev,
              card.mounted(dev) as mp):
            wav = mp / t.dev_dir.strip("/") / f"{name}.wav"
            judge(wav, int(done[1]) / 1000, out)
            if out.problems:                    # kept to look at
                shutil.move(wav, step.path(".wav"))
            else:
                wav.unlink()
    except (ArbError, OSError, ValueError, EOFError, wave.Error) as e:
        out.problems.append(f"the recording on the card: {e}")
    return out


# ---------------------------------------------------------------- the command

@command("soak", help="boot after boot with random scenarios until a deadline", args=[
             arg("image", type=Path, help="the dev build's rockbox.elf"),
             arg("out", type=Path, help="run directory: steps.jsonl, NNN-name.txt|png"),
             arg("--hours", type=float), arg("--until", metavar="HH:MM"),
             arg("--only", help="comma-separated scenarios"),
             arg("--weights", default="", help="name=weight,... overriding the defaults"),
             arg("--seed", type=int),
             arg("--shots", action="store_true",
                 help="a contact sheet (framebuffer + webcam) per step"),
             arg("--set", dest="settings", action="append", default=[], metavar="KEY=VALUE",
                 help="a run setting for every boot, as `run --set` (e.g. a fixed volume, "
                 "so that no step's keys carry a volume change into the next)"),
             arg("--expect", action="append", default=[], metavar="REGEX",
                 help="a line every boot's log must have (e.g. a driver's start-up "
                 "report), whatever the step; boots counted by the player's boot line"),
         ])
def soak_cmd(ctx: Context, args: Namespace) -> int:
    s = SoakSuite(ctx.t, args.image, args.shots, parse_settings(args.settings),
                  tuple(args.expect))
    seed = args.seed if args.seed is not None else int(datetime.now().timestamp())
    weights = {k: int(v) for k, _, v in (w.partition("=") for w in args.weights.split(",") if w)}
    steps = engine.run(s, engine.RunSettings(
        args.out, engine.deadline(args.hours, args.until), seed,
        args.only.split(",") if args.only else None, weights),
        echo=lambda line: print(line, flush=True))
    if not steps:
        print("no steps ran", file=sys.stderr)
    return 0 if steps and all(x.ok for x in steps) else 1
