"""The YP4's cell and charger through the PMU (Y4-F-0057, stock's registers
and sequence). Neither download mode touches the charger: it stays as the
PMU holds it, so a player left on USB there keeps charging (2026-12-11:
on at ~200 mA, the cell at 4203 mV after a night). The run guard turns it
off at the limit, as the YP3's does."""

from __future__ import annotations

import time
from pathlib import Path

from ...target import Battery
from .rom import DeviceError, Rom

PMU_VBUS = 0x2A             # bit 2: VBUS present (GUESS, Y4-F-0057)
PMU_CHARGE_I = 0x16         # bit 7: 5 mA steps (else 2 mA); bits 6:0 = n: (n + 1) steps
PMU_CHARGE = 0x17           # bit 2: charging on
CHARGE_ON = 0x04
PMU_ADC = 0x47              # 1: convert; | 0x10: VBAT to 0x2e
PMU_ADC_DONE = 0x30         # bit 0: conversion done (write 1 to clear)
PMU_VBAT = 0x2E             # bits 6:0: (mV - 2800) / 14.173
CHARGE_LIMIT_MV = 4180


def read_millivolts(rom: Rom) -> int:
    """Stock's fresh conversion: 0x47 = 1, wait for 0x30 bit 0, 0x47 |= 0x10,
    read 0x2e, 0x47 = 0, 0x30 = 1"""
    rom.pmu_write(PMU_ADC, 1)
    for _ in range(20):
        if rom.pmu_read(PMU_ADC_DONE) & 1:
            break
    else:
        raise DeviceError("battery: no conversion")
    rom.pmu_write(PMU_ADC, 0x11)
    v = rom.pmu_read(PMU_VBAT)
    rom.pmu_write(PMU_ADC, 0)
    rom.pmu_poke(PMU_ADC_DONE, 1)
    return ((v & 0x7F) * 14173 + 2_800_000) // 1000


def charge_ma(reg: int) -> int:
    return ((reg & 0x7F) + 1) * (5 if reg & 0x80 else 2)


def guard(rom: Rom, limit_mv: int, log: Path, stop: bool = False) -> Battery:
    """Reads the cell; the charger goes off at LIMIT_MV, or at any voltage
    with STOP. One line per call in LOG."""
    mv = read_millivolts(rom)
    charge, vbus = rom.pmu_read(PMU_CHARGE), rom.pmu_read(PMU_VBUS)
    on = bool(charge & CHARGE_ON)
    msg = (f"battery ~{mv} mV, charging {'on' if on else 'off'} "
           f"({charge_ma(rom.pmu_read(PMU_CHARGE_I))} mA set, VBUS "
           f"{'in' if vbus & 4 else 'out'}; pmu17={charge:#x})")
    note = ""
    if on and (stop or mv >= limit_mv):
        rom.pmu_write(PMU_CHARGE, charge & ~CHARGE_ON)
        on = False
        note = "charging disabled" + ("" if stop else f" (limit {limit_mv} mV)")
        msg += " -> " + note
    log.parent.mkdir(parents=True, exist_ok=True)
    with log.open("a") as f:
        f.write(f"{time.strftime('%Y-%m-%dT%H:%M:%S')} yp4 {msg}\n")
    return Battery(mv, on, note)
