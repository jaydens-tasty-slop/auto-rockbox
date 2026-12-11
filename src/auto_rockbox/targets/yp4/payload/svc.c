/* SL6806 download-mode service payload.
 *
 * Runs inside the boot ROM's USB run command (exec_ret), on a private stack,
 * at BASE (svc.ld; the host picks a region the ROM leaves alone). The host
 * writes a struct svc_args at ARGS and runs `exec_ret BASE+1 64`; the 64-byte
 * reply goes to the ROM's reply buffer and is mirrored at RESULT.
 *
 * Bring-up stage: INFO reads only the core's own system registers, and
 * READ32/WRITE32 go wherever the host points them. Peripheral operations
 * (NOR, PMU, resets) come with their clean-room facts.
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

enum op { OP_INFO = 0, OP_READ32 = 1, OP_WRITE32 = 2 };
enum status { ST_OK = 0, ST_BAD_ARGS = 1 };

struct svc_args { uint32_t magic, op, a0, a1, a2; };

static uint32_t reply[16];

void svc_main(uint32_t caller_msp, uint32_t descriptor)
{
    const volatile struct svc_args *a = (const volatile struct svc_args *)ARGS;
    uint32_t op = a->op, a0 = a->a0, a1 = a->a1;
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
