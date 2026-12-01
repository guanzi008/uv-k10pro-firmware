#include "factory_menu.h"
#include "cps_bluetooth.h"
#include "aprs.h"
#include "contact_menu.h"
#include "aprs_page.h"
#include "k10/frontpanel.h"
#include "firmware_version.h"
#include "name_editor.h"
#include "memory_menu.h"
#include "k10/hal.h"
#include "channel_display.h"
#include "cps_settings.h"
#include "receive_board.h"
#include "receiver.h"
#include "settings.h"
#include "side_keys.h"
#include "k10/nor_settings.h"
#include "k10/spi_nor.h"
#include <stddef.h>
#include <string.h>

enum level { CLOSED, CATEGORIES, ITEMS, EDIT };
enum format { NUMBER, SAVE_RATIO, SWITCH, LAMP, SIDEKEY, RGB, ZONE, LANGUAGE, WATCH, SECONDS,
              MINUTES, MILLISECONDS, HERTZ, FM_BAND, FM_PRIORITY, STEP, POWER, DIRECTION, OFFSET,
              BANDWIDTH, MODULATION, SIGNAL, BOOT_SCREEN, TONE, NAME, DURATION_MS,
              INTERVAL_SECONDS, PTT_ID, ALARM_MODE, DECODE_RESPONSE, POSITION_SOURCE, POSITION_FORMAT,
              SCAN_RESUME, SCAN_LIMIT, LIST_SELECT, LIST_MEMBER, LIST_PRIORITY, VERSION, MEMORY, CHANNEL_VIEW,
              GPS_INFO, BT_VERSION, BT_POSITION, APRS_HISTORY, APRS_FILTER, SIGNAL_CODE, SIGNAL_CHAR, FIVE_STANDARD, FIVE_FREQUENCY,
              APRS_COMPOSE, CONTACT, FIXED_POSITION, CLEAR_HISTORY, PRESET_SMS, CALL_CHANNEL, RTC_TIME, RESET };
struct item {
    uint16_t group : 4, row : 5, format : 7;
    uint8_t offset, range;
};
_Static_assert(sizeof(struct item) == 4, "menu record layout");
struct limits {
    uint8_t minimum, maximum, initial, scale;
};
/* 范围超过一个字节的项目按十或一百为单位存表，编辑和写回仍用原始单位。 */
#define SCALE(maximum) ((maximum) <= UINT8_MAX ? 1u : (maximum) <= 2550u ? 10u : 100u)
#define MENU(title, group, row, offset, format, low, high, initial) \
    _Static_assert((low) % SCALE(high) == 0 && (high) % SCALE(high) == 0 && \
                   (initial) % SCALE(high) == 0 && (high) / SCALE(high) <= UINT8_MAX && \
                   (initial) <= (high) && (low) <= (high) && (group) < 16 && (row) < 32 && (format) < 128, title);
#include "factory_items.def"
#undef MENU

#include "factory_menu.inc"

static unsigned stored_minimum(const struct item *item)
{
    return ranges[item->range].minimum * ranges[item->range].scale;
}

static unsigned stored_maximum(const struct item *item)
{
    return ranges[item->range].maximum * ranges[item->range].scale;
}

#define ITEM_COUNT (sizeof items / sizeof items[0])
static const uint8_t groups[] = {0, 1, 2, 3, 4, 5, 6,
#if K10_FEATURE_WX
    7,
#endif
#if K10_FEATURE_APRS
    8,
#endif
    9, 10};
static const char *const group_names[] = {"General", "Channel", "Work", "VFO scan", "Channel scan", "DTMF", "5TONE",
#if K10_FEATURE_WX
    "Weather",
#endif
#if K10_FEATURE_APRS
    "APRS",
#endif
    "Accessories", "Host info"};
static enum level level;
static uint8_t group, index, digits;
static bool english, failed;
static uint8_t tone_type, edit_side;
static uint8_t list_number, member_slot, edit_bands;
static uint32_t value, channel_address, scan_low, scan_high;
/* 名称编辑和历史浏览是互斥的面板状态。后台解调器使用独立的收件缓冲。 */
static union {
    struct name_editor name;
    struct contact_editor contact;
    struct { uint32_t date, time; bool editing_time; } clock;
#if K10_FEATURE_APRS
    struct aprs_packet packet;
    struct {
        uint32_t numbers[3]; /* 原厂 NOR 顺序：海拔米、纬度、经度。 */
        char hemisphere[2];
    } position;
#endif
} editor;
#if K10_FEATURE_APRS
static uint8_t aprs_cursor; /* 历史记录的新旧顺序，或过滤页当前选中的类别。 */

static bool load_preset(unsigned slot)
{
    uint8_t bytes[48];
    if (!spi_nor_read(K10_SETTINGS_MESSAGES + 256u*slot + 24u,bytes,sizeof bytes))
        return false;
    /* 官方 PC 以 48 字节存放正文，已占满时可没有末尾零。 */
    name_editor_open(&editor.name,bytes,sizeof bytes,sizeof bytes);
    if (memcmp(editor.name.text,bytes,editor.name.length)) {
        editor.name.length = 0; /* 未识别的编码不能替换字符后当作原文发出。 */
        editor.name.text[0] = 0;
    }
    editor.name.key_at = hal_millis();
    value = slot;
    return true;
}

static const char *hemispheres(void)
{
    return aprs_cursor == 3 ? "NS" : "EW";
}

static void load_position_field(void)
{
    digits = 0;
    if (aprs_cursor < 3)
        value = editor.position.numbers[aprs_cursor];
    else
        value = editor.position.hemisphere[aprs_cursor-3] == hemispheres()[1];
}
#endif

static unsigned field_size(const struct item *item)
{
    if (item->format == OFFSET || item->format == SCAN_LIMIT)
        return 4u;
    return item->format == ZONE || item->format == HERTZ || item->format == DURATION_MS ||
           item->format == INTERVAL_SECONDS || item->format == CALL_CHANNEL ? 2u : 1u;
}

static void load_language(void)
{
    uint8_t code;
    english = spi_nor_read(K10_SETTINGS_GENERAL + 35u, &code, 1u) && code == 1u;
}

void factory_menu_set_channel(unsigned side, uint16_t channel, uint32_t nominal_hz, uint8_t bands)
{
    edit_side = side;
    edit_bands = bands;
    channel_address = UINT32_MAX;
    if (channel < CHANNEL_COUNT)
        channel_address = 64u * channel;
    else if (channel == VFO_INDEX && side < 2u) {
        unsigned band = bk4829_stock_band(nominal_hz);
        if (band < BK4829_STOCK_BANDS)
            channel_address = K10_SETTINGS_VFO + (2u * band + side) * 64u;
    }
}

void factory_menu_open(unsigned side, uint16_t channel, uint32_t nominal_hz, uint8_t bands)
{
    factory_menu_set_channel(side, channel, nominal_hz, bands);
    list_number = 1;
    load_language();
    group = index = 0;
    failed = false;
    level = CATEGORIES;
}

bool factory_menu_active(void) { return level != CLOSED; }
unsigned factory_menu_side(void) { return edit_side; }
void factory_menu_close(void) { level = CLOSED; }

static uint8_t next_index(uint8_t i, bool forward)
{
    do {
        i = forward ? (i + 1u) % ITEM_COUNT : (i + ITEM_COUNT - 1u) % ITEM_COUNT;
    } while (items[i].group != groups[group] ||
             (items[i].group == 1 && (items[i].row == 15 || items[i].format == NAME) &&
              channel_address >= K10_SETTINGS_VFO));
    return i;
}

static uint8_t next_group(bool forward)
{
    unsigned g = group;
    do {
        g = (g + (forward ? 1u : sizeof groups - 1u)) % sizeof groups;
    } while (groups[g] == 1 && channel_address == UINT32_MAX);
    return g;
}

static unsigned maximum(const struct item *item)
{
    if (item->format == CALL_CHANNEL) return CHANNEL_COUNT;
    if (item->format == FIVE_FREQUENCY && member_slot)
        return 3500;
    if (item->format == LIST_MEMBER && member_slot)
        return CHANNEL_COUNT;
    if (item->format == SCAN_LIMIT)
        return scan_high;
    if (item->format == OFFSET)
        return 99999999u;
    if (item->format == TONE && tone_type) {
        static const uint32_t limits[] = {0,2600,0777,0777,0x7fffff,0xffffff};
        return limits[tone_type];
    }
    return item->format == POWER ? channels_tx_power_max() : stored_maximum(item);
}

static unsigned minimum(const struct item *item)
{
    if (item->format == CALL_CHANNEL) return 1;
    if (item->format == FIVE_FREQUENCY && member_slot)
        return 350;
    if (item->format == LIST_MEMBER && member_slot)
        return 0;
    if (item->format == SCAN_LIMIT)
        return scan_low;
    return item->format == TONE && tone_type == BK_TONE_CTCSS ? 600u : stored_minimum(item);
}

static uint32_t field_base(const struct item *item)
{
    if (item->format == SCAN_LIMIT)
        return K10_SETTINGS_VFO + 128u * ((item->row - 1u) / 2u) + 64u * edit_side;
    if (item->group == 1)
        return channel_address;
    if (item->group == 4)
        return K10_SETTINGS_SCAN + 128u * (list_number - 1u);
    if (item->group == 10)
        return K10_SETTINGS_GENERAL + (item->row ? 248u + 16u * (item->row - 1u) : 280u);
    return item->group == 8 ? K10_SETTINGS_APRS : K10_SETTINGS_GENERAL;
}

static bool read_list_channel(const struct item *item)
{
    uint16_t raw;
    unsigned offset = item->offset + (member_slot ? 2u * (member_slot - 1u) : 0u);
    if (!spi_nor_read(field_base(item) + offset, &raw, sizeof raw))
        return false;
    value = raw < CHANNEL_COUNT ? raw + 1u :
            item->format == LIST_PRIORITY && raw == 0x5a5a ? 1000u : 0u;
    return true;
}

static const char *signal_symbols(const struct item *item)
{
    return item->group == 6 ? "ABCDE" : item->row == 4 ? "-ABCD*#" : "ABCD*#";
}

static const char *signal_alphabet(const struct item *item)
{
    return !item->row ? "0123456789" : item->group == 6 ? "0123456789ABCDE" : "0123456789ABCD*#";
}

static bool read_field(const struct item *item)
{
    tone_type = member_slot = digits = 0;
    if (item->format == RESET) { value=0; return true; }
    if (item->format == CONTACT) {
        contact_open(&editor.contact,item->group == 6,(enum contact_action)(item->row - 10u));
        return true;
    }
#if K10_FEATURE_APRS
    aprs_cursor = 0;
    if (item->format == PRESET_SMS) {
        /* 原厂启动 0x080070D8 在首个未发布的页序号处停止。菜单按 PC 物理槽顺序浏览。 */
        for (; aprs_cursor < 64; ++aprs_cursor) {
            uint32_t sequence;
            if (!spi_nor_read(K10_SETTINGS_MESSAGES+256u*aprs_cursor,&sequence,sizeof sequence))
                return false;
            if (sequence > INT32_MAX) break;
        }
        return !aprs_cursor || load_preset(0);
    }
    if (item->format == CLEAR_HISTORY) return true;
    if (item->format == FIXED_POSITION) {
        if (!spi_nor_read(K10_SETTINGS_APRS + item->offset,&editor.position,14))
            return false;
        load_position_field();
        return true;
    }
    if (item->format == APRS_HISTORY) {
        value = aprs_history_read(item->offset, 0, &editor.packet);
        return true;
    }
#endif
    if (item->format == RTC_TIME) {
        editor.clock.editing_time = false;
        return side_keys_datetime(&editor.clock.date,&editor.clock.time);
    }
    if (item->format == VERSION || item->format == GPS_INFO ||
        item->format == BT_VERSION || item->format == BT_POSITION) {
        value = 0;
        return true;
    }
    if (item->format == LIST_SELECT || item->format == LIST_MEMBER || item->format == FIVE_FREQUENCY) {
        value = item->format == LIST_SELECT ? list_number : 1u;
        return true;
    }
    if (item->format == LIST_PRIORITY)
        return read_list_channel(item);
    uint32_t initial = ranges[item->range].initial * ranges[item->range].scale;
    if (item->format == SCAN_LIMIT) {
        /* 原厂每段有独立的 A、B 扫描范围，以 10 Hz 为单位，允许起点高于终点。 */
        struct vfo_window band;
        if (edit_side > 1 || !channels_vfo_band((item->row - 1u) / 2u, &band))
            return false;
        scan_low = band.band_low;
        scan_high = band.band_high;
        initial = item->offset == 48u ? scan_low : scan_high;
    }
    uint32_t base = field_base(item);
    uint32_t original = 0;
    if (item->format == SIGNAL_CODE) {
        /* 原厂 0x08006E24 检查三位数字或最长十四字符的码串。界面保留前导零。 */
        uint8_t raw[15] = {0};
        if (!spi_nor_read(base + item->offset,raw,stored_maximum(item)))
            return false;
        unsigned n = strspn((const char *)raw,signal_alphabet(item));
        raw[n] = 0;
        const char *source = n >= stored_minimum(item) ? (const char *)raw :
                             !item->row ? "123" : item->row == 1 ? "123456" : "654321";
        strcpy((char *)editor.name.text,source);
        value = strlen(source);
        return true;
    }
    if (item->format == NAME) {
        uint8_t raw[NAME_EDITOR_BYTES];
        unsigned bytes = item->group == 8 ? stored_maximum(item) : CHANNEL_NAME_BYTES;
        if (!spi_nor_read(base + item->offset,raw,bytes))
            return false;
        if (item->group == 8 && item->row == 14 && raw[0] == 0xff)
            memcpy(raw,"APQSK8",6);  /* 原厂载入全擦除 TOCALL 时使用的默认目的地址。 */
        name_editor_open(&editor.name,raw,bytes,item->group == 10 && item->row ? 15u : bytes);
        editor.name.key_at = hal_millis();
        value = 0;
        return true;
    }
    if (!spi_nor_read(base + item->offset, &original, field_size(item)))
        return false;
    if (item->format == SIGNAL_CHAR) {
        const char *symbols = signal_symbols(item);
        const char *p = original ? strchr(symbols,(char)original) : NULL;
        value = p && *p != '-' ? (unsigned)(p - symbols) : !original && *symbols == '-' ? 0u : initial;
    } else if (item->group == 0 && item->row == 7) {
        value = settings_screen_seconds(original);
    } else if (item->format == CALL_CHANNEL) {
        value = original < CHANNEL_COUNT ? original + 1u : 1u;
    } else
        value = original < minimum(item) || original > maximum(item) ? initial : original;
    return true;
}

static bool read_tone_value(const struct item *item)
{
    uint8_t type;
    uint32_t raw;
    uint32_t base = field_base(item);
    unsigned pos = item->group == 8 ? 16u : item->offset == 10 ? 40u : 44u;
    if (!spi_nor_read(base + item->offset, &type, 1u) ||
        !spi_nor_read(base + pos, &raw, sizeof raw))
        return false;
    tone_type = value;
    value = type == tone_type && channels_tone_word(type, raw) ? raw :
            tone_type == BK_TONE_CTCSS ? 1000u : 023u;
    digits = 0;
    return true;
}

static void set_tone(uint8_t data[64], unsigned direction)
{
    data[10u + direction] = tone_type;
    if (tone_type)
        memcpy(data + 40u + 4u * direction, &value, sizeof value);
}

static bool save_field(const struct item *item)
{
    if (item->group == 10 && item->format == NAME) {
        uint8_t text[CHANNEL_NAME_BYTES] = {0};
        memcpy(text,editor.name.text,editor.name.length);
        return !editor.name.changed || settings_import_public(field_base(item),text,sizeof text);
    }
    if (item->format == LIST_SELECT) {
        list_number = value;
        return true;
    }
    uint32_t address = field_base(item);
    if (item->group == 1 || item->group == 4 || item->format == SCAN_LIMIT) {
        /* 一个 VFO 公开块包含 A/B 两个 64 B 槽，一个记忆信道单独提交并核对属性。 */
        uint8_t data[128];
        bool memory = address < K10_SETTINGS_VFO;
        uint32_t base = memory ? address : address & ~127u;
        unsigned size = memory ? 64u : 128u;
        if (!settings_recover_committed() || !spi_nor_read(base, data, size))
            return false;
        uint8_t *record = data + (address - base);
        if (item->format == NAME) {
            if (!editor.name.changed)
                return true;
            memset(record + item->offset,0,CHANNEL_NAME_BYTES);
            memcpy(record + item->offset,editor.name.text,editor.name.length);
        } else if (item->format == LIST_MEMBER || item->format == LIST_PRIORITY) {
            /* 屏上 1–999 对应 NOR 0–998，0 清除，优先项的 1000 表示扫描启动台。 */
            uint16_t raw = value == 1000u ? 0x5a5a : value ? value - 1u : UINT16_MAX;
            if (raw < CHANNEL_COUNT) {
                if (!channels_valid(raw, edit_bands))
                    return false;
                if (item->format == LIST_PRIORITY) {
                    unsigned i = 24;
                    while (i < 120 && (record[i] | record[i+1] << 8) != raw)
                        i += 2u;
                    if (i == 120)
                        return false;
                }
            }
            unsigned offset = item->offset + (member_slot ? 2u * (member_slot - 1u) : 0u);
            memcpy(record + offset,&raw,sizeof raw);
        } else if (item->format == TONE) {
            if (item->row != 5)
                set_tone(record, 0);
            if (item->row != 4)
                set_tone(record, 1);
        } else {
            memcpy(record + item->offset, &value, field_size(item));
        }
        return memory ? settings_edit_memory_record(address / 64u, data) :
                        settings_import_public(base, data, size);
    }
    if (item->group == 2 && item->offset == 34)
        return settings_watch_hold((uint8_t)value);
    /* 完整重读已提交设置，只改目标字节。时区、CW 频偏为小端半字。 */
    uint8_t block[128];
    unsigned offset = item->offset % sizeof block;
    uint32_t base = address + item->offset - offset;
    if (!settings_recover_committed() || !settings_read_public(base, block, sizeof block))
        return false;
#if K10_FEATURE_APRS
    if (item->format == FIXED_POSITION)
        memcpy(block + offset,&editor.position,14);
    else if (item->format == NAME) {
        if (!editor.name.changed)
            return true;
        const char *text = (const char *)editor.name.text;
        if (stored_maximum(item) == 6 && editor.name.length && !aprs_valid_call(text,editor.name.length))
            return false;
        if (item->row == 16 && !aprs_valid_path(text))
            return false;
        /* 呼号取 6 B，路径及自动回复取 48 B，保留各字段以外的字节。 */
        memset(block + offset,0,stored_maximum(item));
        memcpy(block + offset,editor.name.text,editor.name.length);
    } else
#endif
    {
        if (item->format == CALL_CHANNEL) {
            uint16_t slot = (uint16_t)(value - 1u);
            memcpy(block + offset,&slot,sizeof slot);
        } else if (item->format == FIVE_FREQUENCY) {
            memcpy(block + offset + 2u * (member_slot - 1u),&value,2);
        } else if (item->format == TONE) {
            block[offset] = tone_type;
            if (tone_type)
                memcpy(block + 16,&value,4);
        } else if (item->format == SIGNAL_CODE) {
            if (!digits) return true;
            memset(block + offset,0,stored_maximum(item));
            memcpy(block + offset,editor.name.text,value);
        } else if (item->format == SIGNAL_CHAR) {
            char c = signal_symbols(item)[value];
            block[offset] = c == '-' ? 0 : c;
        } else
            memcpy(block + offset, &value, field_size(item));
    }
    return settings_import_public(base, block, sizeof block);
}

enum factory_menu_action factory_menu_key(uint8_t key, const char **draft)
{
    if (level == CLOSED)
        return false;
    if (level == EDIT && items[index].format == CONTACT) {
        enum contact_result result = contact_key(&editor.contact,key,hal_millis());
        if (result == CONTACT_PREPARED) {
            /* 原厂 0x08010E62 仅让本侧信道使用相符的 DTMF 或五音联系人。 */
            uint8_t mode;
            if (channel_address == UINT32_MAX || !spi_nor_read(channel_address+60u,&mode,1) ||
                (mode == 1) != editor.contact.five)
                editor.contact.failed = true;
            else {
                *draft = editor.contact.number;
                factory_menu_close();
                return FACTORY_CALL;
            }
        } else if (result == CONTACT_BACK) level = ITEMS;
        /* 来显在下次匹配时直接读取联系人槽，编辑和删除均无需重调射频。 */
        return FACTORY_HANDLED;
    }
    if (key == 18u) {
        if (level == EDIT && member_slot) {
            value = member_slot;
            member_slot = digits = 0;
        } else if (level == EDIT && tone_type) {
            value = tone_type;
            tone_type = digits = 0;
        } else {
            --level;
        }
        failed = false;
        return false;
    }
    if (level == CATEGORIES) {
        if (key == 12 || key == 13)
            group = next_group(key == 13);
        else if (key == 17) {
            index = next_index(ITEM_COUNT - 1u, true);
            level = ITEMS;
        }
    } else if (level == ITEMS) {
        failed = false;
        if (key == 12 || key == 13)
            index = next_index(index, key == 13);
        else if (key == 17) {
#if K10_FEATURE_APRS
            if (items[index].format == APRS_COMPOSE) {
                factory_menu_close();
                return FACTORY_WRITE_SMS;
            }
#endif
            if (items[index].format == MEMORY)
                memory_menu_open(items[index].row == 20 ? MEMORY_SAVE : MEMORY_DELETE);
            else if (read_field(&items[index]))
                level = EDIT;
            else
                failed = true;
        }
    } else {
        const struct item *item = &items[index];
        failed = false;
        if (item->format == RESET) {
            if (key == 12 || key == 13) value ^= 1u;
            else if (key <= 1) value = key;
            if (key==17) {
                if (!digits) digits=1;
                else if (settings_factory_reset(value)) {
                    factory_menu_close();
                    return FACTORY_REBOOT;
                } else failed=true;
            }
            return FACTORY_HANDLED;
        }
        if (item->format == RTC_TIME) {
            bool hms = editor.clock.editing_time;
            unsigned width = hms ? 6u : 8u;
            uint32_t *number = hms ? &editor.clock.time : &editor.clock.date;
            if (key <= 9) {
                if (!digits || digits == width) { *number = 0; digits = 0; }
                *number = *number*10u + key;
                ++digits;
            } else if (key == 17) {
                if (digits && digits != width) failed = true;
                else if (!hms && side_keys_valid_date(*number)) {
                    editor.clock.editing_time = true;
                    digits = 0;
                } else if (hms && side_keys_set_datetime(editor.clock.date,*number))
                    level = ITEMS;
                else failed = true;
            }
            return FACTORY_HANDLED;
        }
#if K10_FEATURE_APRS
        if (item->format == PRESET_SMS) {
            if (!aprs_cursor) {
                if (key == 17) level = ITEMS;
            } else if (key == 12 || key == 13) {
                unsigned next = (value + (key == 13 ? 1u : aprs_cursor-1u)) % aprs_cursor;
                failed = !load_preset(next);
            } else if (key == 17) {
                if (!editor.name.length) failed = true;
                else {
                    *draft = (const char *)editor.name.text;
                    factory_menu_close();
                    return FACTORY_WRITE_SMS;
                }
            }
            return FACTORY_HANDLED;
        }
        if (item->format == CLEAR_HISTORY) {
            if (key == 17) {
                failed = !settings_clear_aprs_ring(item->offset);
                if (!failed) level = ITEMS;
            }
            return FACTORY_HANDLED;
        }
        if (item->format == FIXED_POSITION) {
            /* 五个值在同一次公开设置事务中提交。任何一步 EXIT 都丢弃整个草稿。 */
            if (key == 17) {
                if (aprs_cursor < 3) {
                    if (aprs_cursor == 0 ? value > 300000u :
                        !aprs_valid_coordinate(value,aprs_cursor == 1 ? 90u : 180u)) {
                        failed = true;
                        return FACTORY_HANDLED;
                    }
                    editor.position.numbers[aprs_cursor] = value;
                } else
                    editor.position.hemisphere[aprs_cursor-3] = hemispheres()[value];
                if (aprs_cursor == 4) {
                    uint32_t before = settings_write_generation();
                    if (!save_field(item))
                        failed = true;
                    else {
                        level = ITEMS;
                        if (before != settings_write_generation()) return FACTORY_SAVED;
                    }
                } else {
                    ++aprs_cursor;
                    load_position_field();
                }
            } else if (aprs_cursor >= 3) {
                if (key == 12 || key == 13) value ^= 1;
                else if (key <= 1) value = key;
            } else if (key == 16) {
                value /= 10u;
                digits = 1;
            } else if (key <= 9) {
                if (!digits) value = 0;
                if (value > 99999999u) failed = true;
                else value = value*10u + key;
                digits = 1;
            }
            return FACTORY_HANDLED;
        }
        if (item->format == APRS_HISTORY) {
            if (key == 17 || key == 14)
                level = ITEMS;
            else if (key == 12 || key == 13) {
                if (value)
                    aprs_history_move(item->offset, &aprs_cursor, key == 13, &editor.packet);
                else
                    value = aprs_history_read(item->offset, 0, &editor.packet);
            }
            return false;
        }
        if (item->format == APRS_FILTER && key != 17) {
            if (key == 12 || key == 13)
                aprs_cursor = (aprs_cursor + (key == 13 ? 1u : 7u)) % 8u;
            else if (key == 0)
                value ^= 1u << aprs_cursor;
            return false;
        }
#endif
        if (item->format == VERSION || item->format == GPS_INFO ||
            item->format == BT_VERSION || item->format == BT_POSITION) {
            if (item->format == BT_POSITION && (key == 12 || key == 13))
                value ^= 1u;
            if (key == 17)
                level = ITEMS;
            return false;
        } else if (item->format == SIGNAL_CODE && key != 17) {
            const char *alphabet = signal_alphabet(item);
            if (key == 16 && value) {
                --value;
                digits = 1;
            } else if (key < strlen(alphabet)) {
                if (!digits) value = 0;  /* 首次输入替换，退格时保留前缀，可逐字改正。 */
                if (value < stored_maximum(item))
                    editor.name.text[value++] = alphabet[key];
                digits = 1;
            }
            editor.name.text[value] = 0;
        } else if (item->format == NAME && key != 17) {
            failed = !name_editor_key(&editor.name,key,hal_millis(),item->group == 8 && stored_maximum(item) == 6);
        } else if (key <= 9) {
            bool octal = item->format == TONE && (tone_type == BK_TONE_DCS || tone_type == BK_TONE_DCS_INVERTED);
            if (octal && key > 7)
                return false;
            uint32_t entered = digits ? (octal ? 8u : 10u) * value + key : key;
            if (entered <= maximum(item)) {
                value = entered;
                digits = 1;
            }
        } else if (key == 12 || key == 13) {
            if (key == 12)
                value = value < minimum(item) || value >= maximum(item) ? minimum(item) : value + 1u;
            else
                value = value <= minimum(item) || value > maximum(item) ? maximum(item) : value - 1u;
            digits = 0;
        } else if (key == 17) {
            if ((item->format == LIST_MEMBER || item->format == FIVE_FREQUENCY) && !member_slot) {
                if (value < minimum(item)) {
                    failed = true;
                    return false;
                }
                member_slot = value;
                digits = 0;
                bool ok;
                if (item->format == FIVE_FREQUENCY) {
                    uint16_t hz;
                    ok = spi_nor_read(field_base(item)+item->offset+2u*(member_slot-1u),&hz,sizeof hz);
                    if (ok) value = hz;
                } else {
                    ok = read_list_channel(item);
                }
                if (!ok) {
                    member_slot = 0;
                    failed = true;
                }
                return false;
            }
            if (item->format == TONE && !tone_type && value) {
                failed = !read_tone_value(item);
                return false;
            }
            uint32_t before = settings_write_generation();
            if ((item->format == NAME && editor.name.code_digits) || value < minimum(item) ||
                value > maximum(item) || !save_field(item)) {
                failed = true;
            } else {
                level = ITEMS;
                tone_type = member_slot = 0;
                if (item->format == LANGUAGE)
                    load_language();
                return before != settings_write_generation() ? FACTORY_SAVED : FACTORY_HANDLED;
            }
        }
    }
    return false;
}

static void label(uint8_t *fb, unsigned page, unsigned row, unsigned title)
{
    /* 0x0800F474 与 0x0801014C 每项只取固定 20 B 槽的前 16 B。 */
    uint8_t slot[16], text[17];
    if (spi_nor_read(0x9c000u + 20u * row, slot, sizeof slot) && slot[0] && slot[0] != 0xffu) {
        channels_decode_name(text, slot, sizeof slot);
        display_channel_name(fb, page, text, 0);
    } else if (title >= ITEM_COUNT) {
        display_channel_name(fb, page, (const uint8_t *)group_names[title-ITEM_COUNT], 0);
    } else {
        const uint8_t *code = title_codes;
        uint8_t pending[MENU_TITLE_PENDING];
        unsigned depth = 0;
        uint8_t buffer[MENU_TITLE_BYTES], *out = buffer;
        for (;;) {
            unsigned value = depth ? pending[--depth] : *code++;
            while (value >= 128u) {
                const uint8_t *pair = title_pairs + 2u * (value - 128u);
                pending[depth++] = pair[1];
                value = pair[0];
            }
            if (!title) {
                *out++ = value;
                if (!value)
                    break;
            } else if (!value)
                --title;
        }
        display_channel_name(fb, page, buffer, 0);
    }
}

/* 编译期拼出一张连续字串表。每组只需四个字节的索引，可独立随功能裁减。 */
#define B(en, zh) en "\0" zh "\0"
struct choice_strings {
#define CHOICES(fmt, count, text) char fmt[sizeof(text)];
#include "factory_choices.def"
#undef CHOICES
};
static const struct choice_strings choices = {
#define CHOICES(fmt, count, text) .fmt = text,
#include "factory_choices.def"
#undef CHOICES
};
static const struct { uint8_t format; int8_t count; uint16_t offset; } choice_index[] = {
#define CHOICES(fmt, count, text) {fmt, count, offsetof(struct choice_strings,fmt)},
#include "factory_choices.def"
#undef CHOICES
};
#undef B

static const char *choice_text(unsigned format, unsigned n)
{
    for (unsigned i = 0; i < sizeof choice_index / sizeof *choice_index; ++i) {
        if (choice_index[i].format != format) continue;
        int count = choice_index[i].count;
        bool bilingual = count > 0;
        if (n >= (unsigned)(bilingual ? count : -count)) return "?";
        const char *text = (const char *)&choices + choice_index[i].offset;
        unsigned skip = bilingual ? 2u*n : n;
        while (skip--) text += strlen(text)+1u;
        /* 英中都空的表项共用关闭标签，中文空而英文非空时照常显示英文。 */
        if (!*text) return english ? "Off" : "关闭";
        if (bilingual && !english) {
            const char *translation = text + strlen(text)+1u;
            if (*translation) return translation;
        }
        return text;
    }
    return NULL;
}

static const char *value_text(char buffer[24], const struct item *item)
{
    const char *option = choice_text(item->format,value);
    if (option) return option;
    unsigned n = value;
    if (item->format == SIGNAL_CODE)
        return (const char *)editor.name.text;
    if (item->format == SIGNAL_CHAR) {
        char c = signal_symbols(item)[n];
        if (c == '-') return english ? "Off" : "关闭";
        buffer[0] = c;
        buffer[1] = 0;
        return buffer;
    }
    if (item->format == FIVE_FREQUENCY) {
        static const char alphabet[] = "0123456789ABCDE";
        strcpy(buffer,english ? "Tone " : "音符 ");
        char *p = buffer + strlen(buffer);
        *p++ = alphabet[(member_slot ? member_slot : n) - 1u];
        *p = 0;
        if (member_slot) {
            *p++ = ' ';
            if (n >= 350 && n <= 3500) strcpy(format_decimal(p,n)," Hz");
            else strcpy(p,"--- Hz");
        }
        return buffer;
    }
#if K10_FEATURE_APRS
    if (item->format == CLEAR_HISTORY)
        return english ? "Clear all records?" : "清空全部记录？";
    if (item->format == FIXED_POSITION) {
        static const char *const zh[] = {"海拔 ","纬度 ","经度 ","南北 ","东西 "};
        static const char *const en[] = {"Alt ","Lat ","Lon ","N/S ","E/W "};
        strcpy(buffer,english ? en[aprs_cursor] : zh[aprs_cursor]);
        char *p = buffer + strlen(buffer);
        if (!aprs_cursor)
            strcpy(format_decimal(p,n)," m");
        else if (aprs_cursor >= 3) {
            *p++ = hemispheres()[n];
            *p = 0;
        } else if (n <= 999999999u) {
            /* 显示 NMEA 度分并补足四位小数；纬/经的整数部分分别至少四/五位。 */
            unsigned width = aprs_cursor == 1 && n < 100000000u ? 8u : 9u;
            p = format_number(p, n / 10000u, width - 4u);
            *p++ = '.';
            format_number(p, n % 10000u, 4);
        } else strcpy(p,"----.----");
        return buffer;
    }
    if (item->format == APRS_FILTER) {
        static const char *const en[] = {"Position","Mic-E","Message","Object","Item","Weather","NMEA","Status"};
        static const char *const zh[] = {"位置","Mic-E","短信","对象","项目","天气","NMEA","状态"};
        strcpy(buffer,english ? en[aprs_cursor] : zh[aprs_cursor]);
        bool enabled = n & (1u << aprs_cursor);
        strcat(buffer,english ? (enabled ? " ON" : " OFF") : (enabled ? " 开" : " 关"));
        return buffer;
    }
#endif
    if (item->format == RTC_TIME) {
        bool hms = editor.clock.editing_time;
        unsigned width = hms ? 6u : 8u, entered = digits ? digits : width;
        unsigned number = hms ? editor.clock.time : editor.clock.date;
        memset(buffer,'_',width);
        buffer[width] = 0;
        while (entered) {
            buffer[--entered] = (char)('0' + number % 10u);
            number /= 10u;
        }
        return buffer;
    }
    if (item->format == BT_VERSION)
        return cps_bt_version();
    if (item->format == BT_POSITION) {
        struct aprs_position fix;
        if (!aprs_get_companion_position(&fix))
            return english ? "NULL" : "无定位信息";
        uint32_t x = value ? fix.longitude : fix.latitude;
        buffer[0] = value ? fix.ew : fix.ns;
        char *p = format_decimal(buffer+1,x/1000000u);
        *p++ = 127;  /* 原厂 0x08007044 用内置字符 127 表示度符。 */
        unsigned minutes = x / 10000u % 100u, seconds = x % 10000u * 60u / 10000u;
        *p++ = '0'+minutes/10u;
        *p++ = '0'+minutes%10u;
        *p++ = 39;
        *p++ = '0'+seconds/10u;
        *p++ = '0'+seconds%10u;
        *p++ = '"';
        *p = 0;
        return buffer;
    }
    if (item->format == VERSION)
        return K10_VERSION;
    if (item->format == LIST_MEMBER && !member_slot) {
        strcpy(buffer,english ? "Slot " : "位置 ");
        format_decimal(buffer + strlen(buffer), n);
        return buffer;
    }
    if (item->format == LIST_PRIORITY || item->format == LIST_MEMBER) {
        if (!n) return english ? "Empty" : "空";
        if (n == 1000u) return english ? "Home" : "启动台";
        strcpy(buffer,"CH ");
        format_decimal(buffer + 3, n);
        return buffer;
    }
    if (item->format == TONE) {
        static const char *const types[] = {"OFF", "CTCSS", "DCS N", "DCS I", "RAW 23 bit", "RAW 24 bit"};
        if (!tone_type)
            return types[n];
        if (tone_type == BK_TONE_CTCSS) {
            char *end = format_decimal(buffer, n / 10u);
            *end++ = '.';
            *end++ = (char)('0' + n % 10u);
            strcpy(end, " Hz");
        } else if (tone_type == BK_TONE_DCS || tone_type == BK_TONE_DCS_INVERTED) {
            memcpy(buffer, "D000N", 6);
            for (unsigned k = 3; k >= 1; --k, n >>= 3)
                buffer[k] = (char)('0' + (n & 7u));
            buffer[4] = tone_type == BK_TONE_DCS ? 'N' : 'I';
        } else {
            strcpy(format_decimal(buffer,n), " dec");
        }
        return buffer;
    }
    static const char *const step_khz[] = {"1","1.5","2","2.5","5","6.25","8.33","9","10","12.5","15","20","25"};
    if (item->format == STEP) {
        strcpy(buffer, step_khz[n]);
        strcat(buffer, " kHz");
        return buffer;
    }
    if (item->format == OFFSET || item->format == SCAN_LIMIT) {
        char *end = format_frequency(buffer, n * 10u);
        strcpy(end, " MHz");
        return buffer;
    }
    if ((item->format == MINUTES && !n) || (item->format == LAMP && (!n || n == 11))) {
        if (item->format == LAMP && n)
            return english ? "Always on" : "常亮";
        return english ? "Off" : "关闭";
    }
    if (item->format == ZONE) {
        int half_hours = (int)n - 23;
        memcpy(buffer, "UTC+", 4);
        if (half_hours < 0) {
            half_hours = -half_hours;
            buffer[3] = '-';
        }
        char *end = format_decimal(buffer + 4, (unsigned)half_hours / 2u);
        strcpy(end, half_hours & 1 ? ":30" : ":00");
        return buffer;
    }
    if (item->format == SAVE_RATIO) {
        if (!n) return english ? "Off" : "关闭";
        strcpy(buffer, "1:0");
        buffer[2] += n;
        return buffer;
    }
    if (item->format == LAMP && n > 5)
        n = 5u * (n - 4u);
    if (item->format == MILLISECONDS)
        n *= 100u;
    char *unit = format_decimal(buffer, n);
    if (item->format == RGB) strcpy(unit, "%");
    if (item->format == LAMP || item->format == SECONDS || item->format == INTERVAL_SECONDS) strcpy(unit, " s");
    if (item->format == MINUTES) strcpy(unit, " min");
    if (item->format == MILLISECONDS || item->format == DURATION_MS) strcpy(unit, " ms");
    if (item->format == HERTZ) strcpy(unit, " Hz");
    return buffer;
}

static void line(uint8_t *fb, unsigned page, const char *text)
{
    display_channel_name(fb, page, (const uint8_t *)text, 0);
}

void factory_menu_draw(uint8_t *fb, uint32_t now)
{
    (void)now;
    const struct item *item = &items[index];
    if (level == CATEGORIES) {
        unsigned next = next_group(true);
        line(fb, 0, english ? "Settings" : "设置");
        label(fb, 2, groups[group] + (english ? 0u : 15u), ITEM_COUNT + group);
        for (unsigned i = 2u * 128u; i < 4u * 128u; ++i)
            fb[i] = (uint8_t)~fb[i];
        label(fb, 4, groups[next] + (english ? 0u : 15u), ITEM_COUNT + next);
    } else {
        unsigned row = 64u + 60u * groups[group] + (english ? 0u : 30u);
#if K10_FEATURE_APRS
        if (level == EDIT && item->format == APRS_HISTORY) {
            label(fb, 0, row + item->row, index);
            if (value)
                aprs_draw_packet(fb, 2, &editor.packet);
            else
                line(fb, 2, english ? "No saved packet" : "暂无记录");
            frontpanel_draw_text(fb, 7, "UP/DOWN  MENU BACK", false);
            return;
        }
#endif
#if K10_HAS_GNSS
        if (level == EDIT && item->format == GPS_INFO) {
            label(fb, 0, row + item->row, index);
            enum position_status status = receiver_draw_position(fb, now);
            if (status != POSITION_FIX) {
                const char *state = status == POSITION_OFF ? (english ? "GPS off" : "定位已关闭") :
                                                             (english ? "Wait for fix" : "等待定位");
                line(fb, 2, state);
            }
            return;
        }
#endif
        label(fb, 0, groups[group] + (english ? 0u : 15u), ITEM_COUNT + group);
        label(fb, 2, row + item->row, index);
        if (memory_menu_active()) {
            memory_menu_draw_action(fb, english);
            return;
        }
        if (level == EDIT) {
            char text[24];
#if K10_FEATURE_APRS
            if (item->format == PRESET_SMS && !failed) {
                if (aprs_cursor) {
                    display_channel_name(fb,4,editor.name.text,now-editor.name.key_at);
                    strcpy(format_decimal(text,value+1u),"/");
                    strcpy(format_decimal(text+strlen(text),aprs_cursor),"  MENU");
                    line(fb,6,text);
                } else line(fb,4,english ? "No presets" : "无预制短信");
                return;
            }
#endif
            if (item->format == CONTACT) {
                contact_draw(&editor.contact,fb,english);
                return;
            }
            if (item->format == NAME) {
                name_editor_hint(&editor.name,text);
                uint32_t elapsed = 0;
                if (editor.name.limit > CHANNEL_NAME_BYTES)
                    elapsed = editor.name.changed ? DISPLAY_NAME_END : now - editor.name.key_at;
                display_channel_name(fb,4,editor.name.text,elapsed);
                if (!failed) {
                    strcat(text,english ? "  A/B mode" : "  A/B字类");
                    line(fb,6,text);
                    return;
                }
            } else {
                line(fb, 4, value_text(text, item));
            }
        } else {
            for (unsigned i = 2u * 128u; i < 4u * 128u; ++i)
                fb[i] = (uint8_t)~fb[i];
            unsigned next = next_index(index, true);
            label(fb, 4, row + items[next].row, next);
        }
    }
    if (failed)
        line(fb, 6, english ? "Check value / NOR" : "请检查数值或存储");
    else if (level == EDIT && item->format == RESET && digits)
        line(fb,6,english ? "Confirm? MENU / EXIT" : "确认复位? MENU / EXIT");
    else if (level == EDIT && item->format == RTC_TIME)
        line(fb,6,editor.clock.editing_time ? "HHMMSS   MENU" : "YYYYMMDD   MENU");
    else if (level == EDIT && (item->format == VERSION || item->format == BT_VERSION))
        line(fb, 6, english ? "EXIT back" : "EXIT返回");
#if K10_FEATURE_APRS
    else if (level == EDIT && item->format == CLEAR_HISTORY)
        line(fb, 6, english ? "MENU yes  EXIT back" : "MENU确认 EXIT返回");
    else if (level == EDIT && item->format == FIXED_POSITION && aprs_cursor < 4)
        line(fb, 6, aprs_cursor == 3 ? "0 N  1 S   MENU" : english ? "0-9  MENU next" : "0-9  MENU下一项");
    else if (level == EDIT && item->format == APRS_FILTER)
        line(fb, 6, english ? "0 toggle  MENU save" : "0切换 MENU保存");
#endif
    else if (level == EDIT && (item->format == SCAN_LIMIT || item->format == OFFSET))
        line(fb, 6, english ? "Input in 10 Hz" : "输入单位 10 Hz");
    else if (level == EDIT && item->format == LIST_PRIORITY)
        line(fb, 6, english ? "0 empty 1000 home" : "0空 1000启动台");
    else if (level == EDIT)
        line(fb, 6, english ? "MENU save  EXIT back" : "MENU保存 EXIT返回");
    else
        line(fb, 6, english ? "MENU open  EXIT back" : "MENU进入 EXIT返回");
}
