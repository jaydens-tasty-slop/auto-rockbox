/* SL6806 PMU access, boot reason and software reset (pmu.c) */
#ifndef PMU_H
#define PMU_H
#include <stdint.h>

enum status { ST_OK = 0, ST_BAD_ARGS = 1, ST_PMU = 9 };

int pmu_xfer(uint32_t index, int writing, uint32_t *value);
int pmu_write_verify(uint32_t index, uint32_t value);
/* Boot reason 7 (to_rom) or clear; the old PMU[0x13], PMU[0x14] out */
int pmu_set_reason(int to_rom, uint32_t *was_hi, uint32_t *was_lo);
/* Software reset; returns only on a PMU error. SRAM above the ROM's and
 * the boot loader's areas came through it into the boot loader's download
 * mode, but not through a boot of FIRM (2026-12-11). */
int pmu_reset(void);
/* Start the ROM's watchdog in reset mode with CODE and return; the period
 * is 2^(CODE >> 4) / 8 s (measured 2026-12-11). Its reset keeps SRAM and
 * stops the watchdog. */
void wdt_reset(uint32_t code);
void pmu_park(void) __attribute__((noreturn));

#endif
