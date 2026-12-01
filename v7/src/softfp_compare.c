#include <stdint.h>
#include <string.h>

/* Cortex-M0+ 的 EABI 软浮点参数通过整型寄存器传入。直接比较 IEEE 754 的
 * 符号和绝对值位，正负零相等，任一 NaN 产生独立的无序结果。 */
enum order { LESS = -1, EQUAL, GREATER, UNORDERED };

static enum order compare_double(double left, double right)
{
    uint64_t a, b;
    memcpy(&a,&left,sizeof a);
    memcpy(&b,&right,sizeof b);
    const uint64_t sign = UINT64_C(1) << 63;
    const uint64_t infinity = UINT64_C(0x7ff0000000000000);
    uint64_t x = a & ~sign, y = b & ~sign;
    if (x > infinity || y > infinity) return UNORDERED;
    if (a == b || !(x | y)) return EQUAL;
    if ((a ^ b) & sign) return a & sign ? LESS : GREATER;
    if (a & sign) return y < x ? LESS : GREATER;
    return x < y ? LESS : GREATER;
}

static enum order compare_float(float left, float right)
{
    uint32_t a, b;
    memcpy(&a,&left,sizeof a);
    memcpy(&b,&right,sizeof b);
    const uint32_t sign = UINT32_C(1) << 31;
    const uint32_t infinity = UINT32_C(0x7f800000);
    uint32_t x = a & ~sign, y = b & ~sign;
    if (x > infinity || y > infinity) return UNORDERED;
    if (a == b || !(x | y)) return EQUAL;
    if ((a ^ b) & sign) return a & sign ? LESS : GREATER;
    if (a & sign) return y < x ? LESS : GREATER;
    return x < y ? LESS : GREATER;
}

/* EABI 各关系返回 0 或 1。无序时六个入口中只有 cmpun 返回 1。 */
#define RELATIONS(prefix, word, compare) \
    int prefix##eq(word a, word b) { return compare(a,b) == EQUAL; } \
    int prefix##lt(word a, word b) { return compare(a,b) == LESS; } \
    int prefix##le(word a, word b) { return compare(a,b) <= EQUAL; } \
    int prefix##ge(word a, word b) { return (unsigned)compare(a,b) <= GREATER; } \
    int prefix##gt(word a, word b) { return compare(a,b) == GREATER; } \
    int prefix##un(word a, word b) { return compare(a,b) == UNORDERED; }
RELATIONS(__aeabi_dcmp, double, compare_double)
RELATIONS(__aeabi_fcmp, float, compare_float)
