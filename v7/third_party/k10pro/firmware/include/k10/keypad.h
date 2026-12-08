/* SPDX-License-Identifier: MIT */
#ifndef K10_KEYPAD_H
#define K10_KEYPAD_H

#include <stdbool.h>
#include <stdint.h>

#define KEYPAD_NONE UINT8_C(0xff)
#define KEYPAD_VFO_MR UINT8_C(11)
#define KEYPAD_BAND UINT8_C(16)
#define KEYPAD_PTT UINT8_C(21)
#define KEYPAD_PERIOD_MS UINT32_C(10)

enum keypad_error {
    KEYPAD_OK = 0,
    KEYPAD_DISABLED = 1,
    KEYPAD_NOT_INITIALIZED = 2,
    KEYPAD_INVALID_ARGUMENT = 3
};

enum keypad_event {
    KEYPAD_PRESS = 1u << 0,
    KEYPAD_RELEASE = 1u << 1,
    KEYPAD_PTT_PRESS = 1u << 2,
    KEYPAD_PTT_RELEASE = 1u << 3,
    KEYPAD_HELD = 1u << 4,
    KEYPAD_REPEAT = 1u << 5,
    KEYPAD_RELEASE_HELD = 1u << 6
};

struct keypad_state {
    uint8_t raw_key;
    uint8_t key;
    uint8_t previous_key; /* released key if KEYPAD_RELEASE is set */
    uint8_t events;
    bool raw_ptt;
    bool ptt;
};

/* KEYPAD=1 会将 PA14 用作矩阵行。每 10 ms 由主循环调用一次；
 * 原始 PTT、电平去抖、矩阵长按和方向键连发分别报告。 */
bool keypad_init(void);
bool keypad_poll(uint32_t now_ms, struct keypad_state *state);
enum keypad_error keypad_last_error(void);
const char *keypad_label(uint8_t code);

#endif
