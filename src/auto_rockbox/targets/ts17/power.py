"""The battery and the charger from download mode, and resets.

A charger on the board charges the cell whenever USB power is in: the SoC
charger's switch and current level change nothing in the cell's rise (Lark
facts L-F-0047, L-F-0048, both players), so no tool can stop or limit the
charge. Before and after each run, and in every player command that loads
the gadget, the battery is read and the SoC charger is left stopped, as
stock leaves it. A dev unit on USB for hours sits near the board charger's
full level: unplug it when the bench is idle.
"""

from __future__ import annotations

from dataclasses import dataclass

from .gadget import Ops, Session

WDT_CTL = 0x4000C020
WDT_RESET_NOW = 0x5F            # enabled, shortest period: stock's reboot path
BOOT_MODE = 0x4000C03C          # retained across resets; read and cleared by mbrec
BOOT_MODE_ADFU = 0x42520100     # "BR" + type 0x0100: enter download mode
FOREVER = 0xFFFFFFFF            # DELAY spins: wait for the reset

CHG_CTL = 0x40004100            # the SoC charger: bit 19 stop
CHG_STOP = 1 << 19
ADC_PEND = 0x40004208           # bit 1: a battery sample is ready (write 1 to clear)
ADC_BAT_READY = 1 << 1
BAT_ADC = 0x40004214            # [13:0] battery sample, 300 mV per 1024
PMU_SETTLE = 3000               # DELAY spins, ~300 us: CHG_CTL writes land after 10-115 us

POLL_TIMEOUT = 0xFFFFFFFF       # the gadget's POLL result when it gave up


@dataclass(frozen=True)
class ChargerState:
    millivolts: int
    fresh: bool                 # a new ADC sample; else the ADC is not running

    def describe(self) -> str:
        return (f"battery ~{self.millivolts} mV"
                + ("" if self.fresh else " (stale reading: ADC idle)")
                + "; USB power charges it (the board's charger, no stop)")


def guard(s: Session) -> ChargerState:
    """Leaves the SoC charger stopped and reads the battery (eFuse offset of
    up to +-75 mV not applied)"""
    ops = Ops().rmw(CHG_CTL, 0, CHG_STOP).delay(PMU_SETTLE)
    ops.w32(ADC_PEND, ADC_BAT_READY).poll(ADC_PEND, ADC_BAT_READY, ADC_BAT_READY).r32(BAT_ADC)
    spins, bat = s.values(ops)
    return ChargerState((bat & 0x3FFF) * 300 // 1024, spins != POLL_TIMEOUT)


def reset_ops(download: bool) -> Ops:
    """A watchdog reset into download mode, or (not DOWNLOAD) through the
    normal boot chain. Both writes go in one gadget call, so the hook cannot
    set the boot-mode magic again in between."""
    ops = Ops().w32(BOOT_MODE, BOOT_MODE_ADFU if download else 0)
    return ops.w32(WDT_CTL, WDT_RESET_NOW).delay(FOREVER)
