#ifndef K10_GOERTZEL_H
#define K10_GOERTZEL_H

#include <stdint.h>

struct goertzel {
    int32_t q1, q2;
};

/* 将状态分成高位整数和低 14 位，逐样本乘法可用 32 位完成。输入端先缩小 PCM
 * 幅度并避开直流，防止长窗累积过大；每窗结束时才用 64 位计算功率。 */
/* 每个 PCM 样本要在两组滤波器反复计算。跨文件优化时仍内联这两次 32 位乘法。 */
static inline __attribute__((always_inline)) int32_t goertzel_mul(int32_t value, int32_t coefficient)
{
    return (value >> 14) * coefficient + (((value & 16383) * coefficient + 8192) >> 14);
}

static inline void goertzel_push(struct goertzel *filter, int32_t sample, int32_t coefficient)
{
    int32_t next = sample + goertzel_mul(filter->q1, coefficient) - filter->q2;
    filter->q2 = filter->q1;
    filter->q1 = next;
}

static inline uint64_t goertzel_power(struct goertzel *filter, int32_t coefficient)
{
    int64_t power = (int64_t)filter->q1 * filter->q1 + (int64_t)filter->q2 * filter->q2 -
                    (int64_t)filter->q1 * goertzel_mul(filter->q2, coefficient);
    *filter = (struct goertzel){0};
    return power > 0 ? (uint64_t)power : 0;
}

int32_t goertzel_coefficient(double tone_hz, unsigned sample_rate);

#endif
