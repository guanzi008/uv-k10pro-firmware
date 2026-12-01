#ifndef K10_FT8_LDPC_H
#define K10_FT8_LDPC_H

#include <stdint.h>
#include "decode.h"

/* 输入 174 个软判决，输出对应的 174 位硬判决。errors 为未满足的校验数，0 表示通过。 */
void ft8_ldpc_decode(const float *log_likelihood, int max_iterations, uint8_t *bits, int *errors);
bool ft8_ldpc_decode_serviced(const float *log_likelihood, int max_iterations, uint8_t *bits, int *errors,
                              ftx_service_fn service, void *context);

#endif
