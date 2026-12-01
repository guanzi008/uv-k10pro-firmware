/* SPDX-License-Identifier: MIT */
#ifndef K10_NOR_SETTINGS_H
#define K10_NOR_SETTINGS_H
#include <stdbool.h>
#include <stdint.h>

#define K10_SETTINGS_ATTRIBUTES 0x11000u
#define K10_SETTINGS_VFO       0x10000u
#define K10_SETTINGS_RADIO     0x12000u
#define K10_FM_STATE           (K10_SETTINGS_RADIO + 0x100u)
#define K10_FM_PRESETS         (K10_FM_STATE + 16u)
#define K10_FM_PRESET_COUNT    32u
#define K10_SETTINGS_GENERAL   0x13000u
#define K10_SETTINGS_BOOKMARKS 0x15000u
#define K10_SETTINGS_SCAN      0x16000u
#define K10_SETTINGS_CONTACTS  0x1a000u
#define K10_SETTINGS_APRS      0x1e000u
#define K10_APRS_HISTORY       0x22000u
#define K10_APRS_RING_BYTES    0x4000u
#define K10_SETTINGS_MESSAGES  0x2e000u
#define K10_SETTINGS_MESSAGE_END 0x32000u
#define K10_SETTINGS_OWNER     0xc0000u
#define K10_SETTINGS_MANIFEST  0xc1000u
#define K10_SETTINGS_IMAGE     0xc2000u
#define K10_SETTINGS_MEMORY    0xc3000u
#define K10_SETTINGS_SECTOR    4096u
#define K10_SETTINGS_PAGE      256u

/* 此接口只允许更新列出的事务扇区和原厂信道区，不提供解锁或修改芯片保护寄存器的命令。 */
bool nor_settings_erase(uint32_t sector);
bool nor_settings_program(uint32_t address, const void *data, unsigned length);
#endif
