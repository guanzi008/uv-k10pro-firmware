/* SPDX-License-Identifier: MIT */
#ifndef K10_SI4732_H
#define K10_SI4732_H

#include <stdbool.h>
#include <stdint.h>

enum si4732_error {
    SI4732_OK = 0,
    SI4732_DISABLED,
    SI4732_NOT_INITIALIZED,
    SI4732_INVALID_ARGUMENT,
    SI4732_BUS_STUCK,
    SI4732_NACK,
    SI4732_TIMEOUT,
    SI4732_COMMAND_ERROR,
    SI4732_UNEXPECTED_PART,
    SI4732_TUNE_MISMATCH
};

struct si4732_revision {
    uint8_t part_number;
    uint8_t firmware_major;
    uint8_t firmware_minor;
    uint16_t patch_id;
    uint8_t component_major;
    uint8_t component_minor;
    uint8_t chip_revision;
};

/* PB8/PB9 open-drain I2C, address 0x11. Starts the on-chip FM receiver using
 * the observed POWER_UP arguments, waits for its crystal, and checks PN=0x20.
 * AM 和 SSB 由单独的模式切换入口管理。
 * The receiver must already be powered and released from hardware reset. */
bool si4732_init(void);
bool si4732_get_revision(struct si4732_revision *revision);

/* Optional explicit receive-only operation, 64.00--108.00 MHz in 10 kHz units.
 * Blocks until STC, acknowledges completion and verifies the readback.
 * No board speaker amplifier, antenna switch or transmit GPIO is touched. */
bool si4732_fm_tune(uint16_t frequency_10khz);
bool si4732_fm_listen_tune(uint16_t frequency_10khz);
bool si4732_fm_setup(uint16_t reference_hz);
bool si4732_fm_rssi(uint8_t *dbuv);
bool si4732_fm_seek(uint16_t low, uint16_t high, uint16_t step, bool upward);
bool si4732_fm_seek_cancel(void);
/* -1 读取失败，0 搜索中，1 到达边界，2 找到电台。 */
int si4732_fm_seek_poll(uint16_t *frequency);

/* 多波段使用已识别的 Si4732。外置 NOR 补丁由板级逐包读取，每包 8 字节。 */
enum si4732_demod { SI4732_AM = 1, SI4732_LSB, SI4732_USB };
bool si4732_power_down(void);
bool si4732_start_am(bool patched);
bool si4732_patch_line(const uint8_t data[8]);
bool si4732_am_filter(void);
bool si4732_am_setup(bool ssb, uint16_t reference_hz);
bool si4732_am_tune(enum si4732_demod mode, uint16_t khz);
bool si4732_bfo(int16_t hz);

enum si4732_error si4732_last_error(void);
uint8_t si4732_last_status(void);

/* Single caller only: the command and bit-banged bus state is not reentrant. */

#endif
