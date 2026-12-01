#ifndef V7_SIDE_KEYS_H
#define V7_SIDE_KEYS_H

#include <stdbool.h>
#include <stdint.h>

struct channel;
void side_keys_init(void);
void side_keys_reload(void);
bool side_key_event(uint8_t key, bool pressed, bool held, uint32_t now);
bool side_keys_clock(char out[9]);
uint32_t side_keys_rtc_seconds(void);
/* 机身日期与时间输入以十进制 YYYYMMDD、HHMMSS 表示，RTC 保存 UTC 秒数。 */
bool side_keys_datetime(uint32_t *date, uint32_t *time);
bool side_keys_valid_date(uint32_t date);
bool side_keys_set_datetime(uint32_t date, uint32_t time);
void side_keys_cycle_power(unsigned side, uint16_t index, struct channel *channel);
bool side_keys_vox_enabled(void);

#endif
