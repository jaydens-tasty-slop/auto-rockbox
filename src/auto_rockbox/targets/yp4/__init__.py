"""The YP4: an SL6806 MP3 player (Cortex-M4, 1 MiB SRAM, 4 MiB SPI NOR,
SD card, a 2" colour panel). The M7 and the D30 share the chip.

Bring-up stage: the host reaches it through the boot ROM's download mode
(rom.py, payload/) for SRAM, PMU registers, ROM routines and resets. Runs,
flashing and the dev log come with the firmware's way back to download mode
(clean-room work item Y1).
"""

from __future__ import annotations

from collections.abc import Callable, Generator
from contextlib import contextmanager
from functools import cached_property
from pathlib import Path

from ...registry import register_target
from ...target import Lcd, RunRequest, Target, Unsupported
from ...workspace import ConfigError
from .rom import ROM_SERIAL, Rom, build_payload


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

    def launch(self, req: RunRequest) -> None:
        raise Unsupported("yp4: no runs before the firmware's way back to download mode")

    def wait_return(self, deadline: float, tick: Callable[[], None]) -> bool:
        raise Unsupported("yp4: no runs yet")

    def read_log(self, elf: Path | None = None) -> str:
        raise Unsupported("yp4: no dev log yet")


from . import commands  # noqa: E402, F401  (it registers, and uses Yp4)
