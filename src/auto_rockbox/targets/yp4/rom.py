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

import binascii
import contextlib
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

import usb.core
import usb.util

from ... import usbport
from ...errors import ArbError
from ...signalhold import hold_signals
from ...usbport import Port
from ...workspace import ConfigError

ROM_VID, ROM_PID = 0x301A, 0x2800   # the boot ROM's download-mode device
ROM_ID = f"{ROM_VID:04x}:{ROM_PID:04x}"
ROM_SERIAL = "20220320000001"       # the SL6806 ROM's iSerial (the SL6801's differs)
SMTLINK_CHIP = "6806"               # smtlink_dump's chip selector

# Load address: above the boot loader (0x81fc00..0x83e870, Y4-F-0009), which
# is live when download mode was entered through it, and the ROM's own data
# NOR sector the ROM's WRITERAM at 0x3fb000 programs: smtlink_dump stages
# every 6806 stub through it (at most 0x100 bytes: stub + chunk)
STAGING_SECTOR = 0x3FB000
# The run command sent directly (Rom.run_resident): bulk-only transport,
# the ROM's run command (10) with a request in its block (svc.c)
CBW_SIG = 0x43425355
CSW_SIG = 0x53425355
CSW_LEN = 13
EP_OUT, EP_IN = 0x01, 0x81
CMD_RUNRAM = 10
WRITE_TIMEOUT_MS = 5000             # smtlink_dump's USB timeout for flash writes
WRITE_ATTEMPTS = 16                 # each pass skips the blocks already written; the first
                                    # pass after a USB reset often fails at once
PROBE_S = 2.0                       # usb-storage probes the ROM again after a USB reset (~1 s)
CDB_TAG = 0x59
SETTLE_S = 10.0                     # longest wait for the kernel's storage probe
PAYLOAD_BASE = 0x8F0000
PAYLOAD_ENTRY = PAYLOAD_BASE | 1    # Thumb entry, run by exec_ret
ARGS = PAYLOAD_BASE + 0xC00         # struct svc_args {magic, op, a0, a1, a2, a3}
RESULT = PAYLOAD_BASE + 0xC40       # the 16-word reply, mirrored from the ROM's buffer
REPLY_BYTES = 64
SVC_MAGIC = 0x56533459              # "Y4SV": marks a request in ARGS
REPLY_MAGIC = 0x50523459            # "Y4RP": marks a reply in RESULT
# Thumb: ldr r0..r3 from the four words after it, bx r3 (Rom.rom_call)
TRAMPOLINE = PAYLOAD_BASE + 0x2000
TRAMPOLINE_CODE = (0x49034802,      # ldr r0, [pc, #8]; ldr r1, [pc, #12]
                   0x4B044A03,      # ldr r2, [pc, #12]; ldr r3, [pc, #16]
                   0xBF004718)      # bx r3; nop

PMU_REASON_HI = 0x13                # boot reason bits 2:1 in bits 1:0 (Y4-F-0003)
PMU_REASON_LO = 0x14                # boot reason bit 0 in bit 0
PMU_RESET = 0x20                    # bit 7: software reset

# The watchdog through the ROM (Y4-F-0006, 0010, 0015): start(mode, selector,
# code), stop(); mode 0x2001 resets. The selector comes from two PMU-block
# ports, and a port bit is cleared first, as the boot loader does. Measured
# (2026-12-11): the period is 2^(code >> 4) / 8 s (0x20 0.5 s, 0x60 8 s,
# 0x70 16 s, 0x80 32 s); the reset keeps SRAM.
WDT_START = 0xBC90
WDT_STOP = 0xBCC4
WDT_RESET_MODE = 0x2001
WDT_GUARD = 0x70
PMU_SEL_HI = 0x400F7084
PMU_SEL_LO = 0x400F7088
PMU_D8 = 0x400F70D8


def guard_code(nbytes: int) -> int:
    """The watchdog code for a guard over a flash write of NBYTES: twice the
    write's time, at most (smtlink reads, maybe erases, writes and checks
    each 4 KiB block)"""
    need = 2 * (10 + nbytes / 10000)
    code = 0x20
    while wdt_seconds(code) < need and code < 0xF0:
        code += 0x10
    return code


def wdt_seconds(code: int) -> float:
    return 2.0 ** (code >> 4) / 8

BOOT_MAGIC = b"HLKJ"                # the boot header at NOR 0 (Y4-F-0008)
BOOT_HEADER = 0x60                  # its length; +0x20 the partition table's offset
TABLE_ENTRY = 16                    # {name[4], offset, length, u16 0, u16 crc}, after 16 B
NOR_SIZE = 4 * 1024 * 1024
SECTOR = 4096
KEEP_ABOVE = b"PSMP"                # per-unit records (Bluetooth address, device ID): never written

FIRM_HEADER = 0x30                  # {0x30, time, 0, 0, load, entry, length, crc, 0...}
FIRM_VECTORS = 0x400                # the vector table after it; the prefix follows
PREFIX_LOAD = 0x804C00              # where the boot loader copies the prefix, and calls +1
PREFIX_LEN = 0x1000

PAYLOAD_SOURCES = ("svc.c", "pmu.c", "pmu.h", "entry.S", "svc.ld", "firm.c", "firm.S",
                   "firm.ld")
PAYLOAD_CFLAGS = ("--target=arm-none-eabi", "-mcpu=cortex-m4", "-mthumb", "-Os",
                  "-ffreestanding", "-fno-builtin", "-nostdlib", "-Wall", "-Wextra")


class Op(IntEnum):
    INFO = 0            # reply: caller MSP, IPSR, PRIMASK, CONTROL, VTOR, CPUID, ...
    READ32 = 1          # a0 = address
    WRITE32 = 2         # a0 = address, a1 = value; reply: read back
    PMU_READ = 3        # a0 = PMU index
    PMU_WRITE = 4       # a0 = PMU index, a1 = value (verified by reading back)
    BOOT = 5            # clear the boot reason, reset: the boot loader runs the firmware
    RESET_TO_ROM = 6    # boot reason 7, reset: the boot loader enters download mode
    PMU_POKE = 7        # a0 = PMU index, a1 = value, not read back (write-1-to-clear flags)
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


def _storage_settled(p: Port) -> bool:
    """The kernel is done with the ROM's mass-storage interface: unbound, or
    usb-storage bound with its disk attached. smtlink_dump detaches the
    driver; doing that mid-probe (its INQUIRY and capacity reads, about 1 s
    after the device appears) would leave a command half done."""
    iface = usbport.SYSFS / p.name / f"{p.name}:1.0"
    if not (iface / "driver").exists():
        return True
    return any(iface.glob("host*/target*/*/block/*"))


def wait_rom(deadline: float, previous: Port | None = None,
             tick: Callable[[], None] | None = None, *,
             port: str | None = None) -> Port | None:
    """Until the ROM device other than PREVIOUS is present, accessible,
    stable for three polls and settled with the kernel (a fresh device can
    vanish while the ROM re-enumerates, udev grants access a moment after it
    appears, and usb-storage probes it for about a second: _storage_settled).
    Pinned, a device stuck on the port gets one reset at the DEADLINE
    (usbport.Deadline). TICK, if given, runs each poll."""
    stable, last = 0, None
    end = usbport.Deadline(deadline, port)
    while not end.passed():
        cur = rom_device(port)
        if cur and cur != previous:
            ok = cur == last and os.access(cur.node, os.R_OK | os.W_OK)
            stable = stable + 1 if ok else 0
            if stable >= 3 and _storage_settled(cur):
                return cur
        else:
            stable = 0
        last = cur
        if tick:
            tick()
        time.sleep(0.1)
    return None


def _build(out: Path, llvm: str, name: str, *, objs: tuple[str, ...], script: str,
           defines: tuple[str, ...]) -> Path:
    """NAME.bin in OUT from the payload directory's OBJS sources linked by
    SCRIPT, rebuilt when a source or a flag changes. LLVM is the prefix of
    clang, ld.lld and llvm-objcopy ("" for PATH)."""
    src = Path(__file__).with_name("payload")
    flags = (*PAYLOAD_CFLAGS, *(f"-D{d}" for d in defines))
    digest = hashlib.sha256(repr((flags, llvm, objs, script)).encode())
    for f in PAYLOAD_SOURCES:
        digest.update((src / f).read_bytes())
    binary, stamp = out / f"{name}.bin", out / f"{name}.stamp"
    if binary.exists() and stamp.exists() and stamp.read_text() == digest.hexdigest():
        return binary
    out.mkdir(parents=True, exist_ok=True)
    o = [out / f"{name}-{f.replace('.', '_')}.o" for f in objs]
    steps = [[f"{llvm}clang", *flags, "-c", str(src / f), "-o", str(dst)]
             for f, dst in zip(objs, o, strict=True)]
    steps += [
        [f"{llvm}ld.lld", "-T", str(src / script),
         *(f"--defsym={d}" for d in defines if d.startswith("BASE=")),
         "--gc-sections", *map(str, o), "-o", str(out / f"{name}.elf")],
        [f"{llvm}llvm-objcopy", "-O", "binary", "--only-section=.text",
         str(out / f"{name}.elf"), str(binary)],
    ]
    for argv in steps:
        try:
            subprocess.run(argv, check=True, capture_output=True, text=True)
        except FileNotFoundError as e:
            raise ConfigError(f"llvm: {argv[0]} not found (the payload needs clang, ld.lld "
                              "and llvm-objcopy)") from e
        except subprocess.CalledProcessError as e:
            raise DeviceError(f"{name} build failed: {e.stderr.strip()}") from e
    stamp.write_text(digest.hexdigest())
    return binary


def build_payload(out: Path, llvm: str = "") -> Path:
    """The download-mode service payload (svc.c), linked at PAYLOAD_BASE"""
    return _build(out, llvm, "svc", objs=("entry.S", "svc.c", "pmu.c"), script="svc.ld",
                  defines=(f"BASE={PAYLOAD_BASE:#x}",))


def firm_image(prefix: bytes) -> bytes:
    """A FIRM partition's start for PREFIX (Y4-F-0008): the header, an empty
    vector table and the prefix the boot loader copies and calls. The boot
    loader checks no CRC; the header's is filled in as stock's format has it."""
    if len(prefix) > PREFIX_LEN:
        raise ValueError(f"prefix {len(prefix):#x} bytes: at most {PREFIX_LEN:#x}")
    body = bytes(FIRM_VECTORS) + prefix.ljust(PREFIX_LEN, b"\xff")
    crc = binascii.crc_hqx(body[:PREFIX_LEN], 0xFFFF)
    header = struct.pack("<8I", FIRM_HEADER, 0, 0, 0, PREFIX_LOAD, PREFIX_LOAD | 1,
                         PREFIX_LEN, crc)
    return header.ljust(FIRM_HEADER, b"\0") + body


def build_firm(out: Path, llvm: str = "", wdt_code: int | None = None) -> bytes:
    """The recovery check image (firm.c): reason 7, then an immediate reset,
    or with WDT_CODE the watchdog in reset mode and a hang"""
    if wdt_code is None:
        name, defines = "firm", ()
    else:
        name, defines = f"firm-wdt{wdt_code:02x}", (f"WDT_CODE={wdt_code:#x}",)
    prefix = _build(out, llvm, name, objs=("firm.S", "firm.c", "pmu.c"), script="firm.ld",
                    defines=defines)
    return firm_image(prefix.read_bytes())


@dataclass(frozen=True)
class Reply:
    status: Status | int
    words: tuple[int, ...]          # the 16 reply words; results from words[3]

    @property
    def value(self) -> int:
        return self.words[3]


@dataclass(frozen=True)
class Layout:
    """The NOR as this board's boot header and partition table describe it.
    The boot loader starts the table's FIRST entry (Y4-F-0008); everything
    below it (boot header, boot loader, table) and the PSMP records are never
    written (Y4-F-0009)."""

    table: int                      # the partition table's NOR offset
    entries: tuple[tuple[str, int, int], ...]   # (name, offset, length)

    @property
    def firm(self) -> int:
        return self.entries[0][1]

    @property
    def writable(self) -> tuple[int, int]:
        keep = [off for name, off, _ in self.entries if name.encode() == KEEP_ABOVE]
        if not keep:
            raise DeviceError("partition table has no PSMP entry: refusing to guess what to keep")
        return self.firm, min(keep)


def parse_layout(header: bytes, table: bytes) -> Layout:
    """LAYOUT from the boot header (BOOT_HEADER bytes) and the table's first sector"""
    if header[:4] != BOOT_MAGIC:
        raise DeviceError(f"NOR 0: no boot header ({header[:4]!r})")
    off = struct.unpack_from("<I", header, 0x20)[0]
    count = struct.unpack_from("<I", table, 0)[0]
    if not 0 < count <= (SECTOR - 16) // TABLE_ENTRY:
        raise DeviceError(f"partition table at {off:#x}: {count} entries")
    entries = []
    for i in range(count):
        name, start, length = struct.unpack_from("<4sII", table, 16 + i * TABLE_ENTRY)
        entries.append((name.decode("latin-1"), start, length))
    layout = Layout(off, tuple(entries))
    lo, hi = layout.writable
    if not off + SECTOR <= lo < hi <= NOR_SIZE or lo % SECTOR:
        raise DeviceError(f"implausible layout: table {off:#x}, writable {lo:#x}..{hi:#x}")
    return layout


class Rom:
    """Payload calls through smtlink_dump to the SL6806 ROM device on the USB
    port PORT() gives (the target's usb_port now). Not locked: callers hold
    the target's device lock around a whole conversation."""

    def __init__(self, smtlink: Path, payload: Callable[[], Path],
                 port: Callable[[], str | None], marker: Path) -> None:
        self.tool = smtlink
        self._build = payload
        self._port = port
        self.marker = marker
        self.resident = marker.with_name("payload-resident")
        self._staging_ok = False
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
        end = time.monotonic() + SETTLE_S
        while not _storage_settled(dev):
            if time.monotonic() > end:
                raise DeviceError(f"{dev.name}: usb-storage still probing the ROM after "
                                  f"{SETTLE_S:.0f} s")
            time.sleep(0.1)
        return dev

    @hold_signals()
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
        dev = self.device()
        init = self._staging()
        args = self.tmp / "args.bin"
        # Zeros past the request clear RESULT, so a stale reply never passes
        args.write_bytes(struct.pack("<6I", SVC_MAGIC, op, a0, a1, a2, a3)
                         + bytes(RESULT - ARGS - 24 + REPLY_BYTES))
        out = self.tmp / "result.bin"
        out.unlink(missing_ok=True)
        self.smtlink(*init, "write_mem", hex(PAYLOAD_BASE), 0, 0, self.payload,
                     "write_mem", hex(ARGS), 0, 0, args,
                     "exec_ret", hex(PAYLOAD_ENTRY), REPLY_BYTES,
                     "read_mem", hex(RESULT), REPLY_BYTES, out,
                     usb_timeout_ms=usb_timeout_ms)
        self._note_resident("on", dev)
        return self._reply(op, out.read_bytes() if out.exists() else b"")

    @hold_signals()
    def _bot(self, what: str, cdb: bytes, reply: int, timeout_ms: int) -> bytes:
        """One mass-storage command to the ROM (CBW, REPLY bytes in, CSW),
        checked; returns the data"""
        dev = usbport.open(self.device())
        tag = time.monotonic_ns() & 0xFFFFFFFF
        cbw = struct.pack("<IIIBBB", CBW_SIG, tag, reply, 0x80, 0, len(cdb)) + cdb
        if dev.is_kernel_driver_active(0):
            dev.detach_kernel_driver(0)
        usb.util.claim_interface(dev, 0)
        raw, failed = b"", None
        try:
            # A status a failed command left behind would answer this one
            with contextlib.suppress(usb.core.USBTimeoutError):
                while dev.read(EP_IN, 512, timeout=50):
                    pass
            dev.write(EP_OUT, cbw, timeout=timeout_ms)
            raw = bytes(dev.read(EP_IN, reply + CSW_LEN, timeout=timeout_ms))
            if len(raw) == reply:
                raw += bytes(dev.read(EP_IN, CSW_LEN, timeout=timeout_ms))
        except usb.core.USBError as e:
            failed = e
        finally:
            usb.util.release_interface(dev, 0)
            usb.util.dispose_resources(dev)
        # Reset only once the interface is ours no longer: held, it reads as
        # a driver without a disk, and device() waits out the kernel's probe
        if failed is not None:
            self._resync()
            raise DeviceError(f"{what}: {failed} (USB reset)") from failed
        if len(raw) != reply + CSW_LEN:
            self._resync()
            raise DeviceError(f"{what}: {len(raw)} bytes back, not {reply} + {CSW_LEN} "
                              "(USB reset)")
        sig, ctag, residue, status = struct.unpack("<IIIB", raw[reply:])
        if (sig, ctag) != (CSW_SIG, tag):
            self._resync()
            raise DeviceError(f"{what}: status {raw[reply:].hex()} (USB reset)")
        if (residue, status) != (0, 0):
            raise DeviceError(f"{what}: status {raw[reply:].hex()}")
        return raw[:reply]

    def _resync(self) -> None:
        """A reply out of step (a failed command's status left behind) answers
        every later command wrongly; a USB reset puts the ROM back in step
        and the next arb command finds it so"""
        usbport.revive(self.device())
        time.sleep(PROBE_S)

    def run_resident(self, op: Op, a0: int = 0, a1: int = 0, *, timeout_ms: int = 3000) -> Reply:
        """One op of the payload already in SRAM, its request in the run
        command's block (svc.c): no staging, so no NOR write. a2 and a3 are
        0. Run into SRAM that does not hold the payload, the ROM's USB is
        dead until a reset, hence the check."""
        if not self.payload_resident(self.device()):
            raise DeviceError("the payload is not known to be in SRAM")
        cdb = (struct.pack("<BBII", 0xC0, CMD_RUNRAM, a0, PAYLOAD_ENTRY)
               + bytes((CDB_TAG, op)) + struct.pack("<I", a1))
        return self._reply(op, self._bot(f"{op.name.lower()} (resident)", cdb, REPLY_BYTES,
                                         timeout_ms))

    @staticmethod
    def _reply(op: Op, raw: bytes) -> Reply:
        if len(raw) != REPLY_BYTES:
            raise DeviceError(f"{op.name.lower()}: no reply")
        w = struct.unpack("<16I", raw)
        if w[0] != REPLY_MAGIC or w[1] != op:
            raise DeviceError(f"{op.name.lower()}: bad reply {raw[:16].hex()}")
        try:
            return Reply(Status(w[2]), w)
        except ValueError:
            return Reply(w[2], w)

    def payload_resident(self, dev: Port) -> bool:
        """This build of the payload is in SRAM: loaded on this device
        (RESIDENT "on N ID"), or there before a watchdog reset, which keeps
        SRAM, and so on the device after it ("carried N ID": on N and on the
        next one). Nothing else counts: a PMU reset from FIRM lost it
        (2026-12-11)."""
        try:
            how, devnum, build = self.resident.read_text().split()
        except (OSError, ValueError):
            return False
        if build != self._payload_id:
            return False
        if how == "carried" and devnum != dev.devnum:
            self._note_resident("on", dev)
            return True
        return how in ("on", "carried") and devnum == dev.devnum

    @cached_property
    def _payload_id(self) -> str:
        return hashlib.sha256(self.payload.read_bytes()).hexdigest()[:12]

    def _note_resident(self, how: str, dev: Port) -> None:
        self.resident.parent.mkdir(parents=True, exist_ok=True)
        self.resident.write_text(f"{how} {dev.devnum} {self._payload_id}\n")

    def forget_resident(self) -> None:
        self.resident.unlink(missing_ok=True)

    def ok(self, op: Op, a0: int = 0, a1: int = 0, a2: int = 0, a3: int = 0) -> Reply:
        """One op: run resident in the boot loader's download mode when the
        payload is known to be in SRAM (no NOR write), else staged"""
        if self.marker.exists() and self.payload_resident(self.device()):
            if a2 or a3:
                raise ValueError(f"{op.name.lower()}: a resident request carries a0 and a1 only")
            r = self.run_resident(op, a0, a1)
        else:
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

    def pmu_poke(self, index: int, value: int) -> None:
        self.ok(Op.PMU_POKE, index, value & 0xFF)

    def rom_call(self, fn: int, a1: int = 0, a2: int = 0, a3: int = 0) -> int:
        """FN(a1, a2, a3). A resident request carries one argument, so with
        more it calls a trampoline written into SRAM at TRAMPOLINE that loads
        all three and branches to FN"""
        if not (self.marker.exists() and (a2 or a3)):
            return self.ok(Op.CALL, fn, a1, a2, a3).value
        for i, w in enumerate((*TRAMPOLINE_CODE, a1, a2, a3, fn | 1)):
            self.ok(Op.WRITE32, TRAMPOLINE + 4 * i, w)
        return self.ok(Op.CALL, TRAMPOLINE).value

    def arm_watchdog(self, code: int) -> str:
        """Boot reason 7 (checked), then the watchdog with CODE: whatever
        happens next, its reset comes back to download mode"""
        hi, lo = self.pmu_read(PMU_REASON_HI), self.pmu_read(PMU_REASON_LO)
        self.pmu_write(PMU_REASON_LO, lo | 1)
        self.pmu_write(PMU_REASON_HI, hi | 3)
        hi2, lo2 = self.pmu_read(PMU_REASON_HI), self.pmu_read(PMU_REASON_LO)
        if (hi2 & 3, lo2 & 1) != (3, 1):
            raise DeviceError(f"boot reason 7 did not stick: pmu13={hi2:#x} pmu14={lo2:#x}")
        self.write32(PMU_D8, self.read32(PMU_D8) & ~2)
        sel = ((self.read32(PMU_SEL_HI) << 8) & 0x1FFFF00) | (self.read32(PMU_SEL_LO) & 0xFF)
        self.rom_call(WDT_START, WDT_RESET_MODE, sel, code)
        self._note_resident("carried", self.device())
        return f"code {code:#x} ({wdt_seconds(code):g} s), selector {sel:#x}"

    def disarm_watchdog(self) -> None:
        """Stop the watchdog, clear boot reason 7"""
        self.rom_call(WDT_STOP)
        self.pmu_write(PMU_REASON_HI, self.pmu_read(PMU_REASON_HI) & ~3)
        self.pmu_write(PMU_REASON_LO, self.pmu_read(PMU_REASON_LO) & ~1)

    def mark_boot_loader_mode(self, dev: Port) -> None:
        """From now on the player comes back through the boot loader (a reset
        arb sent, a firmware's way back): no staging until `arb yp4 mkey`"""
        self.marker.parent.mkdir(parents=True, exist_ok=True)
        self.marker.write_text(f"{dev.name} {dev.devnum}\n")

    def _staging(self) -> list[str]:
        """Ready to stage code; returns the smtlink commands to send first.
        smtlink_dump stages its stubs (write_mem, read_mem) with WRITERAM at
        0x3fb000, a NOR page program (Y4-F-0034), so the NOR gets init first:
        the M-key mode has not set it up, and in the boot loader's mode a
        program without it never finished and left the ROM's USB dead
        (twice, 2026-12-11; Y4-F-0033); ROM writes after init work in both."""
        if not self._staging_ok:
            self._check_staging_sector()
            self._staging_ok = True
        return ["init"]

    def _check_staging_sector(self) -> None:
        """Staging programs the first 0x100 bytes of NOR STAGING_SECTOR (over
        what is there: leftover stubs end up ANDed), so before the first
        staging of a session the rest of it must be blank (a ROM read, which
        writes nothing): on a board whose sector holds data, refuse"""
        d = self.read_flash(STAGING_SECTOR, SECTOR, init=True)
        if d[0x100:] != b"\xff" * (SECTOR - 0x100):
            raise DeviceError(f"NOR {STAGING_SECTOR:#x} holds data past the staging area's "
                              "0x100 bytes: staging would overwrite it; back it up first")

    def read_ram(self, addr: int, n: int) -> bytes:
        """SRAM through smtlink_dump's read stub (staged like the payload)"""
        init = self._staging()
        out = self.tmp / "ram.bin"
        out.unlink(missing_ok=True)
        self.smtlink(*init, "read_mem", hex(addr), n, out, timeout=600.0)
        data = out.read_bytes() if out.exists() else b""
        if len(data) != n:
            raise DeviceError(f"ram read {addr:#x}+{n:#x}: {len(data)} bytes")
        return data

    # NOR through the ROM's own commands (stock drives the NOR only through
    # ROM routines, Y4-F-0018); smtlink_dump's write_flash reads each 4 KiB
    # block, erases it only if a bit must go 0 -> 1, writes it whole and
    # checks the ROM's CRC-16 of it.

    def read_flash(self, addr: int, n: int, *, init: bool = False) -> bytes:
        if addr < 0 or addr + n > NOR_SIZE:
            raise ValueError(f"flash read {addr:#x}+{n:#x}: outside the NOR")
        out = self.tmp / "flash.bin"
        out.unlink(missing_ok=True)
        self.smtlink(*(["init"] if init else []), "read_flash", hex(addr), hex(n), out,
                     timeout=60.0 + n / 50000)
        data = out.read_bytes() if out.exists() else b""
        if len(data) != n:
            raise DeviceError(f"flash read {addr:#x}+{n:#x}: {len(data)} bytes")
        return data

    def flash_crc(self, addr: int, n: int, *, init: bool = False) -> int:
        """The ROM's CRC-16/CCITT-FALSE of the NOR range"""
        err = self.smtlink(*(["init"] if init else []), "check_flash", hex(addr), hex(n))
        for line in err.splitlines():
            if line.startswith("flash_crc: "):
                return int(line.split()[1], 16)
        raise DeviceError(f"check_flash {addr:#x}+{n:#x}: no CRC in {err.strip()[-120:]!r}")

    def layout(self, *, init: bool = False) -> Layout:
        header = self.read_flash(0, BOOT_HEADER, init=init)
        off = struct.unpack_from("<I", header, 0x20)[0]
        if off % SECTOR or not 0 < off < NOR_SIZE:
            raise DeviceError(f"boot header: table offset {off:#x}")
        return parse_layout(header, self.read_flash(off, SECTOR))

    @hold_signals()
    def write_flash(self, addr: int, data: bytes, *, init: bool = False) -> None:
        """DATA at ADDR, inside this board's writable NOR only"""
        lo, hi = self.layout(init=init).writable
        if not lo <= addr < addr + len(data) <= hi:
            raise ValueError(f"flash write {addr:#x}+{len(data):#x}: outside the writable "
                             f"NOR [{lo:#x}, {hi:#x})")
        f = self.tmp / "write.bin"
        f.write_bytes(data)
        # A 4 KiB erase or program can outlast smtlink_dump's 1 s default.
        # Now and then a block's command fails ("unexpected status") and
        # leaves the ROM's USB out of step; a USB reset puts it back, and
        # the next pass skips the blocks already written (2026-12-11). Some
        # writes need several passes, and any pass can fail at its first block.
        for attempt in range(WRITE_ATTEMPTS):
            try:
                self.smtlink("write_flash", hex(addr), 0, 0, f,
                             timeout=60.0 + len(data) / 5000,
                             usb_timeout_ms=WRITE_TIMEOUT_MS)
                return
            except DeviceError as e:
                if attempt == WRITE_ATTEMPTS - 1:
                    self._resync()
                    raise
                print(f"flash write: {str(e).splitlines()[-1]}; USB reset, again")
                self._resync()

    def reset(self, op: Op) -> Port:
        """BOOT or RESET_TO_ROM, by the watchdog half a second after the
        reply (svc.c); returns the ROM device it was, to wait for a new one.
        The payload stays in SRAM into download mode, not through a boot."""
        if op not in (Op.BOOT, Op.RESET_TO_ROM):
            raise ValueError(f"{op.name}: not a reset")
        before = self.device()
        self.ok(op)
        if op == Op.RESET_TO_ROM:
            self._note_resident("carried", before)
        else:
            self.forget_resident()
        self.mark_boot_loader_mode(before)
        return before
