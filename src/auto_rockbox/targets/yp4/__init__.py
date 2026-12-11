"""The YP4: an SL6806 MP3 player (Cortex-M4, 1 MiB SRAM, 4 MiB SPI NOR,
SD card, a 2" colour panel). The M7 and the D30 share the chip.

The host reaches it through the boot ROM's download mode (rom.py,
payload/) for the NOR, SRAM, PMU registers, ROM routines and resets. A run
writes a YP3_DEV build as FIRM (image.py) with its run config, boots it and
waits for it to come back to download mode through the watchdog (boot
reason 7, which it arms at its first instruction), then reads its dev log
from SRAM.
"""

from __future__ import annotations

from collections.abc import Callable, Generator
from contextlib import contextmanager
from functools import cached_property
from pathlib import Path

from ...elf import Symbolizer
from ...registry import register_target
from ...target import Lcd, RunRequest, Target
from ...usbport import Port
from ...workspace import ConfigError, Workspace
from ..yp3.retained import Names, decode_log
from .image import DEV_CONFIG, FIRM, dev_image
from .rom import ROM_SERIAL, Op, Rom, build_payload, guard_code, wait_rom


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
    """

    name = "yp4"
    summary = "SL6806, 4 MiB NOR, 2\" panel; boot ROM download mode 301a:2800 (bring-up)"
    lcd = Lcd(240, 296)             # the manual's figure; to be read from the panel
    key_letters = "UDLRS"
    rom_serial = ROM_SERIAL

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
        return self.conf.opt_path("elf") or self.ws.build_dir / "yp4" / "rockbox.elf"

    def symbolizer(self, elf: Path | None = None) -> Symbolizer:
        return Symbolizer(elf or self._elf or self.default_elf, self.ws.tool("addr2line"))

    def function_names(self, elf: Path | None = None) -> Names:
        names = self.symbolizer(elf).names
        return lambda addrs: [n.split(" ", 1)[0] for n in names(addrs)]

    def launch(self, req: RunRequest) -> None:
        img = dev_image(req.image, self.run_config(req))
        rom = self._transport
        rom.device()
        # A write that wedges the ROM's USB comes back by itself
        rom.arm_watchdog(guard_code(len(img.firm)))
        rom.write_flash(FIRM, img.firm, init=True)
        rom.write_flash(DEV_CONFIG, img.config, init=True)
        rom.disarm_watchdog()
        self._previous = rom.reset(Op.BOOT)
        self._elf, self._retained = req.image, img.retained
        self._stays_up = req.seconds == 0
        print(f"FIRM {len(img.firm) // 1024} KiB written; booted"
              + ("" if self._stays_up else "; waiting for the return to download mode"))

    def wait_return(self, deadline: float, tick: Callable[[], None]) -> bool:
        if self._stays_up:
            return False
        back = wait_rom(deadline, self._previous, tick, port=self.usb_port)
        if back is not None:
            self._transport.mark_boot_loader_mode(back)
        return back is not None

    def read_log(self, elf: Path | None = None) -> str:
        retained = self._retained
        if retained is None or elf not in (None, self._elf):
            retained = dev_image(elf or self.default_elf, {}).retained
        return decode_log(self._transport.read_ram(*retained), self.function_names(elf))


from . import commands  # noqa: E402, F401  (it registers, and uses Yp4)
