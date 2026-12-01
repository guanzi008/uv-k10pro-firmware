#include "name_editor.h"
#include "k10/spi_nor.h"
#include <string.h>

enum { UPPER, LOWER, NUMERIC, GB2312 };

void name_editor_open(struct name_editor *e, const uint8_t *raw, unsigned bytes, unsigned limit)
{
    memset(e,0,sizeof *e);
    e->limit = limit < NAME_EDITOR_BYTES ? limit : NAME_EDITOR_BYTES;
    channels_decode_name(e->text, raw, bytes < NAME_EDITOR_BYTES ? bytes : NAME_EDITOR_BYTES);
    e->length = strlen((char *)e->text);
    /* 开机文字最多显示 15 B。如旧字段正好以双字节字符越界，整字剔除。 */
    while (e->length > e->limit)
        e->length -= e->text[e->length - 1u] >= 0xa1u ? 2u : 1u;
    e->text[e->length] = 0;
    e->key = 255;
}

static bool append(struct name_editor *e, const uint8_t *bytes, unsigned count)
{
    if (e->length + count > e->limit)
        return false;
    memcpy(e->text + e->length, bytes, count);
    e->length += count;
    e->text[e->length] = 0;
    e->changed = true;
    return true;
}

static bool append_gb(struct name_editor *e, unsigned digit)
{
    unsigned code = e->code * 10u + digit;
    if (e->code_digits < 3u) {
        e->code = code;
        ++e->code_digits;
        return true;
    }
    e->code_digits = e->code = 0;
    unsigned area = code / 100u, point = code % 100u;
    if (area < 1u || area > 87u || (area > 9u && area < 16u) || point < 1u || point > 94u)
        return false;
    uint8_t glyph[32];
    unsigned slot = (area - 1u) * 94u + point - 1u;
    if (!spi_nor_read(0x56c00u + 32u * slot,glyph,sizeof glyph))
        return false;
    bool ink = false, programmed = false;
    for (unsigned i = 0; i < sizeof glyph; ++i) {
        ink |= glyph[i] != 0;
        programmed |= glyph[i] != 255;
    }
    if ((!ink || !programmed) && code != 101u)
        return false;
    uint8_t gb[2] = {0xa0u + area,0xa0u + point};
    return append(e,gb,sizeof gb);
}

bool name_editor_key(struct name_editor *e, uint8_t key, uint32_t now, bool callsign)
{
    static const char *const keys[] = {" 0", ".,-/_1", "ABC2", "DEF3", "GHI4", "JKL5",
                                       "MNO6", "PQRS7", "TUV8", "WXYZ9"};
    if (key == 10) {
        e->mode = callsign ? (e->mode == UPPER ? NUMERIC : UPPER) : (e->mode + 1u) % 4u;
        e->code = e->code_digits = 0;
    } else if (key == 13 || key == 14) {
        if (e->mode == GB2312 && e->code_digits) {
            e->code /= 10u;
            --e->code_digits;
        } else if (e->length) {
            e->length -= e->text[e->length - 1u] >= 0xa1u ? 2u : 1u;
            e->text[e->length] = 0;
            e->changed = true;
        }
    } else if (key <= 9) {
        if (e->mode == GB2312)
            return append_gb(e,key);
        if (e->mode == NUMERIC) {
            uint8_t digit = (uint8_t)('0' + key);
            return append(e,&digit,1u);
        }
        const char *letters = callsign && key < 2 ? (key ? "1" : "0") : keys[key];
        bool same = e->length && e->key == key && now - e->key_at <= 800u;
        e->taps = same ? (e->taps + 1u) % strlen(letters) : 0u;
        uint8_t c = letters[e->taps];
        if (e->mode == LOWER && c >= 'A' && c <= 'Z')
            c += 'a' - 'A';
        if (same) {
            e->text[e->length - 1u] = c;
            e->changed = true;
        } else if (!append(e,&c,1u)) {
            return false;
        }
        e->key = key;
        e->key_at = now;
        return true;
    }
    e->key = 255;  /* UP 确认当前字母，允许不等待便输入同键下一字。 */
    return true;
}

void name_editor_hint(const struct name_editor *e, char text[17])
{
    static const char *const modes[] = {"ABC", "abc", "123", "GB"};
    strcpy(text,modes[e->mode]);
    if (e->mode == GB2312) {
        memcpy(text+2," ____",6);
        unsigned code = e->code;
        for (unsigned i = e->code_digits; i; --i,code /= 10u)
            text[2u+i] = '0' + code % 10u;
    }
}
