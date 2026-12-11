"""The SL6806 boot ROM's download mode (301a:2800) and the service payload run in it.

The ROM writes and reads SRAM and calls into it (smtlink_dump `chip 6806`:
its write_mem stages each <= 0xf0-byte piece in the ROM's command buffer and
copies it with a stub; the protocol follows Ilya Kurdyukov's smartlink_flash,
README Credits). Everything else (PMU registers, resets, ROM routines) is
done by a small Thumb payload (payload/svc.c), loaded again for every call,
so the host keeps no state on the device.

TODO(cleanup): the call/reply plumbing mirrors targets/yp3/rom.py; share it
once the SL6806 side has its NOR operations.
"""

from __future__ import annotations

import hashlib
import os
import struct
import subprocess
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass
from enum import IntEnum
from functools import cached_property
from pathlib import Path

from ... import usbport
from ...errors import ArbError
from ...usbport import Port
from ...workspace import ConfigError

ROM_VID, ROM_PID = 0x301A, 0x2800   # the boot ROM's download-mode device
ROM_ID = f"{ROM_VID:04x}:{ROM_PID:04x}"
ROM_SERIAL = "20220320000001"       # the SL6806 ROM's iSerial (the SL6801's differs)
SMTLINK_CHIP = "6806"               # smtlink_dump's chip selector

# Load address: above the boot loader (0x81fc00..0x83e870, Y4-F-0009), which
# is live when download mode was entered through it, and the ROM's own data
PAYLOAD_BASE = 0x8F0000
PAYLOAD_ENTRY = PAYLOAD_BASE | 1    # Thumb entry, run by exec_ret
ARGS = PAYLOAD_BASE + 0xC00         # struct svc_args {magic, op, a0, a1, a2, a3}
RESULT = PAYLOAD_BASE + 0xC40       # the 16-word reply, mirrored from the ROM's buffer
REPLY_BYTES = 64
SVC_MAGIC = 0x56533459              # "Y4SV": marks a request in ARGS
REPLY_MAGIC = 0x50523459            # "Y4RP": marks a reply in RESULT

PMU_REASON_HI = 0x13                # boot reason bits 2:1 in bits 1:0 (Y4-F-0003)
PMU_REASON_LO = 0x14                # boot reason bit 0 in bit 0
PMU_RESET = 0x20                    # bit 7: software reset

PAYLOAD_SOURCES = ("svc.c", "entry.S", "svc.ld")
PAYLOAD_CFLAGS = ("--target=arm-none-eabi", "-mcpu=cortex-m4", "-mthumb", "-Os",
                  "-ffreestanding", "-fno-builtin", "-nostdlib", "-Wall", "-Wextra",
                  f"-DBASE={PAYLOAD_BASE:#x}")


class Op(IntEnum):
    INFO = 0            # reply: caller MSP, IPSR, PRIMASK, CONTROL, VTOR, CPUID, ...
    READ32 = 1          # a0 = address
    WRITE32 = 2         # a0 = address, a1 = value; reply: read back
    PMU_READ = 3        # a0 = PMU index
    PMU_WRITE = 4       # a0 = PMU index, a1 = value (verified by reading back)
    BOOT = 5            # clear the boot reason, reset: the boot loader runs the firmware
    RESET_TO_ROM = 6    # boot reason 7, reset: the boot loader enters download mode
    CALL = 10           # a0 = Thumb function, a1..a3 = arguments; reply: its r0


class Status(IntEnum):
    OK = 0
    BAD_ARGS = 1
    PMU = 9


INFO_NAMES = ("msp", "ipsr", "primask", "control", "vtor", "cpuid", "desc", "reply_buf",
              "icsr", "iser0", "iser1", "syst_csr", "syst_rvr")


class DeviceError(ArbError):
    """The player did not answer as expected in download mode"""


def rom_device(port: str | None = None) -> Port | None:
    """The SL6806's ROM device, None if absent; another chip's ROM on PORT is
    refused (usbport.PortError). Unpinned: the one with the SL6806's serial
    (smtlink_dump then gets that device's port, never the first it finds)."""
    return usbport.find(ROM_VID, ROM_PID, port=port, serial=ROM_SERIAL)


def wait_rom(deadline: float, previous: Port | None = None, *,
             port: str | None = None) -> Port | None:
    """Until the ROM device other than PREVIOUS is present, accessible and
    stable for three polls (a fresh device can vanish while the ROM
    re-enumerates, and udev grants access a moment after it appears)"""
    stable, last = 0, None
    while time.monotonic() < deadline:
        cur = rom_device(port)
        if cur and cur != previous:
            ok = cur == last and os.access(cur.node, os.R_OK | os.W_OK)
            stable = stable + 1 if ok else 0
            if stable >= 3:
                return cur
        else:
            stable = 0
        last = cur
        time.sleep(0.1)
    return None


def build_payload(out: Path, llvm: str = "") -> Path:
    """The payload binary in OUT, rebuilt when its sources or flags change.
    LLVM is the prefix of clang, ld.lld and llvm-objcopy ("" for PATH)."""
    src = Path(__file__).with_name("payload")
    digest = hashlib.sha256(repr((PAYLOAD_CFLAGS, llvm)).encode())
    for name in PAYLOAD_SOURCES:
        digest.update((src / name).read_bytes())
    binary, stamp = out / "svc.bin", out / "svc.stamp"
    if binary.exists() and stamp.exists() and stamp.read_text() == digest.hexdigest():
        return binary
    out.mkdir(parents=True, exist_ok=True)
    steps = [
        [f"{llvm}clang", *PAYLOAD_CFLAGS, "-c", str(src / "svc.c"), "-o", str(out / "svc.o")],
        [f"{llvm}clang", *PAYLOAD_CFLAGS, "-c", str(src / "entry.S"), "-o", str(out / "entry.o")],
        [f"{llvm}ld.lld", "-T", str(src / "svc.ld"), f"--defsym=BASE={PAYLOAD_BASE:#x}",
         "--gc-sections", str(out / "entry.o"), str(out / "svc.o"), "-o", str(out / "svc.elf")],
        [f"{llvm}llvm-objcopy", "-O", "binary", "--only-section=.text", str(out / "svc.elf"),
         str(binary)],
    ]
    for argv in steps:
        try:
            subprocess.run(argv, check=True, capture_output=True, text=True)
        except FileNotFoundError as e:
            raise ConfigError(f"llvm: {argv[0]} not found (the payload needs clang, ld.lld "
                              "and llvm-objcopy)") from e
        except subprocess.CalledProcessError as e:
            raise DeviceError(f"payload build failed: {e.stderr.strip()}") from e
    stamp.write_text(digest.hexdigest())
    return binary


@dataclass(frozen=True)
class Reply:
    status: Status | int
    words: tuple[int, ...]          # the 16 reply words; results from words[3]

    @property
    def value(self) -> int:
        return self.words[3]


class Rom:
    """Payload calls through smtlink_dump to the SL6806 ROM device on the USB
    port PORT() gives (the target's usb_port now). Not locked: callers hold
    the target's device lock around a whole conversation."""

    def __init__(self, smtlink: Path, payload: Callable[[], Path],
                 port: Callable[[], str | None]) -> None:
        self.tool = smtlink
        self._build = payload
        self._port = port
        self._tmp = tempfile.TemporaryDirectory(prefix="arb-yp4-")
        self.tmp = Path(self._tmp.name)

    @cached_property
    def payload(self) -> Path:
        return self._build()

    def device(self) -> Port:
        """The SL6806's ROM device, refusing anything else"""
        port = self._port()
        dev = rom_device(port)
        if dev is None:
            raise DeviceError(f"no SL6806 download-mode device ({ROM_ID} serial {ROM_SERIAL})"
                              + (f" on USB port {port}" if port else "")
                              + ": hold M and connect USB")
        return dev

    def smtlink(self, *cmds: str | int | Path, timeout: float = 20.0,
                usb_timeout_ms: int | None = None) -> str:
        argv = [str(self.tool), "--id", ROM_ID, "--wait", "1", "--port", self.device().name,
                "chip", SMTLINK_CHIP]
        if usb_timeout_ms:
            argv += ["timeout", str(usb_timeout_ms)]
        argv += [str(c) for c in cmds]
        try:
            p = subprocess.run(argv, capture_output=True, timeout=timeout, text=True,
                               check=False)
        except subprocess.TimeoutExpired as e:
            raise DeviceError(f"smtlink timeout: {' '.join(map(str, cmds))[:120]}") from e
        if p.returncode:
            raise DeviceError(f"smtlink rc={p.returncode}: {p.stderr.strip()[-300:]}")
        return p.stderr

    def call(self, op: Op, a0: int = 0, a1: int = 0, a2: int = 0, a3: int = 0, *,
             usb_timeout_ms: int | None = None) -> Reply:
        """Load the payload, run one op, read its reply"""
        args = self.tmp / "args.bin"
        # Zeros past the request clear RESULT, so a stale reply never passes
        args.write_bytes(struct.pack("<6I", SVC_MAGIC, op, a0, a1, a2, a3)
                         + bytes(RESULT - ARGS - 24 + REPLY_BYTES))
        out = self.tmp / "result.bin"
        out.unlink(missing_ok=True)
        self.smtlink("write_mem", hex(PAYLOAD_BASE), 0, 0, self.payload,
                     "write_mem", hex(ARGS), 0, 0, args,
                     "exec_ret", hex(PAYLOAD_ENTRY), REPLY_BYTES,
                     "read_mem", hex(RESULT), REPLY_BYTES, out,
                     usb_timeout_ms=usb_timeout_ms)
        raw = out.read_bytes() if out.exists() else b""
        if len(raw) != REPLY_BYTES:
            raise DeviceError(f"{op.name.lower()}: no reply")
        w = struct.unpack("<16I", raw)
        if w[0] != REPLY_MAGIC or w[1] != op:
            raise DeviceError(f"{op.name.lower()}: bad reply {raw[:16].hex()}")
        try:
            return Reply(Status(w[2]), w)
        except ValueError:
            return Reply(w[2], w)

    def ok(self, op: Op, a0: int = 0, a1: int = 0, a2: int = 0, a3: int = 0) -> Reply:
        r = self.call(op, a0, a1, a2, a3)
        if r.status != Status.OK:
            st = r.status.name.lower() if isinstance(r.status, Status) else f"status {r.status}"
            raise DeviceError(f"{op.name.lower()} {a0:#x} {a1:#x}: {st}")
        return r

    def info(self) -> dict[str, int]:
        return dict(zip(INFO_NAMES, self.ok(Op.INFO).words[3:], strict=True))

    def read32(self, addr: int) -> int:
        return self.ok(Op.READ32, addr).value

    def write32(self, addr: int, value: int) -> int:
        return self.ok(Op.WRITE32, addr, value).value

    def pmu_read(self, index: int) -> int:
        return self.ok(Op.PMU_READ, index).value

    def pmu_write(self, index: int, value: int) -> None:
        self.ok(Op.PMU_WRITE, index, value & 0xFF)

    def rom_call(self, fn: int, a1: int = 0, a2: int = 0, a3: int = 0) -> int:
        return self.ok(Op.CALL, fn, a1, a2, a3).value

    def read_ram(self, addr: int, n: int) -> bytes:
        """SRAM through the ROM's own reader (no payload)"""
        out = self.tmp / "ram.bin"
        out.unlink(missing_ok=True)
        self.smtlink("read_mem", hex(addr), n, out, timeout=600.0)
        return out.read_bytes()

    def reset(self, op: Op) -> Port:
        """BOOT or RESET_TO_ROM. The player drops off USB, so no reply is the
        good outcome; returns the ROM device it was, to wait for a new one."""
        if op not in (Op.BOOT, Op.RESET_TO_ROM):
            raise ValueError(f"{op.name}: not a reset")
        before = self.device()
        try:
            r = self.call(op, usb_timeout_ms=3000)
        except DeviceError:
            return before
        raise DeviceError(f"{op.name.lower()} returned {r.status!r} "
                          f"pmu13/14={[hex(x) for x in r.words[3:5]]}")
