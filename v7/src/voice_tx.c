#include "voice_tx.h"
#include "receive_board.h"
#include "k10/spi_nor.h"

#include <string.h>

static bool transmit_allowed(uint32_t hz, uint32_t *low, uint32_t *high)
{
    unsigned band = bk4829_stock_band(hz);
    uint8_t policy[3], flag;
    uint32_t table;
    if (!bk4829_stock_limits(band, low, high) || !spi_nor_read(0x19008, policy, sizeof policy) ||
        policy[0] > 1 || policy[2] > 1 || !channels_band_table(policy[1], &table) ||
        !spi_nor_read(table + 8 + band, &flag, 1) || flag != 1)
        return false;
    if (policy[0]) {
        /* 发射有独立的 +80/+112 边界和 +8 开关。无法识别的配置保留禁止发射。 */
        uint32_t lower, upper;
        if (!spi_nor_read(table + 80 + 4 * band, &lower, 4) ||
            !spi_nor_read(table + 112 + 4 * band, &upper, 4))
            return false;
        if (lower < *low / 10u || lower > *high / 10u || upper < *low / 10u ||
            upper > *high / 10u || lower >= upper)
            return false;
        if (hz / 10u < lower || hz / 10u > upper)
            return false;
    }
    return true;
}

static uint8_t interpolate(uint32_t x, uint32_t lo, uint32_t hi, uint8_t a, uint8_t b)
{
    /* 原厂寄存器单位为 10 Hz，在除法前保留精度，包括随频率递减的校准段。 */
    if (x == lo)
        return a;
    if (x == hi)
        return b;
    int32_t product = (int32_t)((x - lo) * (uint32_t)((int)b - a));
    return (uint8_t)(a + product / (int32_t)(hi - lo));
}

static bool pa_setting(uint32_t hz, uint32_t low, uint32_t high, uint8_t level, uint16_t *word)
{
    static const uint32_t centers[] = {5000000, 12200000, 14600000, 26200000, 37500000, 43500000, 52500000};
    unsigned band = bk4829_stock_band(hz);
    uint8_t bank[10];
    if (band >= BK4829_STOCK_BANDS || level > 2 ||
        !spi_nor_read(0x200a8u + 16u * band, bank, sizeof bank))
        return false;
    const uint8_t *points = bank + level * 3u;
    if (bank[9] > 63 || !points[0] || !points[1] || !points[2] ||
        points[0] == 255 || points[1] == 255 || points[2] == 255)
        return false;
    uint32_t x = hz / 10u, mid = centers[band];
    /* 0x08005860 正好位于校准边界时直接采用相应端点。 */
    uint8_t bias = x <= mid ? interpolate(x, low / 10u, mid, points[0], points[1]) :
                              interpolate(x, mid, high / 10u, points[1], points[2]);
    *word = (uint16_t)(bias << 8) | 0x80u | bank[9];
    return true;
}

#if K10_FEATURE_APRS
/* 原厂 0x08005492 以信道+9的 1–8 索引选用 APRS 表。独立带宽、功率、亚音和频率
 * 只在发这一帧期间使用。所有频点都要经过下方同一个区域许可与发射校准检查。 */
static const char *packet_preset(unsigned preset, struct voice_tx *tx, uint8_t *power)
{
    uint8_t config[11];
    uint32_t units, value;
    if (!spi_nor_read(0x1e009u, config, sizeof config) ||
        !spi_nor_read(0x1e0a8u + 4u * (preset - 1u), &units, 4))
        return "APRS PRESET UNREADABLE";
    if (!units || units > 58000000u)
        return "APRS PRESET INVALID";
    tx->hz = units * 10u;
    tx->narrow = config[0] == 1;
    *power = config[2] == 0 ? 0 : 1;
    memcpy(&value, config + 7, 4);
    tx->tone = channels_tone_word(config[1], value);
    if (config[1] && !tx->tone)
        return "APRS TONE INVALID";
    return NULL;
}
#endif

const char *voice_tx_prepare(unsigned side, uint16_t index, const struct channel *channel, bool busy,
                             uint16_t battery_adc, struct voice_tx *tx, enum tx_source source)
{
    if (source == TX_VOX) {
        uint8_t inhibit;
        if (!spi_nor_read(0x19002, &inhibit, 1) || inhibit == 1)
            return "VOX BLOCKED";
    }
    bool cw = channel->audio == CHANNEL_CW;
    if ((channel->audio != CHANNEL_FM && (!cw || source != TX_PTT)) ||
        (index >= CHANNEL_COUNT && index != VFO_INDEX))
        return "TX MODE BLOCKED";
    uint32_t base = channel_base_frequency(channel);
    unsigned band = bk4829_stock_band(base);
    if (side > 1 || band >= BK4829_STOCK_BANDS)
        return "TX BAND BLOCKED";
    uint32_t address = index == VFO_INDEX ? 0x10000u + (2u * band + side) * 64u : 64u * index;
    uint8_t record[64], general[0x1e];
    uint16_t battery[6];
    if (!spi_nor_read(address, record, sizeof record) || !spi_nor_read(0x13000u, general, sizeof general) ||
        !spi_nor_read(0x20118u, battery, sizeof battery))
        return "TX DATA UNAVAILABLE";
    uint8_t ptt_id = !cw && record[0x14] <= 3 ? record[0x14] : 0;
    if (ptt_id && source != TX_PTT && source != TX_VOX && source != TX_CALL_REPLY &&
        source != TX_APRS_BOT && source != TX_APRS_EOT)
        return "TX SIGNAL UNSUPPORTED";
    if (record[0x11] == 1 && busy)
        return "BUSY LOCK";
    /* 四次 ADC_IN8 的均值必须落在原机电池表 1–5 档，低电和过压分别拒绝。 */
    if (!battery[0] || battery[5] > 4095 || battery[5] <= battery[0])
        return "BATTERY CAL MISSING";
    if (battery_adc <= battery[0])
        return "BATTERY LOW";
    if (battery_adc > battery[5])
        return "BATTERY HIGH";

    uint32_t stored, shift;
    memcpy(&stored, record, sizeof stored);
    memcpy(&shift, record + 4, sizeof shift);
    if (index != VFO_INDEX && stored != base / 10u)
        return "RESELECT CHANNEL";
    if (!stored || stored == UINT32_MAX)
        return "TX DATA UNAVAILABLE";
    if (shift > 99999999u)
        return "TX OFFSET INVALID";
    uint32_t hz = base;
    if (record[0x12] != 1 && band != 1 && (record[0x0c] == 1 || record[0x0c] == 2)) {
        uint32_t step = channel->step_hz / 10u;
        if (index == VFO_INDEX) {
            if (step == 833u) {
                uint32_t rest = shift % 2500u;
                shift = shift - rest + (rest == 2499u ? 2500u : rest / 833u * 833u);
            } else if (step) {
                shift -= shift % step;
            }
        }
        int32_t other = (int32_t)(base / 10u) + (record[0x0c] == 1 ? (int32_t)shift : -(int32_t)shift);
        if (other < 2500000 || other > 58000000)
            return "TX OFFSET INVALID";
        hz = (uint32_t)other * 10u;
    }
    struct voice_tx setting = {.hz = hz, .narrow = channel->narrow, .cw = cw,
                               .timeout_half_seconds = 120u * (general[2] <= 10 ? general[2] : 1)};
    uint8_t power = channel->tx_power;
    /* 0x08006B14：CW 本身保持话筒静音与亚音关闭，跳过语音信令。 */
    if (!cw) {
        setting.tone = channels_tone(record, true, false);
#if K10_FEATURE_APRS
        setting.aprs_ptt = record[8] <= 2 ? record[8] : 0;
        setting.aprs_preset = record[9] <= 8 ? record[9] : 0;
        if ((source == TX_APRS_BOT || source == TX_APRS_EOT) && record[9] > 8)
            return "APRS PRESET INVALID";
        if (tx_packet(source) && setting.aprs_preset) {
            const char *error = packet_preset(setting.aprs_preset, &setting, &power);
            if (error)
                return error;
        } else
#endif
        if (record[record[0x12] == 1 ? 10 : 11] && !setting.tone)
            return "TX TONE INVALID";
        if (!channels_scrambler(record[0x0f], &setting.scrambler))
            return "TX DATA UNAVAILABLE";
        setting.roger = source != TX_CALL_REPLY && general[0x19] <= 2 ? general[0x19] : 0;
        /* 原厂 0x08011CA8 仅在独立 PC13 已去抖、发射已建立时读此开关。 */
        setting.call_tone = source == TX_PTT && general[0x1d] == 1;
        unsigned tail = general[0x1a] <= 10 ? general[0x1a] : 0;
        setting.tail_ms = setting.hz != channel->hz && tail <= 3 ? 100u * tail : 350u;
    }
    setting.ptt_id = source == TX_CALL_REPLY ? 1u : ptt_id;
    uint32_t low, high;
    if (!transmit_allowed(setting.hz, &low, &high))
        return "TX BAND BLOCKED";
    if (!pa_setting(setting.hz, low, high, power, &setting.pa))
        return "PA CAL MISSING";
    unsigned mic = general[7] <= 4 ? general[7] : 2;
    if (!spi_nor_read(0x20158u + mic, &setting.mic_gain, 1))
        return "TX DATA UNAVAILABLE";
    if (setting.mic_gain > 31)
        setting.mic_gain = 15;
    *tx = setting;
    return NULL;
}
