#ifndef V7_VOICE_TX_H
#define V7_VOICE_TX_H

#include "channels.h"

struct voice_tx {
    uint32_t hz, tone;
    uint16_t pa, timeout_half_seconds;
    uint8_t mic_gain, aprs_preset, scrambler;
    bool narrow, call_tone, cw;
    uint8_t roger, ptt_id, aprs_ptt;
    uint16_t tail_ms;
};
enum tx_source { TX_OFF, TX_PTT, TX_APRS, TX_1750, TX_END, TX_VOX, TX_ALARM_RF, TX_ALARM_LOCAL,
                 TX_APRS_BOT, TX_APRS_EOT, TX_PTT_RESUME, TX_CALL_REPLY, TX_CALL_WAIT };

static inline bool tx_packet(enum tx_source source)
{
    return source == TX_APRS || source == TX_APRS_BOT || source == TX_APRS_EOT;
}

/* 按键后从当前 NOR 准备参数，拒绝时返回可在主屏显示的原因。 */
const char *voice_tx_prepare(unsigned side, uint16_t index, const struct channel *channel, bool busy,
                             uint16_t battery_adc, struct voice_tx *tx, enum tx_source source);
bool tx_board_battery_samples(uint16_t *samples, unsigned count);
bool tx_board_battery(uint16_t *average);
/* 物理语音与按下时的信标要求 PC13 持续为低；松手和独立信标要求为高。 */
bool tx_board_start(const struct voice_tx *tx, enum tx_source source);
void tx_board_stop(void);
void voice_scrambler(uint8_t level);
void tx_1750_begin(void);
void tx_alarm_burst(void);
void tx_alarm_local(bool initial);
void tx_alarm_pitch(unsigned step);
void tx_signal_cancel(void);
void tx_dial_key(uint8_t key, bool pressed, const struct channel *channel, uint32_t now);
void tx_dial_poll(uint32_t now);
void tx_dial_cancel(void);
bool tx_id_configure(const struct voice_tx *tx, bool five, const char *contact, bool call_reply);
void tx_id_begin(uint32_t now);
bool tx_id_poll(uint32_t now);
bool tx_id_active(void);
bool tx_id_failed(void);
void tx_end_prepare(const struct voice_tx *tx);
bool tx_end_begin(uint32_t now);
bool tx_end_poll(uint32_t now);
bool tx_end_completed(uint32_t now);

#endif
