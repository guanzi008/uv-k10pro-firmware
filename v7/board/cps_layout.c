#include "cps_settings.h"
#include "channels.h"
#include "radio_memory.h"
#include "receive_board.h"
#include "k10/nor_settings.h"
#include <string.h>

/* 正常 PC 帧固定 128 字节对齐。地址与表的长度用页号保存，末页保留官方精确长度。 */
enum cps_group cps_config_group(uint32_t address, unsigned count)
{
    static const struct { uint16_t first; uint8_t pages, last, group; } tables[] = {
        {0x10000u / 128,   7, 128, CPS_VFO},       {0x12000u / 128, 23,  16, CPS_RADIO},
        {0x13000u / 128,   3,  40, CPS_GENERAL},   {0x15000u / 128,  1,  16, CPS_BOOKMARKS},
        {0x16000u / 128,  32, 128, CPS_SCAN},      {0x1a000u / 128,  3, 128, CPS_CONTACTS},
        {0x1a800u / 128,   3, 128, CPS_CONTACTS},  {0x1e000u / 128,  2, 128, CPS_APRS},
        {0x2e000u / 128, 128, 128, CPS_MESSAGES}
    };
    if (address % 128u)
        return CPS_NO_GROUP;
    unsigned page = address / 128u;
    for (unsigned i = 0; i < sizeof tables / sizeof *tables; ++i) {
        unsigned index = page - tables[i].first;
        if (index < tables[i].pages) {
            unsigned expected = index + 1u == tables[i].pages ? tables[i].last : 128u;
            return count == expected ? tables[i].group : CPS_NO_GROUP;
        }
    }
    return CPS_NO_GROUP;
}

static uint32_t config_word(const uint8_t *data)
{
    uint32_t word;
    memcpy(&word, data, sizeof word);
    return word;
}

/* 原厂一般设置的可写字段按偏移分组。每字节对应连续八个偏移，最低位为组内首字节。 */
static const uint8_t phone_single[] = { 0xff, 0x3b, 0xff, 0x3f, 0xfb, 0xff };
static const uint8_t general_fields[] = {
    0xff, 0xfb, 0xff, 0x7f, 0xfb, 0xfb, 0x0d, 0x00,  /* 0–63 */
    0x0f, 0x00, 0x07, 0x00, 0x3f, 0xff, 0xff, 0xff,  /* 64–127 */
    0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff,  /* 128–191 */
    0xff, 0x00, 0x00, 0xff, 0xff, 0xff, 0x3f,  /* 192–247 */
};

static bool field_bit(const uint8_t *bits, unsigned offset)
{
    return (bits[offset / 8u] >> (offset % 8u)) & 1u;
}

struct phone_field { uint8_t offset, count; };

static bool listed_phone_field(const struct phone_field *fields, unsigned length,
                               unsigned offset, unsigned count)
{
    for (unsigned i = 0; i < length; ++i)
        if (fields[i].offset == offset && fields[i].count == count)
            return true;
    return false;
}

/* Android 1.1.0-68 assets/K8.json sends public settings as individual fields. */
static bool phone_general_field(unsigned offset, unsigned count)
{
    static const struct phone_field fields[] = {
        {14, 2}, {30, 2}, {50, 2}, {64, 2}, {66, 2}, {80, 2}, {82, 1}, {96, 2},
        {98, 2}, {100, 1}, {101, 1}, {120, 8}, {128, 8}, {136, 16}, {152, 16},
        {168, 16}, {184, 16}, {248, 16}
    };
    if (count == 1 && offset < sizeof phone_single * 8u)
        return field_bit(phone_single, offset);
    if (count == 2 && !(offset & 1u) &&
        ((offset >= 104 && offset <= 118) || (offset >= 216 && offset <= 242)))
        return true;
    if (count == 16 && (offset == 264 || offset == 280))
        return true;
    return listed_phone_field(fields, sizeof fields / sizeof fields[0], offset, count);
}

static bool phone_aprs_field(unsigned offset, unsigned count)
{
    static const struct phone_field fields[] = {
        {3, 2}, {4, 1}, {5, 1}, {6, 1}, {7, 1}, {8, 1}, {9, 1}, {10, 1}, {11, 1},
        {12, 2}, {14, 1}, {15, 1}, {16, 4}, {20, 4}, {24, 4}, {28, 4}, {32, 1},
        {33, 1}, {34, 2}, {36, 1}, {37, 1}, {38, 1}, {40, 8}, {48, 8},
        {56, 56}, {112, 56}, {200, 56}
    };
    if (count == 4 && offset >= 168 && offset < 200 && !(offset % 4u))
        return true;
    return listed_phone_field(fields, sizeof fields / sizeof fields[0], offset, count);
}

/* 手机 K8.json 中整条记录和明确有地址、长度的公开字段。其余地址不接受子块。 */
enum cps_group cps_phone_group(uint32_t address, unsigned count)
{
    if (address >= K10_SETTINGS_VFO && address < K10_SETTINGS_VFO + 14u*64u &&
        count == 64 && !(address % 64u))
        return CPS_VFO;
    if ((address == K10_SETTINGS_BOOKMARKS || address == K10_SETTINGS_BOOKMARKS+2u) && count == 2)
        return CPS_BOOKMARKS;
    if (address >= K10_SETTINGS_CONTACTS && address < K10_SETTINGS_CONTACTS + 0x980u) {
        unsigned pos = (address - K10_SETTINGS_CONTACTS) % 0x800u;
        if (count == 24 && pos < 16u*24u && pos % 24u == 0)
            return CPS_CONTACTS;
    }
    if (address - K10_SETTINGS_GENERAL < 296u &&
        phone_general_field(address - K10_SETTINGS_GENERAL, count))
        return CPS_GENERAL;
    if (address - K10_SETTINGS_APRS < 256u && phone_aprs_field(address - K10_SETTINGS_APRS, count))
        return CPS_APRS;
    if (address >= K10_SETTINGS_RADIO + 256u && address < K10_SETTINGS_RADIO + 2832u) {
        unsigned offset = address-K10_SETTINGS_RADIO-256u;
        unsigned band = offset < 1536u ? offset/512u : 3u;
        unsigned field = band == 3u ? offset-1536u : offset%512u;
        if (count == 1 && field < (band == 0u ? 4u : 8u))
            return CPS_RADIO;
        unsigned size = band == 3u ? 1032u : 264u;
        if (field >= 8u && field-8u < size && !( (field-8u) % 128u) &&
            count == (field-8u + 128u <= size ? 128u : size-(field-8u)))
            return CPS_RADIO;
    }
    return CPS_NO_GROUP;
}

/* 以官方 CPS 的具名字段为依据。未识别的保留位须与原机一致。 */
static bool vfo_valid(unsigned band, const uint8_t *data, const uint8_t *current, unsigned count)
{
    for (unsigned pos = 0; pos < count; pos += 64, data += 64, current += 64) {
        if (data[22] != current[22] || memcmp(data+24, current+24, 16) ||
            memcmp(data+56, current+56, 4) || memcmp(data+62, current+62, 2))
            return false;
        uint32_t units = config_word(data);
        if (units != config_word(current) &&
            (units < 2500000u || units > 58000000u || bk4829_stock_band(units * 10u) != band))
            return false;
    }
    return true;
}

/* FM/LW/MW 各占一个 512 B 间隔，实际结构为 8 + 33*8；最后 SW 为 8 + 129*8。 */
bool radio_reserved(unsigned position)
{
    if (position < 256)
        return position != 0;
    position -= 256;
    unsigned relative = position < 1536 ? position % 512u : position - 1536u;
    return (position < 1536 && relative >= 272) || (relative >= 8 && relative % 8u == 5);
}

bool radio_frequency_valid(unsigned group, uint32_t word)
{
    /* 原厂 0x0801E748–0x0801E76C，以 10 Hz 为单位。 */
    static const uint32_t limits[4][2] = {
        {7600000,10800000}, {15000,51999}, {52000,179990}, {180000,3000000}
    };
    return group < 4 && word >= limits[group][0] && word <= limits[group][1];
}

static bool radio_block_valid(unsigned offset, const uint8_t *data, const uint8_t *old, unsigned count)
{
    for (unsigned i = 0; i < count; ++i) {
        unsigned pos = offset + i;
        if (radio_reserved(pos) && data[i] != old[i])
            return false;
    }
    if (offset == 0 && data[0] != old[0] && data[0] > 3)
        return false;
    if (count == 1) {
        unsigned field = offset >= 1792 ? offset-1792 : (offset-256u) % 512u;
        return field == 0 ? data[0] <= 1 : field != 1 || data[0] < (offset >= 1792 ? 128u : 32u);
    }
    for (unsigned i = 0; i < count && offset + i >= 256; i += 8) {
        unsigned pos = offset + i - 256;
        unsigned band = pos < 1536 ? pos / 512 : 3;
        unsigned field = band < 3 ? pos % 512 : pos - 1536;
        if (!field) {
            if ((data[i] != old[i] && data[i] > 1) ||
                (data[i+1] != old[i+1] && data[i+1] >= (band == 3 ? 128 : 32)))
                return false;
        } else if (band == 3 || field < 272) {
            uint32_t hz10 = config_word(data+i);
            if (hz10 != config_word(old+i) && hz10 && hz10 != UINT32_MAX &&
                !radio_frequency_valid(band, hz10))
                return false;
        }
    }
    return true;
}

static bool general_field(unsigned i)
{
    /* 凭证、受保护的遥控状态及保留区没有写入口。区间端点与 CPS_GEN_INFO 一致。 */
    return i >= sizeof general_fields * 8u || field_bit(general_fields, i);
}

static unsigned index_at(const uint8_t *p) { return p[0] | (unsigned)p[1] << 8; }

static bool bookmarks_valid(unsigned offset, const uint8_t *data, const uint8_t *old, unsigned count)
{
    for (unsigned byte = 0; byte < count; byte += 2u) {
        unsigned i = (offset + byte)/2u;
        unsigned value = index_at(data + byte);
        if (value == index_at(old + byte) || value == UINT16_MAX)
            continue;
        unsigned lower = i >= 6 ? WEATHER_FIRST : i == 2 || i == 3 ? CHANNEL_COUNT : 0;
        unsigned upper = i >= 6 || i < 2 ? WEATHER_FIRST + WEATHER_COUNT :
                         i == 2 || i == 3 ? WEATHER_FIRST : CHANNEL_COUNT;
        if (value < lower || value >= upper)
            return false;
    }
    return true;
}

static bool scan_record_valid(const uint8_t *data, const uint8_t *old)
{
    if (memcmp(data+20,old+20,4) || memcmp(data+120,old+120,8))
        return false;
    for (unsigned i = 16; i < 120; i += 2) {
        unsigned value = index_at(data+i);
        if ((i == 20 || i == 22) || value == index_at(old+i) || value < CHANNEL_COUNT ||
            value == UINT16_MAX || (i < 20 && value == 0x5a5a))
            continue;
        return false;
    }
    return true;
}

static bool same_value(const uint8_t *data, unsigned count, uint8_t value)
{
    for (unsigned i = 0; i < count; ++i)
        if (data[i] != value)
            return false;
    return true;
}

static bool contact_valid(unsigned offset, const uint8_t *data, const uint8_t *old, unsigned count)
{
    for (unsigned i = 0; i < count; ++i) {
        uint8_t c = data[i];
        if (c == old[i] || c == 0 || c == 0xff)
            continue;
        if ((offset+i) % 24u < 16u) {
            if (c < 32 || c == 127)
                return false;
        } else if (!((c >= '0' && c <= '9') || (c >= 'A' && c <= 'F') || c == '*' || c == '#'))
            return false;
    }
    return true;
}

static bool aprs_valid(unsigned offset, const uint8_t *data, const uint8_t *old, unsigned count)
{
    if (!offset)
        return !memcmp(data, old, 3) && data[39] == old[39];
    /* 八个预设频点是普通 RF 配置。0 和全一均用于未选台。 */
    for (unsigned pos = offset < 168u ? 168u : offset;
         pos < 200u && pos + 4u <= offset + count; pos += 4u) {
        uint32_t units = config_word(data + pos - offset);
        if (units != config_word(old + pos - offset) && units && units != UINT32_MAX &&
            (units > 58000000u || bk4829_stock_band(units * 10u) >= BK4829_STOCK_BANDS))
            return false;
    }
    return true;
}

static bool message_padding(unsigned i) { return (i >= 4u && i < 24u) || i >= 72u; }

static bool message_valid(uint32_t address, const uint8_t *data, const uint8_t *old, unsigned count)
{
    bool fresh = same_value(old,count,0xff);
    bool cleared = same_value(data,count,0xff);
    if (address % 256u)
        return !memcmp(data,old,count) || (fresh && same_value(data,count,0)) ||
               (cleared && same_value(old,count,0));
    uint32_t idx = config_word(data);
    if (idx != config_word(old) && idx >= 64 && !cleared)
        return false;
    for (unsigned i = 4; i < count; ++i) {
        if (data[i] == old[i])
            continue;
        if (message_padding(i)) {
            if (!(fresh && data[i] == 0) && !(cleared && old[i] == 0))
                return false;
        } else if (data[i] != 0 && data[i] != 0xff && data[i] < 32)
            return false;
    }
    return true;
}

bool cps_fields_valid(enum cps_group group, uint32_t address, const uint8_t *data,
                      const uint8_t *old, unsigned count)
{
    if (group == CPS_VFO) {
        if (!vfo_valid((address - K10_SETTINGS_VFO) / 128u, data, old, count))
            return false;
    } else if (group == CPS_RADIO) {
        if (!radio_block_valid(address - K10_SETTINGS_RADIO, data, old, count))
            return false;
    } else if (group == CPS_BOOKMARKS) {
        if (!bookmarks_valid(address-K10_SETTINGS_BOOKMARKS,data,old,count))
            return false;
    } else if (group == CPS_SCAN) {
        if (!scan_record_valid(data,old))
            return false;
    } else if (group == CPS_CONTACTS) {
        unsigned table = address < K10_SETTINGS_CONTACTS + 0x800u ? K10_SETTINGS_CONTACTS :
                         K10_SETTINGS_CONTACTS + 0x800u;
        return contact_valid(address-table,data,old,count);
    } else if (group == CPS_APRS) {
        return aprs_valid(address-K10_SETTINGS_APRS,data,old,count);
    } else if (group == CPS_MESSAGES) {
        return message_valid(address,data,old,count);
    } else if (group == CPS_GENERAL) {
        for (unsigned i = 0; i < count; ++i)
            if (data[i] != old[i] && !general_field(address - K10_SETTINGS_GENERAL + i))
                return false;
    }
    return true;
}

bool cps_fields_readable(enum cps_group group, uint32_t address, const uint8_t *data, unsigned count)
{
    if (group == CPS_MESSAGES) {
        unsigned offset = address % 256u;
        for (unsigned i = 0; i < count; ++i)
            if (message_padding(offset+i) && data[i] && data[i] != 0xff)
                return false;
    }
    if (group == CPS_RADIO) {
        for (unsigned i = 0; i < count; ++i) {
            unsigned pos = address - K10_SETTINGS_RADIO + i;
            /* 两个结构之间的空隙只允许已擦除或清零的填充，保护第三方已有内容。 */
            bool gap = (pos > 0 && pos < 256) ||
                       (pos >= 256 && pos < 1792 && (pos-256u) % 512u >= 272u);
            if (gap && data[i] != 0xff && data[i] != 0)
                return false;
        }
    }
    return true;
}
