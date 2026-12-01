.syntax unified
.cpu cortex-m0plus
.thumb

/* 此芯片没有 FPU。第二个操作数翻转符号后复用 EABI 加法，
 * 保留其舍入、无穷、次正规数及有符号零处理。双精度沿用 v6 已用的实现。 */
.section .text.__aeabi_dsub,"ax",%progbits
.global __aeabi_dsub
.type __aeabi_dsub, %function
.thumb_func
__aeabi_dsub:
    push {r4, lr}
    movs r4, #1
    lsls r4, r4, #31
    eors r3, r4
    bl __aeabi_dadd
    pop {r4, pc}
.size __aeabi_dsub, . - __aeabi_dsub

.section .text.__aeabi_fsub,"ax",%progbits
.global __aeabi_fsub
.type __aeabi_fsub, %function
.thumb_func
__aeabi_fsub:
    movs r2, #1
    lsls r2, r2, #31
    eors r1, r2
    ldr r2, =__aeabi_fadd
    bx r2
.size __aeabi_fsub, . - __aeabi_fsub
