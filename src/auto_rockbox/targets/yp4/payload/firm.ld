/* The FIRM prefix: the boot loader copies 0x1000 bytes here and calls +1 */
ENTRY(_start)
MEMORY { PREFIX (rwx) : ORIGIN = 0x804c00, LENGTH = 0x1000 }
SECTIONS {
    .text : { KEEP(*(.entry)) *(.text*) *(.rodata*) *(.data*) } > PREFIX
    .bss (NOLOAD) : { *(.bss*) *(COMMON) } > PREFIX
    /DISCARD/ : { *(.ARM.*) *(.comment) }
}
