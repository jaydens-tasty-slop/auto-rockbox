/* SL6806 download-mode service payload.
 *
 * Runs inside the boot ROM's USB run command (exec_ret), on a private stack,
 * at BASE (svc.ld; the host picks a region the ROM and the boot loader leave
 * alone). The host writes a struct svc_args at ARGS and runs
 * `exec_ret BASE+1 64`; the 64-byte reply goes to the ROM's reply buffer and
 * is mirrored at RESULT.
 *
 * A request can also ride in the run command's own command block, so a
 * payload already in SRAM runs with no staging (staging writes NOR on this
 * chip): CDB_TAG in byte 10, the op in byte 11, a0 in bytes 2-5 (where the
 * ROM's run command keeps its length field) and a1 in bytes 12-15, little
 * endian; a2 and a3 are 0. The ROM keeps the block at descriptor + 0x1b.
 *
 * PMU access, boot reason and resets: pmu.c. The NOR goes through the
 * ROM's own USB commands (rom.py).
 */
#include <stdint.h>
#include "pmu.h"

#define R32(a)   (*(volatile uint32_t *)(uintptr_t)(a))
#define W32(a,v) (*(volatile uint32_t *)(uintptr_t)(a) = (uint32_t)(v))

#define ARGS    (BASE + 0xc00u)
#define RESULT  (BASE + 0xc40u)

#define SVC_MAGIC   0x56533459u     /* "Y4SV" */
#define CDB_OFFSET  0x1bu           /* the command block in the descriptor */
#define CDB_TAG     0x59u           /* 'Y' in byte 10: a request in the block */
#define REPLY_MAGIC 0x50523459u     /* "Y4RP" */

/* Cortex-M4 system control space */
#define SCB_CPUID 0xe000ed00u
#define SCB_ICSR  0xe000ed04u
#define SCB_VTOR  0xe000ed08u
#define SYST_CSR  0xe000e010u
#define SYST_RVR  0xe000e014u
#define NVIC_ISER 0xe000e100u

enum op {
    OP_INFO = 0, OP_READ32 = 1, OP_WRITE32 = 2, OP_PMU_READ = 3,
    OP_PMU_WRITE = 4, OP_BOOT = 5, OP_RESET_TO_ROM = 6, OP_PMU_POKE = 7,
    OP_CALL = 10,
};

struct svc_args { uint32_t magic, op, a0, a1, a2, a3; };

static uint32_t reply[16];

/* The reset comes from the watchdog, after the reply: it keeps SRAM, so
 * the payload is still here in the boot loader's download mode */
#define WDT_QUICK 0x20u             /* 0.5 s; back in download mode in 2.6 s */

static int op_reset(int to_rom)
{
    int r = pmu_set_reason(to_rom, &reply[3], &reply[4]);
    if (!r)
        wdt_reset(WDT_QUICK);
    return r;
}

static uint32_t le32(const volatile uint8_t *p)
{
    return p[0] | (uint32_t)p[1] << 8 | (uint32_t)p[2] << 16 | (uint32_t)p[3] << 24;
}

void svc_main(uint32_t caller_msp, uint32_t descriptor)
{
    const volatile struct svc_args *a = (const volatile struct svc_args *)ARGS;
    const volatile uint8_t *cdb = (const volatile uint8_t *)(descriptor + CDB_OFFSET);
    uint32_t op, a0, a1, a2 = 0, a3 = 0;
    int st = ST_OK, valid;

    if (cdb[10] == CDB_TAG) {
        op = cdb[11]; a0 = le32(cdb + 2); a1 = le32(cdb + 12);
        valid = 1;
    } else {
        op = a->op; a0 = a->a0; a1 = a->a1; a2 = a->a2; a3 = a->a3;
        valid = a->magic == SVC_MAGIC;
    }

    for (unsigned i = 0; i < 16; ++i) reply[i] = 0;
    reply[0] = REPLY_MAGIC;
    reply[1] = op;

    if (!valid) {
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
    case OP_PMU_POKE: reply[3] = a1 & 0xffu; st = pmu_xfer(a0 & 0xffu, 1, &reply[3]); break;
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
