"""The YP4's own commands in download mode: the payload's view, words, PMU
registers, ROM routines and resets."""

from __future__ import annotations

import time
from argparse import Namespace
from pathlib import Path

from ...registry import Context, arg, command
from . import Yp4
from .rom import (
    PMU_REASON_HI,
    PMU_REASON_LO,
    PMU_RESET,
    DeviceError,
    Op,
    build_firm,
    rom_device,
    wait_rom,
)

YP4 = {"yp4"}


def _yp4(ctx: Context) -> Yp4:
    t = ctx.t
    if not isinstance(t, Yp4):
        raise TypeError(f"{t.name}: not a YP4")
    return t


def num(s: str) -> int:
    return int(s, 0)


@command("state", help="the payload's view (MSP, IPSR, VTOR, ...) and the boot reason",
         target=YP4)
def state(ctx: Context, args: Namespace) -> int:
    with _yp4(ctx).session() as rom:
        info = rom.info()
        hi, lo, f20 = (rom.pmu_read(i) for i in (PMU_REASON_HI, PMU_REASON_LO, PMU_RESET))
    print(" ".join(f"{n}={v:#x}" for n, v in info.items()))
    print(f"pmu13={hi:#x} pmu14={lo:#x} pmu20={f20:#x} reason={((hi & 3) << 1) | (lo & 1)}")
    return 0


@command("resident", help="run one op of the payload already in SRAM, with no staging "
         "(no NOR write): info, read32 ADDR, write32 ADDR VALUE, pmu_read I, pmu_write I V, "
         "boot, reset_to_rom, call FN", target=YP4,
         args=[arg("op", choices=[o.name.lower() for o in Op]),
               arg("a", type=num, nargs="*", help="a0 and a1")])
def resident(ctx: Context, args: Namespace) -> int:
    if len(args.a) > 2:
        raise ValueError("at most two arguments")
    op = Op[args.op.upper()]
    with _yp4(ctx).session() as rom:
        r = rom.run_resident(op, *args.a)
    print(f"status {r.status!r}; " + " ".join(f"{w:#x}" for w in r.words[3:]))
    return 0


@command("r32", help="read a word", target=YP4, args=[arg("addr", type=num)])
def r32(ctx: Context, args: Namespace) -> int:
    with _yp4(ctx).session() as rom:
        print(hex(rom.read32(args.addr)))
    return 0


@command("w32", help="write a word (prints it read back)", target=YP4,
         args=[arg("addr", type=num), arg("value", type=num)])
def w32(ctx: Context, args: Namespace) -> int:
    with _yp4(ctx).session() as rom:
        print(hex(rom.write32(args.addr, args.value)))
    return 0


@command("pmu", help="read (or write, then read) a PMU register", target=YP4,
         args=[arg("index", type=num), arg("value", type=num, nargs="?")])
def pmu(ctx: Context, args: Namespace) -> int:
    with _yp4(ctx).session() as rom:
        if args.value is not None:
            rom.pmu_write(args.index, args.value)
        print(hex(rom.pmu_read(args.index)))
    return 0


@command("call", help="call a ROM routine (Thumb address) with up to three arguments",
         target=YP4, args=[arg("fn", type=num), arg("a", type=num, nargs="*")])
def call(ctx: Context, args: Namespace) -> int:
    if len(args.a) > 3:
        raise ValueError("at most three arguments")
    with _yp4(ctx).session() as rom:
        print(hex(rom.rom_call(args.fn, *args.a)))
    return 0


@command("read-ram", help="read SRAM through the ROM's own reader into a file", target=YP4,
         args=[arg("addr", type=num), arg("length", type=num), arg("out", type=Path)])
def read_ram(ctx: Context, args: Namespace) -> int:
    with _yp4(ctx).session() as rom:
        args.out.write_bytes(rom.read_ram(args.addr, args.length))
    return 0


@command("mkey", help="declare the M-key download mode (someone held M and plugged USB in): "
         "payload commands work again", target=YP4)
def mkey(ctx: Context, args: Namespace) -> int:
    rom = _yp4(ctx)._transport
    print(f"was: {rom.marker.read_text().strip()}" if rom.marker.exists() else "no marker")
    rom.marker.unlink(missing_ok=True)
    return 0


@command("rom", help="reset into a fresh download mode (boot reason 7)", target=YP4,
         args=[arg("seconds", type=float, nargs="?", default=30.0)])
def rom_cmd(ctx: Context, args: Namespace) -> int:
    t = _yp4(ctx)
    with t.session() as rom:
        old = rom.reset(Op.RESET_TO_ROM)
        print("reset sent")
        back = wait_rom(time.monotonic() + args.seconds, old, port=t.usb_port)
    print(f"download mode on {back.name} (device {back.devnum})" if back else "did not return")
    return 0 if back else 1


@command("boot", help="reset into the flashed firmware (clears the boot reason)", target=YP4)
def boot(ctx: Context, args: Namespace) -> int:
    with _yp4(ctx).session() as rom:
        rom.reset(Op.BOOT)
    print("reset sent")
    return 0


@command("wait", help="wait for a fresh download mode (after a reset), print how long it took",
         target=YP4, args=[arg("seconds", type=float, nargs="?", default=120.0)])
def wait(ctx: Context, args: Namespace) -> int:
    t = _yp4(ctx)
    t0 = time.monotonic()
    old = rom_device(t.usb_port)
    back = wait_rom(t0 + args.seconds, old, port=t.usb_port)
    if back is None:
        print(f"no fresh download mode in {args.seconds:.0f} s"
              + (" (the old one is still there)" if old and rom_device(t.usb_port) == old else ""))
        return 1
    t._transport.mark_boot_loader_mode(back)
    print(f"download mode on {back.name} (device {back.devnum}) after "
          f"{time.monotonic() - t0:.1f} s")
    return 0


# The watchdog through the ROM (Y4-F-0006, 0010, 0015): start(mode, selector,
# code), stop(); mode 0x2001 resets. The selector comes from two PMU-block
# ports, and a port bit is cleared first, as the boot loader does.
WDT_START = 0xBC90
WDT_STOP = 0xBCC4
WDT_RESET_MODE = 0x2001
PMU_SEL_HI = 0x400F7084
PMU_SEL_LO = 0x400F7088
PMU_D8 = 0x400F70D8


@command("watchdog", help="time the ROM watchdog: boot reason 7, start it with CODE, wait for "
         "the reset's download mode; stop it if none comes", target=YP4,
         args=[arg("code", type=num), arg("seconds", type=float, nargs="?", default=150.0)])
def watchdog(ctx: Context, args: Namespace) -> int:
    t = _yp4(ctx)
    with t.session() as rom:
        hi, lo = rom.pmu_read(PMU_REASON_HI), rom.pmu_read(PMU_REASON_LO)
        rom.pmu_write(PMU_REASON_LO, lo | 1)
        rom.pmu_write(PMU_REASON_HI, hi | 3)
        hi2, lo2 = rom.pmu_read(PMU_REASON_HI), rom.pmu_read(PMU_REASON_LO)
        if (hi2 & 3, lo2 & 1) != (3, 1):
            raise DeviceError(f"boot reason 7 did not stick: pmu13={hi2:#x} pmu14={lo2:#x}")
        d8 = rom.read32(PMU_D8)
        rom.write32(PMU_D8, d8 & ~2)
        sel = ((rom.read32(PMU_SEL_HI) << 8) & 0x1FFFF00) | (rom.read32(PMU_SEL_LO) & 0xFF)
        print(f"reason 7 set; d8 {d8:#x}; selector {sel:#x}; starting code {args.code:#x}")
        old = rom.device()
        t0 = time.monotonic()
        try:
            r = rom.rom_call(WDT_START, WDT_RESET_MODE, sel, args.code)
            print(f"start returned {r:#x}")
        except DeviceError as e:            # it reset before replying
            print(f"no reply ({e})")
        back = wait_rom(t0 + args.seconds, old, port=t.usb_port)
        if back:
            rom.mark_boot_loader_mode(back)
            print(f"reset: download mode on {back.name} (device {back.devnum}) after "
                  f"{time.monotonic() - t0:.1f} s")
            # The boot loader's mode takes no staging; the payload may still be
            # in SRAM: stop the watchdog through it if it survived the reset
            try:
                r = rom.run_resident(Op.CALL, WDT_STOP)
                print(f"resident payload answered: watchdog stopped ({r.value:#x})")
            except DeviceError as e:
                print(f"resident payload: {e}")
            return 0
        print(f"no reset in {args.seconds:.0f} s: stopping it, clearing the reason")
        rom.rom_call(WDT_STOP)
        rom.pmu_write(PMU_REASON_HI, hi)
        rom.pmu_write(PMU_REASON_LO, lo)
        rom.write32(PMU_D8, d8)
    return 1


INIT_ARG = arg("--init", action="store_true",
               help="send the ROM's init first (cold download mode)")


@command("layout", help="the boot header's partition table and the writable NOR",
         target=YP4, args=[INIT_ARG])
def layout(ctx: Context, args: Namespace) -> int:
    with _yp4(ctx).session() as rom:
        lay = rom.layout(init=args.init)
    print(f"table at {lay.table:#x}")
    for name, off, length in lay.entries:
        print(f"  {name:4} {off:#9x} + {length:#x}")
    lo, hi = lay.writable
    print(f"writable {lo:#x}..{hi:#x} (FIRM is the first entry)")
    return 0


@command("read-flash", help="read NOR through the ROM's own reader into a file", target=YP4,
         args=[arg("addr", type=num), arg("length", type=num), arg("out", type=Path),
               INIT_ARG])
def read_flash(ctx: Context, args: Namespace) -> int:
    with _yp4(ctx).session() as rom:
        args.out.write_bytes(rom.read_flash(args.addr, args.length, init=args.init))
    return 0


@command("crc", help="the ROM's CRC-16 of a NOR range", target=YP4,
         args=[arg("addr", type=num), arg("length", type=num), INIT_ARG])
def crc(ctx: Context, args: Namespace) -> int:
    with _yp4(ctx).session() as rom:
        print(f"{rom.flash_crc(args.addr, args.length, init=args.init):#06x}")
    return 0


@command("write-flash", help="write a file into the writable NOR (erase, program, CRC check)",
         target=YP4, args=[arg("blob", metavar="FILE@OFFSET"), INIT_ARG])
def write_flash(ctx: Context, args: Namespace) -> int:
    path, _, off = args.blob.rpartition("@")
    if not path:
        raise ValueError(f"{args.blob}: FILE@OFFSET")
    data = Path(path).read_bytes()
    with _yp4(ctx).session() as rom:
        rom.write_flash(int(off, 0), data, init=args.init)
    print(f"{len(data):#x} bytes at {int(off, 0):#x}, verified by the ROM's CRC")
    return 0


@command("recovery-check", help="flash the recovery check image as FIRM, boot it and wait "
         "for download mode (stock no longer boots afterwards)", target=YP4,
         args=[arg("--watchdog", type=num, metavar="CODE",
                   help="arm the watchdog (reset mode, this timeout code) and hang, "
                        "instead of resetting at once"),
               arg("--seconds", type=float, default=120.0), INIT_ARG])
def recovery_check(ctx: Context, args: Namespace) -> int:
    t = _yp4(ctx)
    image = build_firm(t.ws.build_dir / "arb" / t.name, t.conf.string("llvm", ""),
                       args.watchdog)
    with t.session() as rom:
        firm = rom.layout(init=args.init).firm
        rom.write_flash(firm, image, init=args.init)
        print(f"recovery check image ({len(image):#x} bytes) at FIRM {firm:#x}; booting it")
        old = rom.reset(Op.BOOT)
        t0 = time.monotonic()
        back = wait_rom(t0 + args.seconds, old, port=t.usb_port)
    if back is None:
        print(f"no download mode within {args.seconds:.0f} s: the YP4 needs M + USB")
        return 1
    print(f"back in download mode after {time.monotonic() - t0:.1f} s")
    return 0
