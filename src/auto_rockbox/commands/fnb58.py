"""`arb fnb58`: the FNIRSI FNB58 USB power meter, read over its data port."""

from __future__ import annotations

import signal
import sys
import time
from argparse import Namespace
from datetime import UTC, datetime, timedelta
from datetime import time as clock_time
from pathlib import Path
from types import FrameType

from .. import fnb58, registry, usbport
from ..lock import DeviceBusy, DeviceLock, lease
from ..registry import Context, arg, command, group

group("fnb58", help="the FNB58 USB power meter: read it, log a player's VBUS draw")


def _interrupt(signum: int, frame: FrameType | None) -> None:
    raise KeyboardInterrupt


def _lease(ctx: Context, player: str | None) -> DeviceLock:
    """The meter's lease, naming PLAYER as the one on the meter: while it is
    held, the target whose `player` (default: its name) is PLAYER, in any
    workspace, has the meter's USB port ([fnb58] port)"""
    if player is not None:
        here = {t(ctx.ws).player for t in registry.targets().values()}
        if player not in here:
            print(f"note: no target here is player {player} ({', '.join(sorted(here))}); "
                  "another workspace's may be", file=sys.stderr)
        if usbport.meter(ctx.ws) is None:
            print(f"note: no [fnb58] port, so {player}'s USB port stays its own",
                  file=sys.stderr)
    return lease(usbport.METER, player=player)


def read(ctx: Context, args: Namespace) -> int:
    """One mean over SECONDS (default 1): voltage, current, power, D+/D-,
    temperature. Holds the fnb58 lease while it reads (naming --player)."""
    try:
        with _lease(ctx, args.player), fnb58.Meter() as m:
            n = max(1, round(args.seconds / fnb58.SAMPLE_S))
            got = [s for s, _ in zip(m.samples(), range(n), strict=False)]
    except (fnb58.MeterError, DeviceBusy) as e:
        print(f"arb fnb58 read: {e}", file=sys.stderr)
        return 1
    v = sum(s.volts for s in got) / len(got)
    ma = sum(s.amps for s in got) / len(got) * 1e3
    mw = sum(s.volts * s.amps for s in got) / len(got) * 1e3
    last = got[-1]
    print(f"{m.model}: {v:.4f} V {ma:.2f} mA {mw:.1f} mW (mean of {len(got)} samples); "
          f"D+ {last.dp:.3f} V D- {last.dn:.3f} V; {last.temp_c:.1f} C")
    return 0


def log(ctx: Context, args: Namespace) -> int:
    """Logs the meter to CSV under [fnb58] dir (default analysis/fnb58),
    named by the start time and LABEL: a row a second (means, current range,
    running mAh and mWh), or every sample with --raw. A summary (.json beside
    it) gives the mean draw, charge, energy, bad packets and how far host time
    ran ahead of sample time (lost packets). Ctrl-C, SIGTERM or the meter
    staying away past --reopen stops it cleanly; a loss shows as a gap in
    the rows' UTC stamps and in the summary's reopens. --wait: for an
    unattended start, wait that long for the meter to appear; with
    --after-replug, for it to come back from a power-cycle (this meter's
    stream starts only once per power-up). --until: stop at that local
    time. Holds the fnb58 lease throughout, naming --player: the player on
    the meter, whose tools then find it on the meter's port ([fnb58] port)."""
    out_dir = ctx.ws.section("fnb58").path("dir", "analysis/fnb58")
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    path = args.out or out_dir / f"{stamp}{'-' + args.label if args.label else ''}.csv"
    stop_at = None
    if args.until:
        end = datetime.combine(datetime.now().date(), args.until)
        if end <= datetime.now():
            end += timedelta(days=1)
        stop_at = time.monotonic() + (end - datetime.now()).total_seconds()
    not_at = None
    if args.after_replug and (not_at := fnb58.address()):
        print(f"waiting for the FNB58 to come back from a replug (now at {not_at})",
              flush=True)
    signal.signal(signal.SIGTERM, _interrupt)
    try:
        with (_lease(ctx, args.player), fnb58.Meter(args.wait, args.reopen, not_at) as m,
              path.open("w", newline="") as f):
            print(f"{m.model} -> {path}", flush=True)
            s = fnb58.record(m.samples(), f, every_s=args.every, seconds=args.seconds,
                             stop_at=stop_at,
                             raw=args.raw, progress=lambda line: print(line, flush=True),
                             progress_s=args.progress)
            s.model, s.crc_errors, s.reopens = m.model, m.crc_errors, m.reopens
    except (fnb58.MeterError, DeviceBusy) as e:
        print(f"arb fnb58 log: {e}", file=sys.stderr)
        return 1
    fnb58.write_summary(path.with_suffix(".json"), s)
    print(s.line())
    return 0


PLAYER_ARG = arg("--player", metavar="NAME",
                 help="the player on the meter (a target's `player`, default its name): "
                      "its USB port is [fnb58] port meanwhile")

command("fnb58 read", target=False, help="one mean reading", args=[
    PLAYER_ARG,
    arg("seconds", nargs="?", type=float, default=1.0, help="seconds to average (default 1)"),
])(read)

command("fnb58 log", target=False, help="log to CSV until stopped", args=[
    PLAYER_ARG,
    arg("--label", default="", help="added to the file name (e.g. m7-stock)"),
    arg("--seconds", type=float, help="stop after this much sample time"),
    arg("--until", type=clock_time.fromisoformat,
        help="stop at this local time (HH:MM, the next one to come)"),
    arg("--every", type=float, default=1.0, help="seconds per row (default 1)"),
    arg("--raw", action="store_true", help="a row per sample (100 a second)"),
    arg("--progress", type=float, default=60.0, help="seconds between status lines"),
    arg("--wait", type=float, default=0.0, help="seconds to wait for the meter to appear"),
    arg("--after-replug", action="store_true",
        help="open the meter only once it has been replugged (power-cycled)"),
    arg("--reopen", type=float, default=600.0,
        help="seconds to wait for a lost meter to come back (default 600; 0: stop)"),
    arg("--out", type=Path, help="CSV path instead"),
])(log)
