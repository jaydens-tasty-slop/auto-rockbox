/* FIRM prefix entry (0x804c01, called by the boot loader). firm_main
 * returns only when it can't set the boot reason; returning to the boot
 * loader then lands in download mode (Y4-F-0008). */
.syntax unified
.cpu cortex-m4
.thumb
.section .entry,"ax"
.global _start
.thumb_func
_start:
    push {r4, lr}
    bl firm_main
    pop {r4, pc}
