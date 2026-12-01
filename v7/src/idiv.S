/* Cortex-M0+ 无硬件除法。有符号运算共用工具链的无符号除法内核。
 * 输入 r0/r1 = 被除数/除数，输出 r0/r1 = 商/余数；余数与被除数同号。 */
.syntax unified
.cpu cortex-m0plus
.thumb
.section .text.__aeabi_idivmod,"ax",%progbits
.p2align 2
.global __aeabi_idivmod
.type __aeabi_idivmod,%function
.thumb_func
__aeabi_idivmod:
    cmp     r1, #0
    beq     .Lunsigned          /* 保留 __aeabi_idiv0 处理和被除数原值。 */
    movs    r2, r0
    orrs    r2, r1
    bmi     .Lsigned
.Lunsigned:
    ldr     r3, =__aeabi_uidivmod
    bx      r3
.Lsigned:
    push    {r4,r5,r6,lr}      /* 调用时维持栈八字节对齐。 */
    movs    r4, r0
    eors    r4, r1              /* 商的符号。 */
    movs    r5, r0              /* 余数的符号。 */
    bpl     1f
    negs    r0, r0
1:  cmp     r1, #0
    bge     2f
    negs    r1, r1
2:  bl      __aeabi_uidivmod
    cmp     r4, #0
    bge     3f
    negs    r0, r0
3:  cmp     r5, #0
    bge     4f
    negs    r1, r1
4:  pop     {r4,r5,r6,pc}
.size __aeabi_idivmod, .-__aeabi_idivmod
.global __aeabi_idiv, __divsi3
.thumb_set __aeabi_idiv, __aeabi_idivmod
.thumb_set __divsi3, __aeabi_idivmod

/* 将除数快速移到被除数的最高有效位，再逐位减回即可同时得到商与余数。
 * 0、1 以及被除数小于除数都是常见路径。除零经 EABI 的弱处理函数返回。 */
.section .text.__aeabi_uidivmod,"ax",%progbits
.p2align 2
.global __aeabi_uidivmod
.type __aeabi_uidivmod,%function
.thumb_func
__aeabi_uidivmod:
    cmp     r1, #1
    blo     .Ldivide_zero
    bhi     .Ldivide_many
    movs    r1, #0
    bx      lr
.Ldivide_many:
    movs    r2, #0              /* 商 */
    cmp     r0, r1
    blo     .Ludone
    movs    r3, #1              /* 当前商位 */
    push    {r4}
    lsrs    r4, r0, #4
.Lshift4:
    cmp     r1, r4
    bhi     .Lalign
    lsls    r1, r1, #4
    lsls    r3, r3, #4
    b       .Lshift4
.Lalign:
    lsrs    r4, r0, #1
.Lshift1:
    cmp     r1, r4
    bhi     .Lreduce
    lsls    r1, r1, #1
    lsls    r3, r3, #1
    b       .Lshift1
.Lreduce:
    cmp     r0, r1
    blo     .Lunext
    subs    r0, r0, r1
    orrs    r2, r3
.Lunext:
    lsrs    r1, r1, #1
    lsrs    r3, r3, #1
    bne     .Lreduce
    pop     {r4}
.Ludone:
    movs    r1, r0
    movs    r0, r2
    bx      lr
.Ldivide_zero:
    push    {r0,lr}
    movs    r0, #0
    bl      __aeabi_idiv0
    pop     {r1,pc}
.size __aeabi_uidivmod, .-__aeabi_uidivmod
.global __aeabi_uidiv, __udivsi3
.thumb_set __aeabi_uidiv, __aeabi_uidivmod
.thumb_set __udivsi3, __aeabi_uidivmod
