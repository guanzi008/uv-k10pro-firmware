#ifndef V7_CHANNELS_H
#define V7_CHANNELS_H

#include <stdbool.h>
#include <stdint.h>

#define CHANNEL_COUNT 999u
#define CHANNEL_NAME_BYTES 16u
#define VFO_INDEX UINT16_MAX
#define WEATHER_FIRST 1006u
#define WEATHER_COUNT 10u

static inline bool channel_is_weather(uint16_t index)
{
    return K10_FEATURE_WX && index >= WEATHER_FIRST && index < WEATHER_FIRST + WEATHER_COUNT;
}

enum channel_audio { CHANNEL_FM, CHANNEL_AM, CHANNEL_USB, CHANNEL_CW };

struct channel {
    uint32_t hz, step_hz;
    enum channel_audio audio;
    uint8_t name[CHANNEL_NAME_BYTES + 1];
    bool narrow;
    uint8_t squelch, scan_list;
    uint8_t tx_power;   /* 原厂功率档，能力为两档或三档时分别取 0–1 或 0–2。 */
    uint8_t signaling;  /* 选呼、五音类型和本信道的 APRS 接收开关。 */
    uint8_t scrambler;
    uint32_t rx_tone;  /* 高字节为接收亚音类型和异频标志，低 24 位为频率或码字。 */
    int32_t rx_shift_hz; /* 反向接收的显示频率与记录第一频率之差。 */
};

static inline uint32_t channel_base_frequency(const struct channel *channel)
{
    int32_t hz = (int32_t)channel->hz - channel->rx_shift_hz;
    return hz > 0 ? (uint32_t)hz : 0;
}

enum channel_display_mode { SHOW_FREQUENCY, SHOW_CHANNEL_ID, SHOW_CHANNEL_NAME, SHOW_FREQUENCY_NAME };
struct channel_startup {
    uint16_t current[2], vfo[2];  /* 999–1005 对应七个 VFO 频段。 */
    uint8_t active_side, bands, watch_hold_s, scan_resume; /* 0 表示关闭双守候，1–10 为接收结束后的停留秒数。 */
    uint8_t display_mode;
#if K10_FEATURE_WX
    uint16_t weather[2], memory[2];
    uint8_t weather_squelch;
    bool weather_scan;
#endif
};

/* 索引 0 对应 CH001。记录读取成功后才更新调用者的 channel。 */
void channels_invalidate_attributes(void);
bool channels_band_table(uint8_t group, uint32_t *table);
bool channels_scrambler(uint8_t raw, uint8_t *level);
uint32_t channels_tone_word(unsigned type, uint32_t value);
uint32_t channels_tone(const uint8_t record[64], bool transmit, bool split);
bool channels_valid(uint16_t index, uint8_t bands);
void channels_decode_name(uint8_t *out, const uint8_t *data, unsigned bytes);
bool channels_read(uint16_t index, struct channel *channel);
/* 全部为原厂 10 Hz 单位。grid 为片内频段起点，band_low/high 为此机启用的接收界限。 */
struct vfo_window { uint32_t grid, band_low, band_high, low, high; };
bool channels_vfo_band(unsigned band, struct vfo_window *window);
bool channels_vfo_window(unsigned side, const struct channel *channel, struct vfo_window *window);
uint32_t channels_vfo_arrow(const struct channel *channel, bool forward);
uint32_t channels_vfo_step(const struct vfo_window *window, uint32_t hz, uint32_t step_hz, bool forward);
bool channels_vfo(unsigned side, struct channel *channel);
void channels_startup(struct channel_startup *startup);
/* side 为 A=0 或 B=1，返回普通信道或天气预置索引，VFO 返回 VFO_INDEX。 */
uint16_t channels_restore_side(const struct channel_startup *startup, unsigned side,
                               struct channel *vfo, struct channel *active);
bool channels_next(uint16_t current, bool forward, uint8_t bands, uint16_t *index, struct channel *channel);
/* 从普通信道书签本身开始，跳过空槽和被禁用的频段，必要时回到 CH001。 */
bool channels_restore_memory(uint8_t bands, uint16_t *index, struct channel *channel);
#if K10_FEATURE_WX
bool channels_weather(uint16_t index, uint8_t squelch, struct channel *channel);
#endif
uint32_t channels_satellite_profile(char lines[2][70]);
uint16_t channels_cw_offset_hz(void);
uint8_t channels_tx_power_max(void);

#endif
