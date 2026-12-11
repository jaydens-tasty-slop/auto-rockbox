/* BASE (--defsym) is the load address: code + data in BASE..BASE+0xa00, the
 * stack below BASE+0xc00, args/result at BASE+0xc00 (svc.c), the SPI
 * bounce buffer at BASE+0xd00, a 4 KiB stage at BASE+0x1000. */
ENTRY(_start)
MEMORY { CODE (rwx) : ORIGIN = BASE, LENGTH = 0xa00 }
__stack_top = BASE + 0xc00;
SECTIONS {
    .text : { KEEP(*(.entry)) *(.text*) *(.rodata*) *(.data*) } > CODE
    .bss (NOLOAD) : { *(.bss*) *(COMMON) } > CODE
    /DISCARD/ : { *(.ARM.*) *(.comment) }
}
