/* SL6806 ROM run-command entry. The ROM calls the payload with r4 = its USB
 * descriptor (0x800df8); the reply buffer's address is the word at r4+8 and
 * the reply length the halfword at r4+6 (smartlink_flash's SL6806 read_mem
 * stub, README Credits). Switch to a private stack, run svc_main, publish a
 * 64-byte reply and return to the ROM. */
.syntax unified
.cpu cortex-m4
.thumb
.section .entry,"ax"
.global _start
.thumb_func
_start:
    push {r4-r11, lr}
    ldr r1, =0x800df8
    cmp r4, r1
    bne 1f
    add r0, sp, #36          @ caller MSP before our push
    mov r5, sp
    ldr r2, =__stack_top
    mov sp, r2
    mov r1, r4
    bl svc_main
    mov sp, r5
    movs r1, #64
    strh r1, [r4, #6]
1:  pop {r4-r11, pc}
.ltorg
