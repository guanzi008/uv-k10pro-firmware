#include <stdint.h>
#include <string.h>

/* 对齐有效位后，用整数余数求商。根据结果指数提前停止，最后一次比较同时
 * 处理正常数与次正规数的最近偶数舍入；NaN 传播保留原数据与符号。 */
static int normalize(uint64_t *significand, unsigned exponent, uint64_t one)
{
    if (exponent) {
        *significand |= one;
        return (int)exponent;
    }
    int result = 1;
    while (*significand < one) {
        *significand <<= 1;
        --result;
    }
    return result;
}

static uint64_t quotient(uint64_t a, uint64_t b, unsigned precision, unsigned max_exp)
{
    uint64_t one = UINT64_C(1) << precision;
    uint64_t infinity = (uint64_t)max_exp << precision;
    uint64_t sign_bit = infinity + one;
    uint64_t sign = (a ^ b) & sign_bit;
    uint64_t x = a & (sign_bit-1), y = b & (sign_bit-1);
    if (x > infinity) return a | (one >> 1);
    if (y > infinity) return b | (one >> 1);
    if ((!x && !y) || (x == infinity && y == infinity)) return infinity | (one >> 1);
    if (!y || x == infinity) return sign | infinity;
    if (!x || y == infinity) return sign;
    a = x & (one-1);
    b = y & (one-1);
    int exponent = normalize(&a, x >> precision, one) - normalize(&b, y >> precision, one) + (int)(max_exp >> 1);
    if (a < b) {
        a <<= 1;
        --exponent;
    }
    if (exponent >= (int)max_exp) return sign | infinity;
    int places = (int)precision;
    uint64_t base = 0;
    if (exponent > 0)
        base = (uint64_t)(exponent-1) << precision;
    else {
        places += exponent-1;
        if (places < 0) return sign | (uint64_t)(places == -1 && a != b);
    }
    uint64_t q = 1, rem = a - b;
    while (places--) {
        rem <<= 1;
        q <<= 1;
        if (rem >= b) {
            rem -= b;
            ++q;
        }
    }
    rem <<= 1;
    if (rem > b || (rem == b && (q & 1u))) ++q;
    return sign | (base + q);
}

double __aeabi_ddiv(double a, double b)
{
    uint64_t x,y;
    memcpy(&x,&a,sizeof x);
    memcpy(&y,&b,sizeof y);
    x = quotient(x,y,52,2047);
    memcpy(&a,&x,sizeof a);
    return a;
}

float __aeabi_fdiv(float a, float b)
{
    uint32_t x,y;
    memcpy(&x,&a,sizeof x);
    memcpy(&y,&b,sizeof y);
    x = (uint32_t)quotient(x,y,23,255);
    memcpy(&a,&x,sizeof a);
    return a;
}

/* 非零被舍弃的尾数位合并到最低位，三个低位足够判断与半个 ulp 的距离。 */
static uint64_t shift_sticky(uint64_t value, unsigned shift)
{
    if (!shift) return value;
    if (shift >= 64) return value != 0;
    return (value >> shift) | ((value << (64-shift)) != 0);
}

static uint64_t finish(uint64_t sum, int exponent, unsigned precision, unsigned max_exp, uint64_t sign)
{
    uint64_t one = UINT64_C(1) << precision;
    if (sum >= one << 4) {
        sum = shift_sticky(sum,1);
        ++exponent;
    }
    if (exponent >= (int)max_exp) return sign | ((uint64_t)max_exp << precision);
    if (exponent <= 0) {
        sum = shift_sticky(sum,(unsigned)(1-exponent));
        exponent = 1;
    }
    uint64_t rounded = (sum >> 3) + ((sum & 7u) > 4 || (sum & 15u) == 12);
    return sign | (((uint64_t)(exponent-1) << precision) + rounded);
}

static uint64_t double_sum_or_product(uint64_t a, uint64_t b, int product)
{
    const unsigned precision = 52, max_exp = 2047;
    uint64_t one = UINT64_C(1) << precision;
    uint64_t inf = (uint64_t)max_exp << precision;
    uint64_t sign_bit = inf + one;
    uint64_t sign = (a ^ b) & sign_bit;
    uint64_t x = a & (sign_bit-1), y = b & (sign_bit-1);
    if (x > inf) return a | (one >> 1);
    if (y > inf) return b | (one >> 1);
    /* 将绝对值大的数放在前面，决定加法的对齐方向及异号相减的结果符号。 */
    if (x < y) {
        uint64_t tmp = a; a = b; b = tmp;
        tmp = x; x = y; y = tmp;
    }
    uint64_t left = x & (one-1), right = y & (one-1);
    int e = x >> precision, f = y >> precision;
    if (product) {
        if (x == inf) return y ? sign | inf : inf | (one >> 1);
        if (!y) return sign;
        e = normalize(&left,e,one) + normalize(&right,f,one) - (int)(max_exp >> 1);
        /* 53 位有效数按 26 位分段。乘积低 49 位仅用于判定粘滞位。 */
        const uint32_t mask = (UINT32_C(1) << 26) - 1u;
        uint32_t al = (uint32_t)left & mask, ah = (uint32_t)(left >> 26);
        uint32_t bl = (uint32_t)right & mask, bh = (uint32_t)(right >> 26);
        uint64_t lo = (uint64_t)al * bl;
        uint64_t middle = (uint64_t)al * bh + (uint64_t)ah * bl + (lo >> 26);
        uint64_t high = (uint64_t)ah * bh + (middle >> 26);
        uint64_t acc = (high << 3) | ((middle >> 23) & 7u) |
                       ((lo & mask) != 0 || ((uint32_t)middle & 0x7fffffu) != 0);
        return finish(acc,e,precision,max_exp,sign);
    }
    if (x == inf) return y == inf && sign ? inf | (one >> 1) : a;
    if (!y) return x ? a : (a & b);
    if (e) left |= one; else e = 1;
    if (f) right |= one; else f = 1;
    left <<= 3;
    right = shift_sticky(right<<3,(unsigned)(e-f));
    if (sign) {
        left -= right;
        if (!left) return 0;
        while (e > 1 && left < one << 3) {
            left <<= 1;
            --e;
        }
    } else left += right;
    return finish(left,e,precision,max_exp,a & sign_bit);
}

static double double_op(double a, double b, int product)
{
    uint64_t x, y;
    memcpy(&x, &a, sizeof x);
    memcpy(&y, &b, sizeof y);
    x = double_sum_or_product(x,y,product);
    memcpy(&a, &x, sizeof a);
    return a;
}

double __aeabi_dadd(double a, double b)
{
    return double_op(a,b,0);
}

double __aeabi_dmul(double a, double b)
{
    return double_op(a,b,1);
}
