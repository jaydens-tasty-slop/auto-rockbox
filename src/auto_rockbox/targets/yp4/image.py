"""The SL6806 FIRM partition for a Rockbox ELF, as rockbox's
tools/yp3/package.py --board yp4 lays it out for a release: the FIRM header
and an empty vector table (Y4-F-0008), the first PREFIX_LEN bytes of .text
where the boot loader copies them from (to SRAM 0x804c00, called at +1),
erased bytes up to the XIP code, then the loaded sections at their load
addresses. The FIRM offset is the board's (YP4 and D30 0x10000, M7 0xc000,
Y4-F-0078): the ELF's XIP code starts XIP_HEAD past it (SL6801_FLASH_BASE
in sl6801.h). A dev build also takes the run config sector (DEV_CONFIG,
the dev-yp3.h format the YP3 shares) and the build's XIP codecs: its
codecs.flash, the codec flash area's image (XIP_CODEC_AREA)."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from ...elf import Elf
from ..yp3.image import DEV_MARK, LOADED, OPTIONAL, XIP_CODECS, XIP_MARK, ImageError, dev_config
from .rom import FIRM_HEADER, FIRM_VECTORS, PREFIX_LEN, SECTOR, firm_image

XIP_ALIAS = 0xC00000        # NOR offset 0 in the CPU's address space
XIP_HEAD = 0x2000           # FIRM's header and boot-copied prefix, before the XIP code
DEV_CONFIG = 0x0FF000       # YP3_DEV_CONFIG_OFFSET for the SL6806 (sl6806.h)
RETAINED = ".yp3_retained"  # the dev log and fault records: read back from SRAM
# the codec flash area (sl6806.h XIP_CODEC_AREA_START - XIP_ALIAS, _SIZE),
# past the run config; codecs.flash is its whole image, the directory of
# its codecs in the last bytes
XIP_CODEC_AREA = 0x100000
XIP_CODEC_AREA_SIZE = 0x100000


@dataclass(frozen=True)
class DevImage:
    firm_at: int            # the FIRM offset it was linked for
    firm: bytes             # written at firm_at
    config: bytes           # the run config sector, written at DEV_CONFIG
    retained: tuple[int, int]   # SRAM address and length of RETAINED
    codecs_at: int          # NOR offset of codecs, in the codec flash area
    codecs: bytes


def _load_address(elf: Elf, vaddr: int) -> int:
    for s in elf.segments:
        if s.vaddr <= vaddr < s.vaddr + s.memsz:
            return s.paddr + vaddr - s.vaddr
    raise ImageError(f"{elf.path}: no load segment holds {vaddr:#x}")


def firm(elf: Elf) -> tuple[int, bytes]:
    """The FIRM offset ELF was linked for, and the partition's bytes from
    there up to the image's end"""
    missing = [n for n in LOADED if n not in elf.sections]
    if missing:
        raise ImageError(f"{elf.path}: no section {', '.join(missing)}")
    xip_code = _load_address(elf, elf.sections[".text"].addr) - XIP_ALIAS
    at = xip_code - XIP_HEAD
    if at <= 0 or at % SECTOR:
        raise ImageError(f"{elf.path}: .text at NOR {xip_code:#x}, so FIRM at {at:#x}")
    placed: list[tuple[int, bytes]] = []
    for name in LOADED + tuple(n for n in OPTIONAL if n in elf.sections):
        sec = elf.sections[name]
        start = _load_address(elf, sec.addr) - XIP_ALIAS
        if start < xip_code or start + sec.size > DEV_CONFIG:
            raise ImageError(f"{name} [{start:#x}+{sec.size:#x}] outside "
                             f"[{xip_code:#x}, {DEV_CONFIG:#x})")
        placed.append((start, elf.raw[sec.offset:sec.offset + sec.size]))
    end = max(start + len(data) for start, data in placed)
    img = bytearray(b"\xff" * (end - at))
    for start, data in placed:
        img[start - at:start - at + len(data)] = data
    head = firm_image(bytes(img[XIP_HEAD:XIP_HEAD + PREFIX_LEN]))
    if len(head) != FIRM_HEADER + FIRM_VECTORS + PREFIX_LEN or len(head) > XIP_HEAD:
        raise ImageError(f"FIRM head of {len(head):#x} bytes")
    img[:len(head)] = head
    return at, bytes(img)


def codec_area(build: Path, xip: bool) -> tuple[int, bytes]:
    """NOR offset and bytes to write in the codec flash area for the build
    in BUILD: its codecs.flash, or without one an erased directory (the
    area's last sector), so that a codec an earlier build left there (built
    for another core) is not loaded instead of the card's. XIP: the build
    runs its codecs from flash, so it needs its codecs.flash (the card's
    codecs take the arena and leave lending codecs too little)."""
    f = build / XIP_CODECS
    if not f.exists():
        if xip:
            raise ImageError(f"{build}: its codecs run from flash, but there is no {f}; copy "
                             f"{XIP_CODECS} from the build directory the ELF came from")
        return XIP_CODEC_AREA + XIP_CODEC_AREA_SIZE - SECTOR, b"\xff" * SECTOR
    data = f.read_bytes()
    if len(data) != XIP_CODEC_AREA_SIZE:
        raise ImageError(f"{f}: {len(data):#x} bytes, but the codec flash area is "
                         f"{XIP_CODEC_AREA_SIZE:#x}: built for another area?")
    return XIP_CODEC_AREA, data


def dev_image(elf_path: Path, config: Mapping[str, str], *, release: bool = False) -> DevImage:
    """ELF_PATH's FIRM, CONFIG as its run config. RELEASE allows an ELF that
    is not a YP3_DEV build (it never returns to download mode by itself)."""
    elf = Elf(elf_path)
    if DEV_MARK not in elf.symbols and not release:
        raise ImageError(f"{elf_path}: not a YP3_DEV build, so it never returns to download "
                         "mode on its own; rebuild it as a dev build or pass --release")
    text = dev_config(config)
    ret = elf.sections.get(RETAINED)
    if ret is None:
        raise ImageError(f"{elf_path}: no {RETAINED} section (the dev log)")
    at, image = firm(elf)
    codecs_at, codecs = codec_area(elf_path.parent, XIP_MARK in elf.symbols)
    return DevImage(at, image, text + b"\xff" * (SECTOR - len(text)), (ret.addr, ret.size),
                    codecs_at, codecs)
