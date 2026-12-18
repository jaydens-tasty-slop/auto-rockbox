"""The YP4: an SL6806 MP3 player (Cortex-M4, 1 MiB SRAM, 4 MiB SPI NOR,
SD card, a 2" colour panel). The M7 and the D30 share the chip.

The host reaches it through the boot ROM's download mode (rom.py,
payload/) for the NOR, SRAM, PMU registers, ROM routines and resets. A run
writes a YP3_DEV build as FIRM (image.py) with its run config and XIP
codecs, boots it and waits for it to come back to download mode through the
watchdog (boot reason 7, which it arms at its first instruction), then reads
its dev log from SRAM.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Generator
from contextlib import contextmanager
from functools import cached_property
from pathlib import Path

from PIL.Image import Image

from ... import card, fb
from ...elf import Elf, Symbolizer
from ...registry import register_target
from ...shell import Shell
from ...target import Battery, Lcd, RunRequest, Target
from ...usbport import Port
from ...workspace import ConfigError, Workspace
from ..yp3.retained import Names, annotate_ticks, decode_log
from .image import DEV_CONFIG, XIP_CODEC_AREA, ImageError, dev_image
from .power import CHARGE_LIMIT_MV, guard
from .rom import ROM_SERIAL, Op, Rom, build_payload, guard_code, rom_device, wait_rom

FB_SYMBOL = "lcd_static_framebuffer"    # Rockbox's framebuffer
USB_VENDOR = "1209"     # the dev build's USB vendor (sl6806.h USB_VENDOR_ID, pid.codes)


@register_target
class Yp4(Target):
    """SL6806 player, reached through its boot ROM's download mode.

    Config ([targets.yp4] in auto-rockbox.toml):
        smtlink        the smtlink_dump binary (the smartlink_flash project) that
                       talks to download mode; required by every command that does
        llvm = ""      prefix of clang, ld.lld and llvm-objcopy, which build the
                       service payload; "" = PATH
        usb_port       the USB port (sysfs name, e.g. "5-3.1.2") of this player:
                       every SL6806 board's boot ROM is 301a:2800 with the same
                       serial (and the SL6801's is 301a:2800 too), so the tools
                       talk only to the device there (default: none: the one
                       SL6806 ROM on the bus)
        charge_limit_mv = 4180   the run guard turns the charger off at this cell
                       voltage (power.py; download mode leaves it on)
        battery_log    the guard's log (default build/battery.log)
        card_uuid      the card's filesystem UUID, if known; else the card is
                       the Rockbox disk on usb_port
        shell_lock     the dev shell's lock file in the temp dir when usb_port is
                       unset (default: auto-rockbox-yp4-shell.lock)
    """

    name = "yp4"
    summary = "SL6806, 4 MiB NOR, 2\" panel; boot ROM download mode 301a:2800 (bring-up)"
    # shell and usb: every SL6806 build has Rockbox's USB (rockbox 3855d12b)
    capabilities = frozenset({"battery", "framebuffer", "shell", "storage", "usb"})
    usb_product = "0004"    # its own (yp4.h USB_PRODUCT_ID; builds before rockbox
                            # 1021e887 are 0001, the YP3's)
    lcd = Lcd(240, 296)             # the panel's 240x296 (Y4-F-0025, on camera 2026-12-15)
    key_letters = "UDLRS"
    rom_serial = ROM_SERIAL
    dev_dir = "/yp4dev"             # sl6806.h DEV_CARD_DIR, the M7's too
    family_lock = "yp4dev.lock"     # rockslop's yp4 kind (the SL6806s)

    @cached_property
    def _transport(self) -> Rom:
        if "smtlink" not in self.conf.data:
            raise ConfigError(f"[targets.{self.name}] smtlink: the path of the smtlink_dump "
                              "binary (smartlink_flash) is needed to reach download mode")
        tool = self.conf.path("smtlink")
        if not tool.is_file():
            raise ConfigError(f"[targets.{self.name}] smtlink: {tool} does not exist")
        llvm = self.conf.string("llvm", "")
        work = self.ws.build_dir / "arb" / self.name
        return Rom(tool, lambda: build_payload(work, llvm), lambda: self.usb_port,
                   work / "bootloader-mode")

    @contextmanager
    def session(self) -> Generator[Rom]:
        """The player in download mode, under the device lock"""
        with self.lock():
            rom = self._transport
            rom.device()
            yield rom

    def __init__(self, ws: Workspace) -> None:
        super().__init__(ws)
        self._previous: Port | None = None      # the ROM device the last boot left
        self._elf: Path | None = None           # the ELF the last launch ran
        self._retained: tuple[int, int] | None = None   # its dev log in SRAM
        self._stays_up = False

    @property
    def default_elf(self) -> Path:
        return self.conf.opt_path("elf") or self.ws.build_dir / self.name / "rockbox.elf"

    @contextmanager
    def mass_storage(self, seconds: int, image: Path | None = None) -> Generator[Path]:
        """Boots IMAGE (default: config `elf`) with usb=storage for
        SECONDS: Rockbox starts its USB once the card mounts. The card is
        looked for on this player's port only; the player comes back at its
        return time (no recovery request on the SL6806 yet)."""
        req = RunRequest(image or self.default_elf, seconds, settings={"usb": "storage"})
        uuid = self.conf.string("card_uuid") if "card_uuid" in self.conf.data else None
        with self.lock():
            self.before_run(req)
            self.launch(req)
            t0, booted = time.monotonic(), self._previous
            try:
                yield card.wait(uuid, timeout=240, product=self.usb_product,
                                alive=lambda: rom_device(self.usb_port) in (None, booted),
                                port=self.usb_port)
            finally:
                returned = self.wait_return(t0 + seconds + self.return_margin, lambda: None)
                self.run_done(req, returned)

    @property
    def battery_log(self) -> Path:
        return self.conf.path("battery_log", str(self.ws.build_dir / "battery.log"))

    def symbolizer(self, elf: Path | None = None) -> Symbolizer:
        return Symbolizer(elf or self._elf or self.default_elf, self.ws.tool("addr2line"))

    def shell(self, elf: Path | None = None) -> Shell:
        """The dev build's shell over USB serial (run config usb=1), on this player's
        port; ELF names the addresses in `ticks:` lines"""
        names = self.function_names(elf)
        return Shell(self.name, USB_VENDOR, self.usb_product or "",
                     annotate=lambda line: annotate_ticks(line, names),
                     lock_file=self.conf.string("shell_lock", "") or None,
                     usb_port=lambda: self.usb_port)

    def function_names(self, elf: Path | None = None) -> Names:
        names = self.symbolizer(elf).names
        return lambda addrs: [n.split(" ", 1)[0] for n in names(addrs)]

    def launch(self, req: RunRequest) -> None:
        img = dev_image(req.image, self.run_config(req))
        rom = self._transport
        rom.device()
        # each board's FIRM where its own table puts it (Y4-F-0078): a
        # build for another board would not start
        firm = rom.layout(init=True).firm
        if firm != img.firm_at:
            raise ImageError(f"{req.image}: built for FIRM at {img.firm_at:#x}, but this "
                             f"board's is at {firm:#x}: another board's build?")
        # A write that wedges the ROM's USB comes back by itself. The XIP
        # codecs' blocks are written only where they changed (smtlink
        # compares each block first).
        rom.arm_watchdog(guard_code(len(img.firm) + len(img.codecs)))
        rom.write_flash(firm, img.firm, init=True)
        rom.write_flash(img.codecs_at, img.codecs, init=True)
        rom.write_flash(DEV_CONFIG, img.config, init=True)
        rom.disarm_watchdog()
        self._previous = rom.reset(Op.BOOT)
        self._elf, self._retained = req.image, img.retained
        self._stays_up = req.seconds == 0
        codecs = ("XIP codecs" if img.codecs_at == XIP_CODEC_AREA
                  else "no XIP codecs (the area's directory erased)")
        print(f"FIRM {len(img.firm) // 1024} KiB and {codecs} written; booted"
              + ("" if self._stays_up else "; waiting for the return to download mode"))

    def wait_return(self, deadline: float, tick: Callable[[], None]) -> bool:
        if self._stays_up:
            return False
        back = wait_rom(deadline, self._previous, tick, port=self.usb_port)
        if back is not None:
            self._transport.mark_boot_loader_mode(back)
        return back is not None

    def before_run(self, req: RunRequest) -> None:
        print(_describe(self._guard(stop=False)))

    def after_run(self, req: RunRequest, returned: bool) -> None:
        if returned:
            print(_describe(self._guard(stop=True)))

    def battery(self) -> Battery:
        return self._guard(stop=False)

    def _guard(self, stop: bool) -> Battery:
        return guard(self._transport, self.conf.integer("charge_limit_mv", CHARGE_LIMIT_MV),
                     self.battery_log, stop)

    def read_framebuffer(self, elf: Path | None) -> Image:
        """Rockbox's framebuffer from SRAM, which the watchdog's reset keeps"""
        elf = elf or self._elf or self.default_elf
        raw = self._transport.read_ram(Elf(elf).address(FB_SYMBOL),
                                       2 * self.lcd.width * self.lcd.height)
        return fb.decode(raw, self.lcd)

    def read_retained(self, elf: Path | None = None) -> bytes:
        """The SRAM a watchdog reset keeps (image.RETAINED: the fault record,
        then the dev log) where ELF's build has it (default: the last launch's)"""
        retained = self._retained
        if retained is None or elf not in (None, self._elf):
            retained = dev_image(elf or self.default_elf, {}).retained
        return self._transport.read_ram(*retained)

    def read_log(self, elf: Path | None = None) -> str:
        return decode_log(self.read_retained(elf), self.function_names(elf))


def _describe(b: Battery) -> str:
    return (f"battery {b.millivolts} mV, {'charging' if b.charging else 'not charging'}"
            + (f"; {b.note}" if b.note else ""))


from . import commands, torture  # noqa: E402, F401  (they register, and use Yp4)
