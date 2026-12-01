#include "channels.h"
#include "receive_board.h"
#include "k10/spi_nor.h"

#include <string.h>

#define RECORD_BYTES 64u
#define ATTRIBUTE_BASE 0x11000u
#define VFO_BASE 0x10000u

static uint8_t squelch_level(uint8_t value)
{
    return value <= 9u ? value : 4u;
}

uint8_t channels_tx_power_max(void)
{
    /* 原厂 0x0800F7CA 装载机型功率标志，0x0800F04A 据此钳制储存值。 */
    static uint8_t maximum;
    if (!maximum) {
        uint8_t model;
        if (spi_nor_read(0x1b000u, &model, 1))
            maximum = model == 1 ? 2 : 1;
    }
    return maximum ? maximum : 1;
}

uint16_t channels_cw_offset_hz(void)
{
    /* 原厂 0x0800FA84 从通用设置 +0x32 读取小端 Hz 数，含两个端点。 */
    uint8_t raw[2];
    if (spi_nor_read(0x13032u, raw, sizeof raw)) {
        uint16_t hz = (uint16_t)(raw[0] | ((uint16_t)raw[1] << 8));
        if (hz >= 400 && hz <= 1500)
            return hz;
    }
    return 800;
}

/* 中文 8.01.49 在 0x0801EE20 存放 13 个小端半字，每单位 10 Hz。这里换算为 Hz。 */
static const uint16_t steps_hz[] = {1000, 1500, 2000, 2500, 5000, 6250, 8330,
                                    9000, 10000, 12500, 15000, 20000, 25000};
static uint8_t attributes[32];
static uint32_t band_policy_address;
static uint16_t attribute_block = UINT16_MAX;

void channels_invalidate_attributes(void)
{
    attribute_block = UINT16_MAX;
}

static uint32_t little_endian(const uint8_t *p)
{
    return p[0] | (uint32_t)p[1] << 8 | (uint32_t)p[2] << 16 | (uint32_t)p[3] << 24;
}

/* 原厂 0x08003B18 校验接收和反向接收两套字段。模拟亚音以 0.1 Hz 为单位。 */
uint32_t channels_tone_word(unsigned type, uint32_t value)
{
    switch (type) {
    case BK_TONE_CTCSS:
        if (value < 600 || value > 2600)
            return 0;
        break;
    case BK_TONE_DCS:
    case BK_TONE_DCS_INVERTED:
        if (value > 0x1ffu)
            return 0;
        break;
    case BK_TONE_RAW23:
    case BK_TONE_RAW24:
        if (value > (type == BK_TONE_RAW23 ? 0x7fffffu : 0xffffffu))
            return 0;
        break;
    default:
        return 0;
    }
    return (type << 24) | value;
}

uint32_t channels_tone(const uint8_t record[RECORD_BYTES], bool transmit, bool split)
{
    bool reverse = (record[0x12] == 1) != transmit;
    uint32_t word = channels_tone_word(record[reverse ? 0x0b : 0x0a],
                                       little_endian(record + (reverse ? 0x2c : 0x28)));
    return word && split ? word | BK_TONE_SPLIT : word;
}

static bool read_attribute(uint16_t index, uint8_t *attribute)
{
    /* 连续翻台先查独立的频段属性表，一次读取相邻 32 项。失败时让缓存失效。 */
    uint16_t base = index & ~(sizeof(attributes) - 1u);
    if (base != attribute_block) {
        attribute_block = UINT16_MAX;
        if (!spi_nor_read(ATTRIBUTE_BASE + base, attributes, sizeof attributes))
            return false;
        attribute_block = base;
    }
    *attribute = attributes[index - base];
    return true;
}

bool channels_valid(uint16_t index, uint8_t bands)
{
    uint8_t attribute;
    return index < CHANNEL_COUNT && read_attribute(index, &attribute) && (bands & (1u << (attribute & 15u)));
}

/* 信道与联系人名共用原厂 GB2312 编码。截断的末字占一个问号。 */
void channels_decode_name(uint8_t *out, const uint8_t *data, unsigned bytes)
{
    unsigned i = 0;
    while (i < bytes && data[i] && data[i] != 0xff) {
        uint8_t first = data[i];
        if (first >= 0xa1u && first <= 0xf7u && i + 1u < bytes &&
            data[i + 1u] >= 0xa1u && data[i + 1u] <= 0xfeu) {
            out[i++] = first;
            out[i] = data[i];
        } else {
            out[i] = first >= ' ' && first <= '~' ? first : '?';
        }
        ++i;
    }
    out[i] = 0;
}

bool channels_scrambler(uint8_t raw, uint8_t *level)
{
    *level = 0;
    if (!raw || raw > 10)
        return true;
    uint8_t policy;
    if (!spi_nor_read(0x19003u, &policy, 1))
        return false;
    /* 原厂 0x0800F748–F756：有效 0/1，越界时默认为启用。 */
    *level = policy ? raw : 0;
    return true;
}

static bool read_record(uint32_t address, struct channel *channel)
{
    uint8_t record[RECORD_BYTES];
    if (!spi_nor_read(address, record, sizeof record))
        return false;
    /* 原厂记录的前四字节是小端 10 Hz 频率字，换成 Hz 前检查溢出和芯片范围。 */
    uint32_t units = little_endian(record);
    if (units > UINT32_MAX / 10u || !bk4829_frequency_supported(units * 10u))
        return false;

    unsigned step = record[0x0e];
    uint8_t scrambler;
    if (!channels_scrambler(record[0x0f], &scrambler))
        return false;
    if (step >= sizeof steps_hz / sizeof steps_hz[0])
        step = sizeof steps_hz / sizeof steps_hz[0] - 1u;
    /* 原厂 0x0800F01E 装载带宽字段，仅 1 代表窄带，新建 VFO 和其余值使用宽带。 */
    *channel = (struct channel){.hz = units * 10u, .step_hz = steps_hz[step],
                                .audio = record[0x15] <= CHANNEL_CW ? record[0x15] : CHANNEL_FM,
                                .scan_list = record[0x16] <= 32 ? record[0x16] : UINT8_MAX,
                                .narrow = record[0x0d] == 1u, .squelch = squelch_level(record[0x17]),
                                .scrambler = scrambler};
    uint8_t max_power = channels_tx_power_max();
    channel->tx_power = record[0x10] <= max_power ? record[0x10] : 1u;
    channel->signaling = (record[0x13] == 1 ? BK_SIGNAL_CHANNEL : 0u) |
                         (record[0x3c] == 1 ? BK_SIGNAL_FIVE : 0u) |
                         (K10_FEATURE_APRS && record[0x3d] == 1 ? BK_SIGNAL_APRS : 0u);
    /* 原厂 0x080059EC 从普通频率、偏移方向及数值形成另一侧频率。
     * 反向接收时 +0x58 指向另一侧，语音与亚音必须来自同一组参数。 */
    unsigned band = bk4829_stock_band(channel->hz);
    unsigned direction = record[0x0c];
    if (band != 1 && (direction == 1 || direction == 2)) {
        uint32_t delta = little_endian(record + 4);
        if (delta > 99999999u)
            delta = 1000000u;
        if (address >= VFO_BASE) {
            uint32_t spacing = channel->step_hz / 10u;
            if (spacing == 833u) {
                uint32_t part = delta % 2500u;
                delta = delta - part + (part == 2499u ? 2500u : part / 833u * 833u);
            } else {
                delta -= delta % spacing;
            }
        }
        int32_t other = (int32_t)units + (direction == 1 ? (int32_t)delta : -(int32_t)delta);
        if (other < 2500000)
            other = 2500000;
        if (other > 58000000)
            other = 58000000;
        channel->rx_tone = channels_tone(record, false, (uint32_t)other != units);
        if (record[0x12] == 1) {
            channel->rx_shift_hz = (other - (int32_t)units) * 10;
            channel->hz = 10u * (uint32_t)other;
        }
    } else {
        channel->rx_tone = channels_tone(record, false, false);
    }
    channels_decode_name(channel->name, record + 0x18, CHANNEL_NAME_BYTES);
    return true;
}

bool channels_read(uint16_t index, struct channel *channel)
{
    uint8_t attribute;
    return index < CHANNEL_COUNT && read_attribute(index, &attribute) &&
           (attribute & 15u) < BK4829_STOCK_BANDS && read_record(index * RECORD_BYTES, channel);
}

#if K10_FEATURE_WX
bool channels_weather(uint16_t index, uint8_t squelch, struct channel *channel)
{
    /* 原厂 0x0800EECC 直接查片内 0x0801EE3C 的十项频率表，顺序与面板 WX01–10 一致。 */
    static const uint32_t hz[WEATHER_COUNT] = {
        162550000u, 162400000u, 162475000u, 162425000u, 162450000u,
        162500000u, 162525000u, 161525000u, 161775000u, 163275000u
    };
    if (!channel_is_weather(index))
        return false;
    *channel = (struct channel){.hz = hz[index - WEATHER_FIRST], .step_hz = 25000u,
                                .audio = CHANNEL_FM, .squelch = squelch, .rx_tone = BK_TONE_WEATHER << 24};
    return true;
}
#endif

bool channels_vfo_band(unsigned band, struct vfo_window *window)
{
    uint32_t low_hz, high_hz;
    if (!bk4829_stock_limits(band, &low_hz, &high_hz))
        return false;
    window->grid = window->band_low = low_hz / 10u;
    window->band_high = high_hz / 10u;
    if (band_policy_address) {
        /* 0x0800F6A0 所选组 +16 和 +48 开始的两张表分别为接收下限和上限。 */
        uint32_t low, high, address = band_policy_address + 16u + 4u * band;
        if (!spi_nor_read(address, &low, sizeof low) || !spi_nor_read(address + 32u, &high, sizeof high))
            return false;
        if (low < window->band_low || low > window->band_high)
            low = window->band_low;
        if (high < window->band_low || high > window->band_high)
            high = window->band_high;
        if (low < high) {
            window->band_low = low;
            window->band_high = high;
        }
    }
    return true;
}

/* 0x08003D3C 以片内频段起点为零点；8.33 kHz 的余数 2499 特判到下一个 25 kHz。 */
static uint32_t grid_floor(uint32_t value, uint32_t origin, uint32_t step)
{
    uint32_t delta = value - origin;
    if (step == 833u) {
        uint32_t part = delta % 2500u;
        return origin + delta - part + (part == 2499u ? 2500u : part / 833u * 833u);
    }
    return value - delta % step;
}

static uint32_t grid_at_least(uint32_t value, uint32_t origin, uint32_t step, uint32_t minimum)
{
    uint32_t nearest = grid_floor(value, origin, step);
    if (nearest < minimum)
        nearest = grid_floor(nearest + step, origin, step);
    return nearest;
}

bool channels_vfo_window(unsigned side, const struct channel *channel, struct vfo_window *window)
{
    unsigned band = bk4829_stock_band(channel_base_frequency(channel));
    if (side > 1 || !channels_vfo_band(band, window))
        return false;
    uint32_t limits[2];
    if (!spi_nor_read(VFO_BASE + (2u * band + side) * RECORD_BYTES + 0x30, limits, sizeof limits))
        return false;
    /* 原厂运行表保留下端取整、上端未取整的差别，两端倒置表示跨越频段端点的扫描。 */
    uint32_t low = limits[0], high = limits[1];
    if (low < window->band_low || low > window->band_high)
        low = window->band_low;
    window->low = grid_at_least(low, window->grid, channel->step_hz / 10u, window->band_low);
    window->high = high < window->band_low || high > window->band_high ? window->band_high : high;
    return true;
}

uint32_t channels_vfo_step(const struct vfo_window *window, uint32_t hz, uint32_t step_hz, bool forward)
{
    uint32_t step = step_hz / 10u;
    uint32_t next = forward ? hz / 10u + step : hz / 10u - step;
    uint32_t low = window->low, high = window->high;
    if (low > high) {
        /* 反序窗口保留频段两头。穿过频段端点时回绕，走入中间的缺口时跳至另一侧。 */
        if (next > window->band_high)
            next = grid_at_least(window->band_low, window->grid, step, window->band_low);
        else if (next < window->band_low)
            next = grid_floor(window->band_high, window->grid, step);
        else if (next > high && next < low)
            next = forward ? grid_at_least(low, window->grid, step, low) : grid_floor(high, window->grid, step);
    } else if (next > high) {
        next = grid_at_least(low, window->grid, step, low);
    } else if (next < low) {
        next = grid_floor(high, window->grid, step);
    }
    return next * 10u;
}

uint32_t channels_vfo_arrow(const struct channel *channel, bool forward)
{
    uint32_t base = channel_base_frequency(channel);
    struct vfo_window window;
    if (channels_vfo_band(bk4829_stock_band(base), &window)) {
        window.low = window.band_low;
        window.high = window.band_high;
        base = channels_vfo_step(&window, base, channel->step_hz, forward);
    } else {
        /* v7 独立接收工具还支持 BK 片内扩展频段，此时沿用原生手动步进。 */
        base = forward ? base + channel->step_hz : base - channel->step_hz;
    }
    return base + channel->rx_shift_hz;
}

static bool read_vfo(unsigned side, unsigned band, struct channel *channel)
{
    if (!read_record(VFO_BASE + (2u * band + side) * RECORD_BYTES, channel))
        return false;
    struct vfo_window w;
    if (!channels_vfo_band(band, &w))
        return false;
    /* 非整步进手写 / 旧 CPS 记录开机时按原厂网格对齐，再恢复反向接收偏移。 */
    static const uint32_t preset[] = {55025000, 118025000, 145025000, 245025000, 360025000, 435025000, 490025000};
    uint32_t base = channel_base_frequency(channel) / 10u;
    base = base < w.band_low || base > w.band_high ? preset[band] / 10u :
           grid_at_least(base, w.grid, channel->step_hz / 10u, w.band_low);
    channel->hz = base * 10u + channel->rx_shift_hz;
    return true;
}

static bool fallback_vfo(unsigned side, uint8_t bands, struct channel *channel)
{
    if (side >= 2)
        return false;
    /* 每个频段各有 A、B 两条 64 字节记录。按面板默认选择 A 侧 VHF、B 侧 UHF。 */
    unsigned preferred = side ? 5 : 2;
    for (unsigned offset = 0; offset < BK4829_STOCK_BANDS; ++offset) {
        unsigned band = (preferred + offset) % BK4829_STOCK_BANDS;
        if ((bands & (1u << band)) && read_vfo(side, band, channel))
            return true;
    }
    return false;
}

bool channels_vfo(unsigned side, struct channel *channel)
{
    return fallback_vfo(side, 0x7f, channel);
}

static bool find_memory(unsigned next, bool forward, uint8_t bands, uint16_t *index, struct channel *channel)
{
    for (unsigned i = 0; i < CHANNEL_COUNT; ++i) {
        uint8_t attribute;
        if (!read_attribute((uint16_t)next, &attribute))
            return false;
        if ((bands & (1u << (attribute & 15u))) && read_record(next * RECORD_BYTES, channel)) {
            *index = (uint16_t)next;
            return true;
        }
        next = (next + (forward ? 1u : CHANNEL_COUNT - 1u)) % CHANNEL_COUNT;
    }
    return false;
}

bool channels_next(uint16_t current, bool forward, uint8_t bands, uint16_t *index, struct channel *channel)
{
    unsigned first = forward ? 0 : CHANNEL_COUNT - 1;
    if (current < CHANNEL_COUNT)
        first = (current + (forward ? 1u : CHANNEL_COUNT - 1u)) % CHANNEL_COUNT;
    return find_memory(first, forward, bands, index, channel);
}

bool channels_restore_memory(uint8_t bands, uint16_t *index, struct channel *channel)
{
    return *index < CHANNEL_COUNT && find_memory(*index, true, bands, index, channel);
}

/* 原厂按连续的组头计算有效组数。组号从 1 开始，0 或缺失组使用内联频段表。 */
bool channels_band_table(uint8_t group, uint32_t *table)
{
    uint32_t address = 0x19010u;
    if (group >= 1 && group <= 8) {
        for (unsigned n = 0; n < group; ++n) {
            uint32_t base = 0x1c000u + 272u * n;
            uint8_t header[4];
            if (!spi_nor_read(base, header, sizeof header))
                return false;
            if (little_endian(header) != 0x5a5a9876u)
                break;
            if (n + 1 == group)
                address = base + 16;
        }
    }
    *table = address;
    return true;
}

static bool startup_bands(uint8_t group, uint8_t *bands)
{
    uint32_t address;
    if (!channels_band_table(group, &address))
        return false;
    band_policy_address = address;
    uint8_t flags[BK4829_STOCK_BANDS], mask = 0;
    if (!spi_nor_read(address, flags, sizeof flags))
        return false;
    for (unsigned band = 0; band < BK4829_STOCK_BANDS; ++band)
        if (flags[band] != 0)
            mask |= 1u << band;
    *bands = mask ? mask : (1u << 5); /* 原厂 0x08003AFC 为全关配置保留频段 5。 */
    return true;
}

void channels_startup(struct channel_startup *startup)
{
    band_policy_address = 0;
    *startup = (struct channel_startup){
        .current = {VFO_INDEX, VFO_INDEX}, .vfo = {VFO_INDEX, VFO_INDEX}, .bands = 0x7f,
#if K10_FEATURE_WX
        .weather = {WEATHER_FIRST, WEATHER_FIRST}, .weather_squelch = 4
#endif
    };
    uint8_t general[0x23], policy[3], saved[12 + 4 * K10_FEATURE_WX];
    if (!spi_nor_read(0x13000u, general, sizeof general))
        return;
    /* 主信道字节仅在双守候值为 0 时决定开机侧。值 1、2 各固定 A、B，越界回 A。 */
    startup->scan_resume = general[0x15] <= 2 ? general[0x15] : 1;
    /* 中文 8.01.49 的 0x0800F872 从通用设置 +9 载入四档显示，越界回到频率。 */
    startup->display_mode = general[9] <= SHOW_FREQUENCY_NAME ? general[9] : SHOW_FREQUENCY;
    startup->active_side = general[12] == 0 ? general[0] == 1 : general[12] == 2;
    /* 全擦除的设置仍使用基础 VFO。只要有设置数据，就按原厂规则校正越界值。 */
    bool have_settings = false;
    for (unsigned i = 0; i < sizeof general; ++i)
        have_settings |= general[i] != 0xffu;
    if (have_settings && general[12]) {
        uint8_t hold = general[0x22];
        startup->watch_hold_s = hold >= 1 && hold <= 10 ? hold : 5;
    }
#if K10_FEATURE_WX
    startup->weather_squelch = squelch_level(general[1]);
    startup->weather_scan = have_settings && general[3] != 0;
#endif
    if (!spi_nor_read(0x19008u, policy, sizeof policy) ||
        !spi_nor_read(0x15000u, saved, sizeof saved))
        return;
    if (policy[0] == 1 && !startup_bands(policy[1], &startup->bands))
        return;
    /* 0x0800FE1C：VFO 模式关闭或开机强制信道时，采用 +8 的信道索引对。 */
    bool memory_only = general[8] == 0 || policy[2] == 1;
    for (unsigned side = 0; side < 2; ++side) {
        const uint8_t *p = &saved[2u * side];
        unsigned offset = memory_only ? 8 : 0;
        uint16_t current = p[offset] | (uint16_t)p[offset + 1] << 8;
        startup->current[side] = memory_only && current >= CHANNEL_COUNT ? 0 : current;
        startup->vfo[side] = p[4] | (uint16_t)p[5] << 8;
#if K10_FEATURE_WX
        uint16_t memory = p[8] | (uint16_t)p[9] << 8;
        startup->memory[side] = memory < CHANNEL_COUNT ? memory : 0;
        uint16_t weather = p[12] | (uint16_t)p[13] << 8;
        if (channel_is_weather(weather))
            startup->weather[side] = weather;
#endif
    }
}

uint16_t channels_restore_side(const struct channel_startup *startup, unsigned side,
                               struct channel *vfo, struct channel *active)
{
    uint16_t current = startup->current[side];
    uint16_t preferred = current >= CHANNEL_COUNT && current < CHANNEL_COUNT + BK4829_STOCK_BANDS
                             ? current : startup->vfo[side];
    unsigned band = (unsigned)preferred - CHANNEL_COUNT;
    uint8_t attribute;
    bool have_vfo = band < BK4829_STOCK_BANDS && (startup->bands & (1u << band)) &&
                    read_attribute(preferred, &attribute) && attribute != 0xff && read_vfo(side, band, vfo);
    if (!have_vfo && !fallback_vfo(side, startup->bands, vfo))
        *vfo = (struct channel){.hz = side ? 435000000u : 145500000u, .step_hz = 25000u, .squelch = 4};

#if K10_FEATURE_WX
    if (channels_weather(current, startup->weather_squelch, active))
        return current;
#endif
    if (channels_restore_memory(startup->bands, &current, active))
        return current;
    *active = *vfo;
    return VFO_INDEX;
}

uint32_t channels_satellite_profile(char lines[2][70])
{
    /* v6 的 KDP1 数据包含 10 Hz 下行频率和两行 TLE，各占 70 字节。 */
    uint8_t profile[148];
    if (!spi_nor_read(0x0bff00u, profile, sizeof profile) || memcmp(profile, "KDP1", 4))
        return 0;
    uint32_t units = little_endian(profile + 4);
    if (units > UINT32_MAX / 10u || !bk4829_frequency_supported(units * 10u))
        return 0;
    memcpy(lines, profile + 8, 140);
    lines[0][69] = lines[1][69] = '\0';
    return units * 10u;
}
