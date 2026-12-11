/* SL6806 download-mode service payload.
 *
 * Runs inside the boot ROM's USB run command (exec_ret), on a private stack,
 * at BASE (svc.ld; the host picks a region the ROM and the boot loader leave
 * alone). The host writes a struct svc_args at ARGS and runs
 * `exec_ret BASE+1 64`; the 64-byte reply goes to the ROM's reply buffer and
 * is mirrored at RESULT.
 *
 * PMU interface, boot reason and software reset: clean-room facts
 * Y4-F-0003 and Y4-F-0004 (stock's sequences). NOR operations come with
 * their facts.
 */
#include <stdint.h>

#define R32(a)   (*(volatile uint32_t *)(uintptr_t)(a))
#define W32(a,v) (*(volatile uint32_t *)(uintptr_t)(a) = (uint32_t)(v))

#define ARGS    (BASE + 0xc00u)
#define RESULT  (BASE + 0xc40u)

#define SVC_MAGIC   0x56533459u     /* "Y4SV" */
#define REPLY_MAGIC 0x50523459u     /* "Y4RP" */

/* Cortex-M4 system control space */
#define SCB_CPUID 0xe000ed00u
#define SCB_ICSR  0xe000ed04u
#define SCB_VTOR  0xe000ed08u
#define SYST_CSR  0xe000e010u
#define SYST_RVR  0xe000e014u
#define NVIC_ISER 0xe000e100u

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

enum op {
    OP_INFO = 0, OP_READ32 = 1, OP_WRITE32 = 2, OP_PMU_READ = 3,
    OP_PMU_WRITE = 4, OP_BOOT = 5, OP_RESET_TO_ROM = 6, OP_CALL = 10,
};

enum status { ST_OK = 0, ST_BAD_ARGS = 1, ST_PMU = 9 };

struct svc_args { uint32_t magic, op, a0, a1, a2, a3; };

static uint32_t reply[16];

/* No timer is known yet: space polls with a plain loop (a few us). */
static void pause(void)
{
    for (volatile unsigned i = 0; i < 200; ++i)
        ;
}

/* Stock polls the busy bit with no limit (Y4-F-0004); bound it. */
static int pmu_xfer(uint32_t index, int writing, uint32_t *value)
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

static int pmu_write_verify(uint32_t index, uint32_t value)
{
    uint32_t v = value;
    int r = pmu_xfer(index, 1, &v);
    if (r) return r;
    if ((r = pmu_xfer(index, 0, &v))) return r;
    return v == value ? ST_OK : ST_PMU;
}

/* Software reset (Y4-F-0003, stock's): PMU[0x20] |= 0x80, then park. */
static int reset(void)
{
    uint32_t f20;
    int r = pmu_xfer(PMU_RESET, 0, &f20);
    if (r) return r;
    __asm volatile("cpsid i" ::: "memory");
    f20 |= 0x80u;
    pmu_xfer(PMU_RESET, 1, &f20);
    for (;;)
        (void)R32(PMU_STATUS);
}

/* TO_ROM: set reason 7, PMU[0x14] bit 0 before PMU[0x13] bits 1:0, so it
 * never reads 6 between the writes (Y4-F-0003); else clear it, PMU[0x13]
 * first (the boot loader's order), so it never reads 6 either. Then reset. */
static int op_reset(int to_rom)
{
    uint32_t hi, lo;
    int r;
    if ((r = pmu_xfer(PMU_REASON_HI, 0, &hi)) || (r = pmu_xfer(PMU_REASON_LO, 0, &lo)))
        return r;
    reply[3] = hi; reply[4] = lo;
    if (to_rom) {
        if ((r = pmu_write_verify(PMU_REASON_LO, lo | 1u)) ||
            (r = pmu_write_verify(PMU_REASON_HI, hi | 3u)))
            return r;
    } else {
        if ((r = pmu_write_verify(PMU_REASON_HI, hi & ~3u)) ||
            (r = pmu_write_verify(PMU_REASON_LO, lo & ~1u)))
            return r;
    }
    return reset();
}

void svc_main(uint32_t caller_msp, uint32_t descriptor)
{
    const volatile struct svc_args *a = (const volatile struct svc_args *)ARGS;
    uint32_t op = a->op, a0 = a->a0, a1 = a->a1, a2 = a->a2, a3 = a->a3;
    int st = ST_OK;

    for (unsigned i = 0; i < 16; ++i) reply[i] = 0;
    reply[0] = REPLY_MAGIC;
    reply[1] = op;

    if (a->magic != SVC_MAGIC) {
        st = ST_BAD_ARGS;
        op = ~0u;
    }
    switch (op) {
    case OP_INFO: {
        uint32_t ipsr, primask, control;
        __asm volatile("mrs %0, ipsr" : "=r"(ipsr));
        __asm volatile("mrs %0, primask" : "=r"(primask));
        __asm volatile("mrs %0, control" : "=r"(control));
        reply[3] = caller_msp; reply[4] = ipsr; reply[5] = primask;
        reply[6] = control; reply[7] = R32(SCB_VTOR); reply[8] = R32(SCB_CPUID);
        reply[9] = descriptor; reply[10] = R32(descriptor + 8);
        reply[11] = R32(SCB_ICSR); reply[12] = R32(NVIC_ISER);
        reply[13] = R32(NVIC_ISER + 4); reply[14] = R32(SYST_CSR);
        reply[15] = R32(SYST_RVR);
        break;
    }
    case OP_READ32:  reply[3] = R32(a0); break;
    case OP_WRITE32: W32(a0, a1); __asm volatile("dsb"); reply[3] = R32(a0); break;
    case OP_PMU_READ: st = pmu_xfer(a0 & 0xffu, 0, &reply[3]); break;
    case OP_PMU_WRITE: st = pmu_write_verify(a0 & 0xffu, a1 & 0xffu); break;
    case OP_BOOT:         st = op_reset(0); break;
    case OP_RESET_TO_ROM: st = op_reset(1); break;
    case OP_CALL: {
        /* a0 = Thumb function (a ROM entry point), a1..a3 its arguments */
        uint32_t (*fn)(uint32_t, uint32_t, uint32_t) =
            (uint32_t (*)(uint32_t, uint32_t, uint32_t))(uintptr_t)(a0 | 1u);
        reply[3] = fn(a1, a2, a3);
        break;
    }
    case ~0u: break;
    default: st = ST_BAD_ARGS; break;
    }

    reply[2] = (uint32_t)st;
    /* The ROM's buffer may not be word aligned: copy it bytewise */
    volatile uint8_t *out = (volatile uint8_t *)(uintptr_t)R32(descriptor + 8);
    for (unsigned i = 0; i < 16; ++i) {
        for (unsigned b = 0; b < 4; ++b)
            out[i * 4 + b] = (uint8_t)(reply[i] >> (8 * b));
        W32(RESULT + i * 4, reply[i]);
    }
}
