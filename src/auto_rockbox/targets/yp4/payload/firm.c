/* SL6806 recovery check image: the first code flashed, as a FIRM prefix.
 *
 * The boot loader copies the 0x1000 bytes after FIRM's header and vector
 * table to 0x804c00 and calls 0x804c01 with PRIMASK set, on its own stack
 * (Y4-F-0008, Y4-F-0012). This sets boot reason 7 (pmu.c), then either
 * resets at once (the way back through the boot loader, Y4-F-0003) or,
 * with WDT_CODE defined, starts the watchdog in reset mode through the ROM
 * (Y4-F-0006, Y4-F-0010: mode 0x2001, stock's selector) and hangs: done
 * when the player comes back to download mode by itself.
 * If the reason can't be set, it returns: the boot loader then enters
 * download mode itself (Y4-F-0005, route b).
 */
#include <stdint.h>
#include "pmu.h"

#define R32(a)   (*(volatile uint32_t *)(uintptr_t)(a))
#define W32(a,v) (*(volatile uint32_t *)(uintptr_t)(a) = (uint32_t)(v))

#define ROM_WDT_START 0xbc90u       /* (mode, selector, timeout code) */
#define WDT_MODE_RESET 0x2001u      /* the boot loader's reset mode */
#define WDT_SEL_A 0x400f7084u       /* selector inputs, read before each start */
#define WDT_SEL_B 0x400f7088u
#define WDT_RESET_EN 0x400f70d8u    /* bit 1 cleared for the reset mode */

void firm_main(void)
{
    uint32_t hi, lo;
    if (pmu_set_reason(1, &hi, &lo))
        return;
#ifdef WDT_CODE
    uint32_t sel = ((R32(WDT_SEL_A) << 8) & 0x1ffff00u) | (R32(WDT_SEL_B) & 0xffu);
    W32(WDT_RESET_EN, R32(WDT_RESET_EN) & ~2u);
    ((void (*)(uint32_t, uint32_t, uint32_t))(uintptr_t)(ROM_WDT_START | 1u))(
        WDT_MODE_RESET, sel, WDT_CODE);
    pmu_park();
#else
    pmu_reset();
#endif
}
