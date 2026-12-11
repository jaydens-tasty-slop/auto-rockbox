/* SL6806 PMU access, boot reason and software reset, shared by the
 * download-mode payload (svc.c) and the recovery check image (firm.c).
 * Clean-room facts Y4-F-0003 and Y4-F-0004 (stock's sequences). */
#include <stdint.h>
#include "pmu.h"

#define R32(a)   (*(volatile uint32_t *)(uintptr_t)(a))
#define W32(a,v) (*(volatile uint32_t *)(uintptr_t)(a) = (uint32_t)(v))

/* PMU register interface (Y4-F-0004): indexed 8-bit registers */
#define PMU_CMD    0x400f7104u      /* 0x40000060 | idx << 8 | read; bit 31 start/busy */
#define PMU_OUT    0x400f7108u      /* write data */
#define PMU_IN     0x400f710cu      /* read data, low byte */
#define PMU_STATUS 0x400f7110u      /* & 0xf000: error */
#define PMU_BUSY   0x80000000u

/* Boot reason (Y4-F-0003): ((PMU[0x13] & 3) << 1) | (PMU[0x14] & 1);
 * 7 = the boot loader enters download mode, 6 = SD update (never) */
#define PMU_REASON_HI 0x13u
#define PMU_REASON_LO 0x14u
#define PMU_RESET     0x20u         /* bit 7: software reset (stock's) */

/* The ROM's watchdog start (Y4-F-0041): (mode, selector, timeout code);
 * reset mode 0x2001 and stock's selector, read before each start, with
 * bit 1 of WDT_RESET_EN cleared (Y4-F-0006, Y4-F-0010) */
#define ROM_WDT_START  0xbc90u
#define WDT_MODE_RESET 0x2001u
#define WDT_SEL_A      0x400f7084u
#define WDT_SEL_B      0x400f7088u
#define WDT_RESET_EN   0x400f70d8u

/* No timer is known yet: space polls with a plain loop (a few us). */
static void pause(void)
{
    for (volatile unsigned i = 0; i < 200; ++i)
        ;
}

/* Stock polls the busy bit with no limit (Y4-F-0004); bound it. */
int pmu_xfer(uint32_t index, int writing, uint32_t *value)
{
    uint32_t cmd = (index << 8) | (writing ? 0x40000060u : 0x40000061u);
    if ((R32(PMU_CMD) & PMU_BUSY) || (R32(PMU_STATUS) & 0xf000u))
        return ST_PMU;
    if (writing)
        W32(PMU_OUT, *value & 0xffu);
    W32(PMU_CMD, cmd);
    W32(PMU_CMD, cmd | PMU_BUSY);
    for (unsigned poll = 0; poll < 20000; ++poll) {
        if (R32(PMU_CMD) & PMU_BUSY) {
            pause();
            continue;
        }
        if (!writing)
            *value = R32(PMU_IN) & 0xffu;
        return (R32(PMU_STATUS) & 0xf000u) ? ST_PMU : ST_OK;
    }
    return ST_PMU;
}

int pmu_write_verify(uint32_t index, uint32_t value)
{
    uint32_t v = value;
    int r = pmu_xfer(index, 1, &v);
    if (r) return r;
    if ((r = pmu_xfer(index, 0, &v))) return r;
    return v == value ? ST_OK : ST_PMU;
}

/* Software reset (Y4-F-0003, stock's): PMU[0x20] |= 0x80, then park. */
int pmu_reset(void)
{
    uint32_t f20;
    int r = pmu_xfer(PMU_RESET, 0, &f20);
    if (r) return r;
    __asm volatile("cpsid i" ::: "memory");
    f20 |= 0x80u;
    pmu_xfer(PMU_RESET, 1, &f20);
    pmu_park();
}

void wdt_reset(uint32_t code)
{
    uint32_t sel = ((R32(WDT_SEL_A) << 8) & 0x1ffff00u) | (R32(WDT_SEL_B) & 0xffu);
    W32(WDT_RESET_EN, R32(WDT_RESET_EN) & ~2u);
    ((uint32_t (*)(uint32_t, uint32_t, uint32_t))(uintptr_t)(ROM_WDT_START | 1u))(
        WDT_MODE_RESET, sel, code);
}

void pmu_park(void)
{
    /* Keep reading the bus while the reset takes effect */
    for (;;)
        (void)R32(PMU_STATUS);
}

/* TO_ROM: set reason 7, PMU[0x14] bit 0 before PMU[0x13] bits 1:0, so it
 * never reads 6 between the writes (Y4-F-0003); else clear it, PMU[0x13]
 * first (the boot loader's order), so it never reads 6 either. Then reset. */
int pmu_set_reason(int to_rom, uint32_t *was_hi, uint32_t *was_lo)
{
    uint32_t hi, lo;
    int r;
    if ((r = pmu_xfer(PMU_REASON_HI, 0, &hi)) || (r = pmu_xfer(PMU_REASON_LO, 0, &lo)))
        return r;
    *was_hi = hi; *was_lo = lo;
    if (to_rom) {
        if ((r = pmu_write_verify(PMU_REASON_LO, lo | 1u)) ||
            (r = pmu_write_verify(PMU_REASON_HI, hi | 3u)))
            return r;
    } else {
        if ((r = pmu_write_verify(PMU_REASON_HI, hi & ~3u)) ||
            (r = pmu_write_verify(PMU_REASON_LO, lo & ~1u)))
            return r;
    }
    return ST_OK;
}

