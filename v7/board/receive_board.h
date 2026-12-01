#ifndef K10_RECEIVE_BOARD_H
#define K10_RECEIVE_BOARD_H

#include "gnss.h"

/* 任一使用方开启时保留对应外设。两个解码器同用一条采样链。 */
#define K10_HAS_GNSS (K10_FEATURE_DOPPLER || K10_FEATURE_FT8 || K10_FEATURE_APRS)
#define K10_HAS_ADC (K10_FEATURE_CW || K10_FEATURE_FT8 || K10_FEATURE_APRS)
#define K10_HAS_SPECTRUM (K10_FEATURE_BK_SPECTRUM || K10_FEATURE_SI4732)
#define K10_HAS_FM_RADIO (K10_FEATURE_SI4732 || K10_FEATURE_BK1080)

#define RX_PCM_BLOCK 96
#define BK4829_STOCK_BANDS 7

/* PY32F071 与 BK4829 间的板级接口，频率参数统一为 Hz。 */
bool bk4829_probe(void);
struct bk_register { uint8_t reg; uint16_t value; } __attribute__((packed));
void bk4829_write_table(const struct bk_register *table, unsigned count);
#define BK4829_WRITE_TABLE(t) bk4829_write_table((t), sizeof(t) / sizeof((t)[0]))
void bk4829_write_register(uint8_t reg, uint16_t value);
uint16_t bk4829_read_register(uint8_t reg);
void bk4829_set_output(unsigned gpio, bool on);
uint32_t bk4829_dcs_word(uint32_t code);
bool bk4829_frequency_supported(uint32_t hz);
unsigned bk4829_stock_band(uint32_t hz);
bool bk4829_stock_limits(unsigned band, uint32_t *low_hz, uint32_t *high_hz);
bool bk4829_tune_rx_hz(uint32_t hz);
bool bk4829_sweep_rx_hz(uint32_t hz);
uint32_t bk4829_rx_hz(void);
bool bk4829_begin_sweep(void);
bool bk4829_end_sweep(void);
enum bk4829_audio { BK4829_AUDIO_FM, BK4829_AUDIO_AM, BK4829_AUDIO_USB };
void bk4829_set_audio(enum bk4829_audio mode);
void bk4829_set_channel_audio(enum bk4829_audio mode, bool narrow);
void bk4829_rx_sleep(bool sleep);
void bk4829_squelch_stop(void);
bool bk4829_vox_configure(bool on, uint8_t level);
bool bk4829_vox_active(void);
bool bk4829_vox_rising(uint32_t now);
bool bk4829_vox_ready(uint32_t now);
void bk4829_vox_block(void);
void bk4829_vox_tx_begin(void);
bool bk4829_vox_tx_poll(uint32_t now);
enum bk4829_tone_type {
    BK_TONE_NONE, BK_TONE_CTCSS, BK_TONE_DCS, BK_TONE_DCS_INVERTED,
    BK_TONE_RAW23, BK_TONE_RAW24, BK_TONE_WEATHER, BK_TONE_WEATHER_SCAN
};
#define BK_TONE_SPLIT (1u << 31)
enum { BK_SIGNAL_CHANNEL = 1u, BK_SIGNAL_FIVE = 2u, BK_SIGNAL_APRS = 4u };
void bk4829_squelch_start(uint32_t nominal_hz, uint8_t level, uint32_t rx_tone, uint8_t signaling);
/* 以 NUL 结尾，空串表示当前没有正在显示的接收码。 */
const char *bk4829_received_digits(void);
bool bk4829_carrier_present(void);
bool bk4829_aprs_carrier(void);
bool bk4829_receiving(void);
#if K10_HAS_FM_RADIO
void bk4829_fm_watch(bool enable);
bool bk4829_fm_call(void);
#endif
enum bk4829_scan_state { BK_SCAN_OFF, BK_SCAN_MUTED, BK_SCAN_AUDIO };
bool bk4829_scan_rx_qualified(void);
void bk4829_scan_audio(enum bk4829_scan_state state);
void bk4829_set_audio_gate(bool enable);
enum bk_beep { BK_BEEP_KEY, BK_BEEP_REJECT, BK_BEEP_RING };
void bk4829_beep(enum bk_beep kind, uint32_t now);
bool bk4829_ringing(void);
bool bk4829_key_beep_poll(uint32_t now);
void bk4829_key_beep_stop(void);
#if K10_FEATURE_WX
void bk4829_weather_audio(bool enable);
#endif
void bk4829_squelch_monitor(bool enable);
void bk4829_squelch_poll(uint32_t now);
bool bk4829_read_strength(uint8_t *strength);
void bk4829_rx_off(void);
void bk4829_gnss_power(bool on);

bool gnss_uart_start(uint32_t now);
void gnss_uart_stop(void);
void gnss_uart_poll(struct gnss_receiver *receiver, uint32_t now);

bool rx_adc_start(void);
void rx_adc_stop(void);
/* 返回 1 表示拿到完整连续的音频块，0 表示等待，-1 表示覆盖或 DMA 故障。 */
int rx_adc_take(int16_t pcm[RX_PCM_BLOCK]);

#endif
