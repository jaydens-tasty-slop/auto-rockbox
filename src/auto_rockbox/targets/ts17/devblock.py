"""The dev block: run config and log ring in the last 4 KiB of the 16 KiB SRAM
block at 0x01140000, which a reset into download mode leaves alone. The
layout is shared with the dev build (firmware/target/arm/lark/dev-lark.c).

    +0x000  run config, written by the host before a run, consumed once:
            magic "TSDC", then "key=value" lines and a NUL (devlog.h,
            apps/dev_shell.c)
    +0x200  log header, written by the image: magic "TSLG", total bytes
            ever written, ring size, 0; the ring follows
    end-20  the last tick's crumb (Crumb)
"""

from __future__ import annotations

import re
import struct
from collections.abc import Callable, Mapping
from dataclasses import dataclass

from .adfu import Ts17Error

DEV_BLOCK = 0x01143000
DEV_BLOCK_SIZE = 0x1000
CFG = DEV_BLOCK
CFG_MAGIC = 0x43445354          # "TSDC"
LOG = DEV_BLOCK + 0x200
CFG_TEXT = LOG - CFG - 4        # the config's lines and their NUL
VOLUME_DB = (-72, 0)            # the setting's range (lark_codec.h)
LOG_MAGIC = 0x474C5354          # "TSLG"
LOG_HEADER = 0x10               # the ring follows the header
EMPTY_LOG_HEADER = bytes(12)    # written before a launch: the image starts a fresh log
CRUMB_MAGIC = 0x43545354        # "TSTC"
CRUMB_SIZE = 20                 # magic, tick, pc, lr, in_handler (dev-lark.c struct dev_crumb)
CRUMB = DEV_BLOCK + DEV_BLOCK_SIZE - CRUMB_SIZE   # every tick rewrites it; cleared at launch
RING_BYTES = CRUMB - LOG - LOG_HEADER   # dev-lark.c RING_BYTES
LAUNCH_TOKEN = 0x4E55524C       # "LRUN" in r0: started by the host, not the boot chain
DEFAULT_RETURN_S = 90           # the image's return time when it finds no config
RETURN_LINE = "returning to download mode at tick"

# The run settings the image takes (apps/dev_shell.c, dev-lark.c), as
# accepted values; None takes any
SETTINGS: Mapping[str, tuple[str, ...] | None] = {
    "trace": ("0", "1"),        # a thread dump before the return
    "volume": None,             # dB, set at boot (and so kept from step to step)
    "bluetooth": ("off", "card"),   # off for this boot, or as the card's settings say
    "usb": ("0", "1", "storage"),   # USB with the dev shell (charge only), or mass storage
    "play": None, "ls": None, "monitor": None, "sdlog": ("0", "1"),
    "poweroff": ("1", "real"),     # dev_boot: 1 a dry run (power_off() returns), real off
    "crash": ("udf", "panic"),
    "sdtest": None, "sh": None,     # dev_boot: an SD write/read check, shell commands
    "then": None,                   # shell commands once the key script is done
    "memtest": None,                # dev_boot: KiB of the buffer heap written and read back
    "speaker": ("0",),              # the TS28's amplifier held off for the boot (audio-ts28.c)
}


def check_settings(settings: Mapping[str, str]) -> None:
    """A run's --set SETTINGS, refused before any device call when the image
    would not take them"""
    for k, v in settings.items():
        if k not in SETTINGS:
            raise Ts17Error(f"--set {k}: ts17 has no such run setting; it takes "
                            + ", ".join(sorted(SETTINGS)))
        allowed = SETTINGS[k]
        if allowed is not None and v not in allowed:
            raise Ts17Error(f"--set {k}={v}: one of {'|'.join(allowed)}")
        if k == "volume":
            lo, hi = VOLUME_DB
            if not v.lstrip("-").isdigit() or not lo <= int(v) <= hi:
                raise Ts17Error(f"--set volume={v}: whole dB, {lo}..{hi}")


def run_config(lines: Mapping[str, str]) -> bytes:
    """The config block for LINES (Target.run_config)"""
    text = "".join(f"{k}={v}\n" for k, v in lines.items()).encode()
    if len(text) >= CFG_TEXT:
        raise Ts17Error(f"run config over {CFG_TEXT - 1} bytes (a long key script?)")
    return struct.pack("<I", CFG_MAGIC) + text.ljust(CFG_TEXT, b"\0")


def ring_size(header: bytes) -> tuple[int, int]:
    """(total, size) from a log header; a missing or bad header is an error"""
    magic, total, size = struct.unpack_from("<III", header)
    if magic != LOG_MAGIC or size != RING_BYTES:
        raise Ts17Error(f"no dev log at {LOG:#010x} (no image ran since the "
                        "header was cleared, or it is not a dev build)")
    return total, size


@dataclass(frozen=True)
class Crumb:
    """Where the image's last tick found the CPU"""

    tick: int
    pc: int
    lr: int
    in_handler: bool            # the tick preempted another handler


def crumb(raw: bytes) -> Crumb | None:
    """The last tick's record, or None (no image with one ran since launch)"""
    magic, tick, pc, lr, handler = struct.unpack("<IIIII", raw)
    return Crumb(tick, pc, lr, bool(handler)) if magic == CRUMB_MAGIC else None


# A fault as dev-lark.c's lark_dev_fault() logs it, then its stack's returns
FAULT_LINE = re.compile(r"^FAULT (\d+): pc ([0-9a-f]{8}) lr ([0-9a-f]{8}) .*?"
                        r"cfsr ([0-9a-f]{8}) hfsr ([0-9a-f]{8})", re.MULTILINE)
FAULT_STACK = re.compile(r"^fault stack:((?: [0-9a-f]{8})*)$", re.MULTILINE)
EXCEPTIONS = {2: "NMI", 3: "HardFault", 4: "MemManage", 5: "BusFault",
              6: "UsageFault", 11: "SVCall", 12: "DebugMonitor", 14: "PendSV",
              15: "SysTick"}
# ARMv7-M's CFSR: MemManage (bits 0-7), BusFault (8-15), UsageFault (16-31)
CFSR_BITS = {0: "IACCVIOL", 1: "DACCVIOL", 3: "MUNSTKERR", 4: "MSTKERR",
             5: "MLSPERR", 7: "MMARVALID", 8: "IBUSERR", 9: "PRECISERR",
             10: "IMPRECISERR", 11: "UNSTKERR", 12: "STKERR", 13: "LSPERR",
             15: "BFARVALID", 16: "UNDEFINSTR", 17: "INVSTATE", 18: "INVPC",
             19: "NOCP", 24: "UNALIGNED", 25: "DIVBYZERO"}
HFSR_FORCED = 1 << 30           # a configurable fault escalated to HardFault


def fault_notes(text: str, names: Callable[[list[int]], list[str]]) -> str:
    """Each fault the log holds, readable: what it was (the exception and
    CFSR's bits) and where (pc, lr and the stacked returns as NAMES gives
    them, function and line)"""
    out = []
    for m in FAULT_LINE.finditer(text):
        vector, pc, lr = int(m[1]), int(m[2], 16), int(m[3], 16)
        cfsr, hfsr = int(m[4], 16), int(m[5], 16)
        stack = FAULT_STACK.search(text, m.end())
        returns = [int(a, 16) for a in stack[1].split()] if stack else []
        where = names([pc, lr & ~1, *returns])
        kind = EXCEPTIONS.get(vector, f"IRQ {vector - 16}" if vector >= 16 else "?")
        bits = " ".join(n for b, n in CFSR_BITS.items() if cfsr >> b & 1)
        out.append(f"fault: {kind}{' (escalated)' if hfsr & HFSR_FORCED else ''}"
                   f"{', ' + bits if bits else ''}")
        out.append(f"  pc {pc:08x} {where[0]}")
        out.append(f"  lr {lr:08x} {where[1]}")
        out += [f"  <- {a:08x} {w}" for a, w in zip(returns, where[2:], strict=True)]
    return "".join(line + "\n" for line in out)


def log_text(total: int, ring: bytes) -> str:
    """The ring unwrapped, oldest first, and a last line saying how much was
    logged and whether older lines are lost"""
    size = len(ring)
    if total <= size:
        text = ring[:total]
    else:
        start = total % size
        text = ring[start:] + ring[:start]
    s = text.decode("latin-1")
    if s and not s.endswith("\n"):
        s += "\n"
    return s + f"-- {total} bytes logged{' (ring wrapped)' if total > size else ''}\n"
