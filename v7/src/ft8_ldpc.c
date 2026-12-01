#include "ft8_ldpc.h"
#include "constants.h"

#include <stdbool.h>
#include <stddef.h>

static int16_t clip(int value)
{
    return (int16_t)(value > 1023 ? 1023 : value < -1023 ? -1023 : value);
}

/* 标准校验矩阵共 83 行，前六个边索引均有效，第七个为零表示六条边。 */
static unsigned row_degree(const uint8_t row[7])
{
    return 6u + (row[6] != 0);
}

static int syndrome(const uint8_t *bits)
{
    int errors = 0;
    for (unsigned check = 0; check < FTX_LDPC_M; ++check) {
        unsigned parity = 0;
        for (unsigned e = 0; e < row_degree(kFTX_LDPC_Nm[check]); ++e) {
            parity ^= bits[kFTX_LDPC_Nm[check][e] - 1];
        }
        errors += (int)parity;
    }
    return errors;
}

/* 分层归一化最小和译码。每行先减去旧的校验消息，再把更新后的置信度交给下一行。
 * 对数似然比保留 3 位小数位（二进制），正值倾向于 0。校验消息乘 3/4，降低过强估计。 */
bool ft8_ldpc_decode_serviced(const float *log_likelihood, int max_iterations, uint8_t *bits, int *errors,
                              ftx_service_fn service, void *context)
{
    int16_t belief[FTX_LDPC_N];
    int16_t message[FTX_LDPC_M][7] = {{0}};
    for (unsigned i = 0; i < FTX_LDPC_N; ++i) {
        float llr = -8.0f * log_likelihood[i];
        belief[i] = clip((int)(llr < 0 ? llr - 0.5f : llr + 0.5f));
    }
    *errors = FTX_LDPC_M;
    for (int iteration = 0; iteration <= max_iterations; ++iteration) {
        if (service && service(context))
            return false;
        bool nonzero = false;
        for (unsigned i = 0; i < FTX_LDPC_N; ++i) {
            bits[i] = belief[i] < 0;
            nonzero |= bits[i] != 0;
        }
        /* 全零判决也能满足奇偶约束，静音时出现这种结果应作为失败返回。 */
        *errors = nonzero ? syndrome(bits) : FTX_LDPC_M;
        if (!nonzero || !*errors || iteration == max_iterations) {
            return true;
        }
        for (unsigned check = 0; check < FTX_LDPC_M; ++check) {
            /* 每八行检查一次，允许在一轮译码内响应键盘和定位输入。 */
            if ((check & 7u) == 0u && service && service(context))
                return false;
            const uint8_t *variables = kFTX_LDPC_Nm[check];
            unsigned degree = row_degree(kFTX_LDPC_Nm[check]);
            int16_t extrinsic[7];
            unsigned min = 2048, second = 2048, min_edge = 0, sign = 0;
            for (unsigned e = 0; e < degree; ++e) {
                int value = belief[variables[e] - 1] - message[check][e];
                extrinsic[e] = (int16_t)value;
                sign ^= (unsigned)(value < 0);
                unsigned magnitude = (unsigned)(value < 0 ? -value : value);
                if (magnitude < min) {
                    second = min;
                    min = magnitude;
                    min_edge = e;
                } else if (magnitude < second) {
                    second = magnitude;
                }
            }
            for (unsigned e = 0; e < degree; ++e) {
                int magnitude = (int)((3 * (e == min_edge ? second : min) + 2) >> 2);
                int update = sign ^ (unsigned)(extrinsic[e] < 0) ? -magnitude : magnitude;
                message[check][e] = clip(update);
                belief[variables[e] - 1] = clip(extrinsic[e] + message[check][e]);
            }
        }
    }
    return true;
}

void ft8_ldpc_decode(const float *log_likelihood, int max_iterations, uint8_t *bits, int *errors)
{
    (void)ft8_ldpc_decode_serviced(log_likelihood, max_iterations, bits, errors, NULL, NULL);
}
