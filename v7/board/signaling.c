#include "signaling.h"
#include "channels.h"
#include "receive_board.h"
#include "k10/spi_nor.h"

#include <string.h>

static enum signaling_mode mode;
static bool have_policy, forced, have_five, have_call_config, matched, was_qualified, new_digit;
static uint8_t five[15], repeat, last_raw, length, hold_s[2], wild[2], own[2][3], delimiter;
static char digits[17], caller[17];
static uint32_t digit_phase, call_phase;
static uint8_t response, ring_ticks;
static bool reply_pending, reply_ready, hold_call;

void signaling_hold_call(bool keep) { hold_call = keep; }

/* 原厂 0x0801EEFC 的五套五音频率，每项对应 REG0B 报告的一个字符。 */
static const uint16_t presets[][15] = {
    {600,741,882,1023,1164,1305,1446,1587,1728,1869,2151,2433,2010,2292,459},
    {1981,1124,1197,1275,1358,1446,1540,1640,1747,1860,1055,930,2247,991,2110},
    {1981,1124,1197,1275,1358,1446,1540,1640,1747,1860,2400,930,2247,991,2110},
    {2400,1060,1160,1270,1400,1530,1670,1830,2000,2200,2800,810,970,885,2600},
    {2400,1060,1160,1270,1400,1530,1670,1830,2000,2200,885,810,740,680,970}
};

/* 对原厂 0x080189FC 输入 350–3500 Hz 的每个整数，得到有符号系数 124 至 -110。
 * 每跨过一个表中的整数赫兹，输出恰好减一。二分查找直接得到 BK 的原始八位值。 */
/* 每 256 Hz 为一组。组内有相同的高 8 位，记录转折频率的低 8 位即可。
 * 起始索引保留原厂 234 个切换点的顺序，仍然在对应组内做二分。 */
static const uint8_t five_tone_group[] = {0, 0, 5, 16, 31, 49, 70, 93, 117, 142, 165, 187, 207, 224, 234};
static const uint8_t five_tone_edges[] = {
    103, 141, 176, 208, 238, 11, 38, 64, 89, 113, 136, 158, 180, 201, 222, 242,
    5, 25, 43, 62, 80, 98, 115, 132, 149, 166, 182, 198, 214, 230, 245, 4,
    20, 35, 49, 64, 79, 93, 107, 121, 135, 149, 163, 176, 190, 203, 216, 230,
    243, 0, 12, 25, 38, 51, 63, 76, 88, 101, 113, 125, 137, 149, 161, 173,
    185, 197, 209, 221, 232, 244, 0, 11, 23, 34, 46, 57, 68, 80, 91, 102,
    113, 124, 136, 147, 158, 169, 180, 191, 202, 213, 224, 235, 245, 0, 11, 22,
    33, 43, 54, 65, 76, 86, 97, 108, 118, 129, 140, 150, 161, 171, 182, 193,
    203, 214, 224, 235, 245, 0, 10, 21, 32, 42, 53, 63, 74, 84, 95, 105,
    116, 126, 137, 147, 158, 168, 179, 190, 200, 211, 221, 232, 243, 253, 8, 18,
    29, 40, 50, 61, 72, 83, 93, 104, 115, 126, 136, 147, 158, 169, 180, 191,
    202, 213, 224, 235, 246, 1, 12, 23, 35, 46, 57, 69, 80, 91, 103, 114,
    126, 137, 149, 160, 172, 184, 196, 208, 220, 231, 244, 0, 12, 24, 36, 49,
    61, 74, 86, 99, 111, 124, 137, 150, 163, 176, 190, 203, 217, 230, 244, 2,
    16, 30, 44, 58, 73, 87, 102, 117, 132, 148, 163, 179, 195, 211, 227, 244,
    5, 22, 39, 57, 75, 93, 112, 131, 151, 171,
};

static uint8_t five_tone_coefficient(uint16_t hz)
{
    unsigned group = hz / 256u;
    if (group >= sizeof five_tone_group - 1u)
        return (uint8_t)(124u - sizeof five_tone_edges);
    unsigned lo = five_tone_group[group], hi = five_tone_group[group + 1u];
    while (lo < hi) {
        unsigned mid = lo + (hi - lo) / 2u;
        if ((uint8_t)hz >= five_tone_edges[mid])
            lo = mid + 1u;
        else
            hi = mid;
    }
    return (uint8_t)(124u - lo);
}

static bool special(uint8_t c, bool is_five)
{
    return (c >= 'A' && c <= (is_five ? 'E' : 'D')) || (!is_five && (c == '*' || c == '#'));
}

static void read_call_config(void)
{
    uint8_t settings[0x43];
    have_call_config = spi_nor_read(0x13040u, settings, sizeof settings);
    if (!have_call_config)
        return;
    /* 0x0800FA2E 允许 0..3，坏配置只回退本地响铃。 */
    uint8_t raw;
    response = spi_nor_read(0x1302cu, &raw, 1) && raw <= 3u ? raw : 1u;
    uint8_t c = settings[0];
    delimiter = !c || special(c, false) ? c : '*';
    for (unsigned type = 0; type < 2; ++type) {
        c = settings[0x20 + 2 * type];
        wild[type] = special(c, type) ? c : 'A';
        c = settings[0x24 + type];
        hold_s[type] = c <= 60 ? c : 10;
        const uint8_t *id = settings + 0x38 + 8 * type;
        bool valid = true;
        for (unsigned i = 0; i < 3; ++i)
            valid &= id[i] >= '0' && id[i] <= '9';
        memcpy(own[type], valid ? id : (const uint8_t *)"123", 3);
    }
}

static const uint16_t *five_frequencies(uint16_t custom[15], bool *ok)
{
    uint8_t config[3] = {0};
    *ok = spi_nor_read(0x13050u, config, sizeof config);
    repeat = special(config[0], true) ? config[0] : 'E';
    unsigned profile = config[2];
    const uint16_t *freq = presets[profile < 5 ? profile : 0];
    if (profile == 5) {
        *ok = spi_nor_read(0x130d8u, custom, 15u * sizeof *custom);
        bool valid = *ok;
        for (unsigned i = 0; i < 15 && valid; ++i)
            valid = custom[i] >= 350 && custom[i] <= 3500;
        if (valid)
            freq = custom;
    }
    return freq;
}

static uint16_t tone_word(uint16_t hz)
{
    /* 0x08018A50 的 double 常数 10.32444 整数化，在合法 Hz 域内逐点同值。 */
    return (hz * 258111u + 12500u) / 25000u;
}

uint16_t signaling_five_word(unsigned index)
{
    uint16_t custom[15];
    bool ok;
    const uint16_t *freq = five_frequencies(custom, &ok);
    return ok && index < 15u ? tone_word(freq[index]) : 0;
}

const uint8_t *signaling_five_coefficients(void)
{
    if (have_five)
        return five;
    uint16_t custom[15];
    const uint16_t *freq = five_frequencies(custom, &have_five);
    for (unsigned i = 0; i < 15; ++i)
        five[i] = five_tone_coefficient(freq[i]);
    return five;
}

static void clear_digits(void)
{
    length = last_raw = 0;
    digits[0] = '\0';
    new_digit = false;
}

void signaling_reload(void)
{
    /* 机身与 CPS 确认写入后，下次调谐按新号码、重复码及频率表重新配置解码器。 */
    have_call_config = have_five = false;
}

bool signaling_contact_code(bool five, const char *number, uint8_t code[14])
{
    if (!have_call_config) read_call_config();
    if (!have_call_config) return false;
    /* 0x08011BC6：三位以内的被叫号码、可选的 DTMF 分隔码、本机三位号码。 */
    unsigned length = strlen(number);
    if (!length || length > 3u) return false;
    memcpy(code,number,length);
    if (!five && delimiter) code[length++] = delimiter;
    memcpy(code+length,own[five],3);
    code[length+3u] = 0;
    return true;
}

void signaling_stop(void)
{
    mode = SIGNAL_OFF;
    reply_pending = reply_ready = false;
    if (!hold_call) {
        matched = was_qualified = false;
        ring_ticks = 0;
        caller[0] = '\0';
    }
    clear_digits();
}

enum signaling_mode signaling_start(uint8_t flags)
{
    signaling_stop();
    if (!have_policy) {
        uint8_t setting;
        have_policy = spi_nor_read(0x19002u, &setting, 1);
        forced = have_policy && setting == 1;
    }
    if ((flags & BK_SIGNAL_CHANNEL) || forced) {
        mode = flags & BK_SIGNAL_FIVE ? SIGNAL_FIVE : SIGNAL_DTMF;
        if (!have_call_config)
            read_call_config();
    }
    return mode;
}

void signaling_symbol(unsigned code, uint32_t now)
{
    static const char alphabet[] = "0123456789ABCD*#";
    if (mode == SIGNAL_OFF || code >= (mode == SIGNAL_FIVE ? 15u : 16u))
        return;
    char c = mode == SIGNAL_FIVE && code == 14 ? 'E' : alphabet[code];
    if (mode == SIGNAL_FIVE) {
        if ((uint8_t)c == last_raw)
            return;
        uint8_t previous = last_raw;
        last_raw = (uint8_t)c;
        if (c == repeat && previous)
            c = (char)previous;
    }
    if (length == sizeof digits - 1u) {
        memmove(digits, digits + 1, --length);
    }
    digits[length++] = c;
    digits[length] = '\0';
    new_digit = true;
    digit_phase = now - now % 500u;
}

static void show_caller(unsigned type, const char *number)
{
    memcpy(caller, "CALL ", 5);
    for (unsigned i = 0; i < 16; ++i) {
        uint8_t record[24];
        if (!spi_nor_read(0x1a000u + 0x800u * type + sizeof record * i, record, sizeof record))
            break;
        if (!memcmp(record + 16, number, 3) && record[0] && record[0] != 0xff) {
            channels_decode_name((uint8_t *)caller + 5, record, 8);
            return;
        }
    }
    memcpy(caller + 5, number, 3);
    caller[8] = '\0';
}

static void identify_call(void)
{
    unsigned type = mode == SIGNAL_FIVE;
    bool separator = !type && delimiter;
    unsigned needed = separator ? 7u : 6u;
    if (length < needed || !have_call_config || forced)
        return;
    /* 0x080125A6 先分发固定的两字符确认帧，不能把确认结尾当作普通来电。 */
    if (digits[length - 2] == 'A' && digits[length - 1] == 'B')
        return;
    const char *p = digits + length - needed;
    for (unsigned i = 0; i < 3; ++i)
        if (p[i] != own[type][i] && p[i] != wild[type])
            return;
    if (separator && p[3] != delimiter)
        return;
    matched = true;
    if (response & 1u) ring_ticks = 20;
    /* 原厂 0x08012714 在任一目的码用到组呼字符时撤销自动回复。 */
    reply_pending = (response & 2u) && !memcmp(p, own[type], 3);
    show_caller(type, p + needed - 3);
}

void signaling_service(uint32_t now, bool qualified, bool scanning)
{
    if (mode == SIGNAL_OFF)
        return;
    if (length && now - digit_phase >= 2500u)
        clear_digits();
    if (new_digit && qualified) {
        new_digit = false;
        if (!matched && !scanning)
            identify_call();
    }
    if (matched && !qualified) {
        unsigned hold = hold_s[mode == SIGNAL_FIVE];
        if (was_qualified)
            call_phase = now - now % 500u;
        if (!hold || now - call_phase >= (2u * hold + 1u) * 500u) {
            matched = false;
            ring_ticks = 0;
            caller[0] = '\0';
        }
    }
    was_qualified = qualified;
}

void signaling_ring_half_second(uint32_t now)
{
    if (matched && ring_ticks && --ring_ticks % 3u == 0u)
        bk4829_beep(BK_BEEP_RING, now);
}

bool signaling_dismiss_ring(void)
{
    bool active = ring_ticks || bk4829_ringing();
    ring_ticks = 0;
    if (active) bk4829_key_beep_stop();
    return active;
}

void signaling_carrier_closed(void)
{
    /* 只认可 BK 实际的静噪关闭边沿。SPI 故障或亚音保持超时同样会关门。 */
    reply_ready = reply_pending;
}

bool signaling_take_reply(void)
{
    bool pending = reply_ready;
    reply_pending = reply_ready = false;
    return pending;
}

void signaling_reply_code(uint8_t text[14])
{
    unsigned type = mode == SIGNAL_FIVE;
    memcpy(text, own[type], 3);
    unsigned pos = 3;
    if (!type && delimiter) text[pos++] = delimiter;
    memcpy(text + pos, "AAAAA", 6);
}

bool signaling_allows_audio(void)
{
    return mode == SIGNAL_OFF || matched;
}

const char *bk4829_received_digits(void)
{
    return caller[0] ? caller : digits;
}
