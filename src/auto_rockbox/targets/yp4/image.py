"""The SL6806 FIRM partition for a Rockbox ELF, as rockbox's
tools/yp3/package.py --board yp4 lays it out for a release: the FIRM header
and an empty vector table (Y4-F-0008), the first PREFIX_LEN bytes of .text
where the boot loader copies them from (to SRAM 0x804c00, called at +1),
erased bytes up to XIP_CODE, then the loaded sections at their load
addresses. A dev build also takes the run config sector (DEV_CONFIG, the
dev-yp3.h format the YP3 shares)."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from ...elf import Elf
from ..yp3.image import DEV_MARK, LOADED, OPTIONAL, ImageError, dev_config
from .rom import FIRM_HEADER, FIRM_VECTORS, PREFIX_LEN, SECTOR, firm_image

XIP_ALIAS = 0xC00000        # NOR offset 0 in the CPU's address space
FIRM = 0x10000              # the YP4's FIRM partition (Y4-F-0008)
XIP_CODE = 0x12000          # SL6801_FLASH_BASE for the SL6806 (sl6801.h) - XIP_ALIAS
DEV_CONFIG = 0x0FF000       # YP3_DEV_CONFIG_OFFSET for the SL6806 (yp4.h): XIP maps the first MiB
RETAINED = ".yp3_retained"  # the dev log and fault records: read back from SRAM


@dataclass(frozen=True)
class DevImage:
    firm: bytes             # written at FIRM
    config: bytes           # the run config sector, written at DEV_CONFIG
    retained: tuple[int, int]   # SRAM address and length of RETAINED


def _load_address(elf: Elf, vaddr: int) -> int:
    for s in elf.segments:
        if s.vaddr <= vaddr < s.vaddr + s.memsz:
            return s.paddr + vaddr - s.vaddr
    raise ImageError(f"{elf.path}: no load segment holds {vaddr:#x}")


def firm(elf: Elf) -> bytes:
    """The FIRM partition's bytes, from NOR FIRM up to the image's end"""
    missing = [n for n in LOADED if n not in elf.sections]
    if missing:
        raise ImageError(f"{elf.path}: no section {', '.join(missing)}")
    placed: list[tuple[int, bytes]] = []
    for name in LOADED + tuple(n for n in OPTIONAL if n in elf.sections):
        sec = elf.sections[name]
        start = _load_address(elf, sec.addr) - XIP_ALIAS
        if start < XIP_CODE or start + sec.size > DEV_CONFIG:
            raise ImageError(f"{name} [{start:#x}+{sec.size:#x}] outside "
                             f"[{XIP_CODE:#x}, {DEV_CONFIG:#x})")
        placed.append((start, elf.raw[sec.offset:sec.offset + sec.size]))
    end = max(start + len(data) for start, data in placed)
    img = bytearray(b"\xff" * (end - FIRM))
    for start, data in placed:
        img[start - FIRM:start - FIRM + len(data)] = data
    text = _load_address(elf, elf.sections[".text"].addr) - XIP_ALIAS - FIRM
    head = firm_image(bytes(img[text:text + PREFIX_LEN]))
    if len(head) != FIRM_HEADER + FIRM_VECTORS + PREFIX_LEN or len(head) > XIP_CODE - FIRM:
        raise ImageError(f"FIRM head of {len(head):#x} bytes")
    img[:len(head)] = head
    return bytes(img)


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
    return DevImage(firm(elf), text + b"\xff" * (SECTOR - len(text)), (ret.addr, ret.size))
