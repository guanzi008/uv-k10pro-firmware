#ifndef V7_RECEIVER_H
#define V7_RECEIVER_H

#include <stdbool.h>
#include <stdint.h>

/* 编号与数字菜单一一对应。编译裁剪保留已分配的编号。 */
enum receive_mode {
    RECEIVE_IDLE, RECEIVE_SPECTRUM, RECEIVE_DOPPLER, RECEIVE_CW, RECEIVE_FT8, RECEIVE_FM,
    RECEIVE_BROADCAST, /* 从 Si4732 频谱页内选择 LW/MW/SW/SSB。 */
    RECEIVE_CPS, RECEIVE_FM_RADIO, RECEIVE_APRS
};

enum receiver_result {
    RECEIVER_OK, RECEIVER_BAD_ARGUMENT, RECEIVER_IO_ERROR, RECEIVER_NO_SI4732
};

bool receiver_set_tle(const char *line1, const char *line2);
enum receiver_result receiver_start(enum receive_mode mode, uint32_t frequency, uint32_t option, uint32_t now);
bool receiver_stop(void);
void receiver_poll(uint32_t now);
bool receiver_background_position(bool on, uint32_t now);
enum position_status { POSITION_OFF, POSITION_WAIT, POSITION_FIX };
enum position_status receiver_draw_position(uint8_t *framebuffer, uint32_t now);
void receiver_background_poll(uint32_t now);
#if K10_FEATURE_APRS
void receiver_aprs_compose(const char *preset, uint32_t now);
bool receiver_background_audio_active(void);
void receiver_background_audio_stop(void);
bool receiver_aprs_prepare_beacon(uint32_t now);
void receiver_aprs_begin_prepared(uint32_t now);
bool receiver_aprs_reply_due(uint32_t now);
bool receiver_aprs_prepare_reply(uint32_t now);
bool receiver_aprs_cancel_reply(void);
void receiver_aprs_finished(uint32_t now, bool completed);
#else
static inline bool receiver_background_audio_active(void) { return false; }
static inline void receiver_background_audio_stop(void) {}
#endif
void receiver_key(uint8_t key);
#if K10_FEATURE_SI4732 || K10_FEATURE_BK1080
bool receiver_cancel_fm_scan(void);
#endif
bool receiver_active(void);
#if K10_FEATURE_SI4732 || K10_FEATURE_BK1080
bool receiver_fm_ignores_ptt(void);
#endif
enum receive_mode receiver_current(void);
uint32_t receiver_refresh_period(void);
bool receiver_refresh_needed(void);
bool receiver_draw(uint8_t *framebuffer, uint32_t now);

#endif
