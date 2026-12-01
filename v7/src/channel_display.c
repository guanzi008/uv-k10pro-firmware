#include "channel_display.h"
#include "k10/frontpanel.h"
#include "k10/spi_nor.h"
#include <string.h>

#define LCD_WIDTH 128u
#define SMALL_ASCII_BASE 0x56300u
#define GB2312_BASE 0x56c00u

static unsigned glyph_bytes(uint8_t c)
{
    return c >= 0xa1u ? 2u : 1u;
}

struct font_layout { uint8_t first_column, columns, shift; };

static struct font_layout identify_font(void)
{
    static const uint8_t v6[] = {0x80,0xf0,0x98,0xf0,0x80,0x80,0xd0,0xb0};
    static const uint8_t factory[] = {0xc0,0x7c,0x54,0xd6,0x54,0x7c,0xc0,0x48};
    uint8_t anchor[sizeof v6];
    /* F7FE 是 v6 资源清单的识别字。原厂有效像素占 x2–14、y1–14；
     * 整体未知的第三方字库使用完整 16 列，避免切掉边缘笔画。 */
    if (spi_nor_read(0x96a22u, anchor, sizeof anchor)) {
        if (!memcmp(anchor, v6, sizeof anchor))
            return (struct font_layout){2, 12, 1};
        if (!memcmp(anchor, factory, sizeof anchor))
            return (struct font_layout){2, 13, 0};
    }
    return (struct font_layout){0, 16, 0};
}

static unsigned glyph_width(uint8_t c, struct font_layout layout)
{
    return c >= 0xa1u ? layout.columns + 1u : 6u;
}

static const uint8_t *visible_start(const uint8_t *name, uint32_t elapsed, struct font_layout layout)
{
    /* 先数出需要移走几个完整字形才能看见末尾。每 450 ms 移动一次，在两端停留。 */
    unsigned width = 0, hidden = 0;
    for (const uint8_t *p = name; *p; p += glyph_bytes(*p))
        width += glyph_width(*p, layout);
    const uint8_t *tail = name;
    while (width > LCD_WIDTH) {
        width -= glyph_width(*tail, layout);
        tail += glyph_bytes(*tail);
        ++hidden;
    }
    if (elapsed == DISPLAY_NAME_END)
        return tail;
    if (!hidden)
        return name;
    unsigned cycle = (elapsed / 450u) % (2u * (hidden + 2u));
    unsigned step = cycle < hidden + 2u ? cycle : 2u * (hidden + 2u) - 1u - cycle;
    while (step > 1u) {
        name += glyph_bytes(*name);
        --step;
    }
    return name;
}

static bool glyph_read(uint32_t address, uint8_t *glyph, unsigned count)
{
    if (!spi_nor_read(address, glyph, count))
        return false;
    for (unsigned i = 0; i < count; ++i)
        if (glyph[i] != 0xff)
            return true;
    return false;
}

void display_small_ascii(uint8_t *fb, unsigned page, unsigned x, const char *text, bool inverted)
{
    /* 与原厂 0x08014738 相同，每个可见 ASCII 从外置 NOR 读取 6 个列字节。 */
    for (; page < 8u && x <= LCD_WIDTH - 6u && *text; ++text, x += 6u) {
        unsigned char c = *text;
        uint8_t *dest = fb + page * LCD_WIDTH + x;
        if (c < '!' || c > '~' || !glyph_read(SMALL_ASCII_BASE + 6u * (c - '!'),dest,6u)) {
            char fallback[2] = {(char)c,0};
            frontpanel_draw_text_at(fb,page,x,fallback,false);
        }
        if (inverted)
            for (unsigned i = 0; i < 6u; ++i)
                dest[i] = (uint8_t)~dest[i];
    }
}

void display_channel_name(uint8_t *fb, unsigned page, const uint8_t *name,
                          uint32_t elapsed)
{
    struct font_layout layout = {0, 16, 0};
    for (const uint8_t *p = name; *p; ++p) {
        if (*p >= 0xa1u) {
            layout = identify_font();
            break;
        }
    }
    unsigned x = 0;
    for (const uint8_t *p = visible_start(name, elapsed, layout); *p; p += glyph_bytes(*p)) {
        unsigned width = glyph_width(*p, layout);
        if (x + width > LCD_WIDTH)
            break;
        uint8_t *dest = fb + page * LCD_WIDTH + x;
        uint8_t glyph[32];
        if (*p >= 0xa1) {
            /* GB2312 每区 94 个码位，字模是上下两个 16 列 LCD 页。 */
            unsigned slot = (*p - 0xa1u) * 94u + p[1] - 0xa1u;
            if (glyph_read(GB2312_BASE + 32u * slot, glyph, sizeof glyph)) {
                for (unsigned column = 0; column < layout.columns; ++column) {
                    unsigned i = column + layout.first_column;
                    unsigned pixels = (glyph[i] | (unsigned)glyph[i + 16] << 8) >> layout.shift;
                    dest[column] = (uint8_t)pixels;
                    dest[LCD_WIDTH + column] = (uint8_t)(pixels >> 8);
                }
            } else {
                frontpanel_draw_text_at(fb, page, x, "?", false);
            }
        } else if (*p != ' ') {
            /* ASCII 每个字形占 6 列，垂直偏移 3 像素以对齐同一行汉字。 */
            if (glyph_read(SMALL_ASCII_BASE + 6u * (*p - '!'), glyph, 6)) {
                for (unsigned column = 0; column < 6; ++column) {
                    dest[column] = (uint8_t)(glyph[column] << 3);
                    dest[LCD_WIDTH + column] = glyph[column] >> 5;
                }
            } else {
                char ascii[2] = {(char)*p, '\0'};
                frontpanel_draw_text_at(fb, page, x, ascii, false);
            }
        }
        x += width;
    }
}

char *format_frequency(char *text, uint32_t hz)
{
    /* 频率保留到 10 Hz，用整数写出五位 MHz 小数，避免引入浮点格式化。 */
    char *out = format_decimal(text, hz / 1000000u);
    *out++ = '.';
    return format_number(out, hz % 1000000u / 10u, 5);
}
