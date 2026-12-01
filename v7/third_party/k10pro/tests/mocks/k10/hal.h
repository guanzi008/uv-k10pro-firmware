/* SPDX-License-Identifier: MIT */
#ifndef K10_HAL_H
#define K10_HAL_H
#include <stdbool.h>
#include <stdint.h>
bool hal_clock_known(void);
uint32_t hal_clock_hz(void);
uint32_t hal_millis(void);
void hal_delay_us(uint32_t microseconds);
#endif
