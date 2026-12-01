/* SPDX-License-Identifier: MIT */
#include "k10/board.h"
#include "k10/diagnostics.h"
#include "k10/frontpanel.h"
#include "k10/keypad.h"

/* Existing 5x7 glyphs stored in LCD column order, bit 0 at the top. */
static const uint8_t alphabet['Z' - ' ' + 1][5] = {
    [' ' - ' '] = {0x00, 0x00, 0x00, 0x00, 0x00},
    ['!' - ' '] = {0x00, 0x00, 0x5f, 0x00, 0x00},
    ['"' - ' '] = {0x00, 0x03, 0x00, 0x03, 0x00},
    ['\'' - ' '] = {0x00, 0x04, 0x03, 0x00, 0x00},
    ['(' - ' '] = {0x00, 0x1c, 0x22, 0x41, 0x00},
    [')' - ' '] = {0x00, 0x41, 0x22, 0x1c, 0x00},
    ['+' - ' '] = {0x08, 0x08, 0x3e, 0x08, 0x08},
    [',' - ' '] = {0x00, 0x40, 0x20, 0x00, 0x00},
    ['-' - ' '] = {0x08, 0x08, 0x08, 0x08, 0x08},
    ['.' - ' '] = {0x00, 0x00, 0x60, 0x60, 0x00},
    ['/' - ' '] = {0x60, 0x10, 0x08, 0x04, 0x03},
    ['0' - ' '] = {0x3e, 0x51, 0x49, 0x45, 0x3e},
    ['1' - ' '] = {0x00, 0x42, 0x7f, 0x40, 0x00},
    ['2' - ' '] = {0x42, 0x61, 0x51, 0x49, 0x46},
    ['3' - ' '] = {0x41, 0x49, 0x49, 0x49, 0x36},
    ['4' - ' '] = {0x18, 0x14, 0x12, 0x7f, 0x10},
    ['5' - ' '] = {0x4f, 0x49, 0x49, 0x49, 0x31},
    ['6' - ' '] = {0x3e, 0x49, 0x49, 0x49, 0x30},
    ['7' - ' '] = {0x01, 0x71, 0x09, 0x05, 0x03},
    ['8' - ' '] = {0x36, 0x49, 0x49, 0x49, 0x36},
    ['9' - ' '] = {0x06, 0x49, 0x49, 0x49, 0x3e},
    [':' - ' '] = {0x00, 0x00, 0x36, 0x00, 0x00},
    [';' - ' '] = {0x00, 0x40, 0x36, 0x00, 0x00},
    ['<' - ' '] = {0x00, 0x08, 0x14, 0x22, 0x00},
    ['=' - ' '] = {0x14, 0x14, 0x14, 0x14, 0x14},
    ['>' - ' '] = {0x00, 0x22, 0x14, 0x08, 0x00},
    ['?' - ' '] = {0x02, 0x01, 0x51, 0x09, 0x06},
    ['A' - ' '] = {0x7e, 0x09, 0x09, 0x09, 0x7e},
    ['B' - ' '] = {0x7f, 0x49, 0x49, 0x49, 0x36},
    ['C' - ' '] = {0x3e, 0x41, 0x41, 0x41, 0x22},
    ['D' - ' '] = {0x7f, 0x41, 0x41, 0x41, 0x3e},
    ['E' - ' '] = {0x7f, 0x49, 0x49, 0x49, 0x41},
    ['F' - ' '] = {0x7f, 0x09, 0x09, 0x09, 0x01},
    ['G' - ' '] = {0x3e, 0x41, 0x49, 0x49, 0x7a},
    ['H' - ' '] = {0x7f, 0x08, 0x08, 0x08, 0x7f},
    ['I' - ' '] = {0x00, 0x41, 0x7f, 0x41, 0x00},
    ['J' - ' '] = {0x30, 0x40, 0x41, 0x3f, 0x01},
    ['K' - ' '] = {0x7f, 0x08, 0x14, 0x22, 0x41},
    ['L' - ' '] = {0x7f, 0x40, 0x40, 0x40, 0x40},
    ['M' - ' '] = {0x7f, 0x02, 0x0c, 0x02, 0x7f},
    ['N' - ' '] = {0x7f, 0x06, 0x08, 0x30, 0x7f},
    ['O' - ' '] = {0x3e, 0x41, 0x41, 0x41, 0x3e},
    ['P' - ' '] = {0x7f, 0x09, 0x09, 0x09, 0x06},
    ['Q' - ' '] = {0x3e, 0x41, 0x51, 0x21, 0x5e},
    ['R' - ' '] = {0x7f, 0x09, 0x19, 0x29, 0x46},
    ['S' - ' '] = {0x46, 0x49, 0x49, 0x49, 0x31},
    ['T' - ' '] = {0x01, 0x01, 0x7f, 0x01, 0x01},
    ['U' - ' '] = {0x3f, 0x40, 0x40, 0x40, 0x3f},
    ['V' - ' '] = {0x1f, 0x20, 0x40, 0x20, 0x1f},
    ['W' - ' '] = {0x7f, 0x20, 0x18, 0x20, 0x7f},
    ['X' - ' '] = {0x63, 0x14, 0x08, 0x14, 0x63},
    ['Y' - ' '] = {0x03, 0x04, 0x78, 0x04, 0x03},
    ['Z' - ' '] = {0x61, 0x51, 0x49, 0x45, 0x43},
};

struct line { char text[22]; size_t count; };

static void append(struct line *line, const char *text)
{
    while (*text != '\0' && line->count < sizeof(line->text) - 1u) {
        line->text[line->count++] = *text++;
    }
    line->text[line->count] = '\0';
}

static void number(struct line *line, uint32_t value, uint32_t radix, size_t width)
{
    static const char digits[] = "0123456789ABCDEF";
    char reverse[10];
    size_t count = 0u;
    do {
        reverse[count++] = digits[value % radix];
        value /= radix;
    } while (value != 0u && count < sizeof(reverse));
    while (count < width && count < sizeof(reverse)) { reverse[count++] = '0'; }
    while (count != 0u) {
        char digit[2] = {reverse[--count], '\0'};
        append(line, digit);
    }
}

void frontpanel_draw_text_at(uint8_t *framebuffer, unsigned page, unsigned x,
                            const char *text, bool inverted)
{
    if (page >= 8u) { return; }
    uint8_t *pixels = framebuffer + page * 128u;
    uint8_t background = inverted ? 0xffu : 0u;
    while (x <= 122u && *text) {
        unsigned index = (unsigned)(unsigned char)*text - ' ';
        const uint8_t *columns = alphabet['?' - ' '];
        if (index < sizeof(alphabet) / sizeof(alphabet[0])) {
            const uint8_t *glyph = alphabet[index];
            if (!index || (glyph[0] | glyph[1] | glyph[2] | glyph[3] | glyph[4])) {
                columns = glyph;
            }
        }
        for (unsigned col = 0; col < 5u; ++col) {
            pixels[x + col] = background ^ columns[col];
        }
        pixels[x + 5u] = background;
        x += 6u;
        ++text;
    }
}

static void draw_line(uint8_t *framebuffer, unsigned page, const struct line *line, bool inverted)
{
    uint8_t *pixels = framebuffer + page * 128u;
    for (unsigned i = 0u; i < 128u; ++i) { pixels[i] = inverted ? 0xffu : 0u; }
    frontpanel_draw_text_at(framebuffer, page, 0, line->text, inverted);
}

void frontpanel_draw_text(uint8_t *framebuffer, unsigned page, const char *text, bool inverted)
{
    if (page < 8u) {
        struct line line = {{0}, 0u};
        append(&line, text);
        draw_line(framebuffer, page, &line, inverted);
    }
}

bool frontpanel_render(uint8_t *framebuffer, size_t length,
                       const struct frontpanel_view *view)
{
    if (framebuffer == NULL || view == NULL || length != 1024u) { return false; }
    for (unsigned page = 0u; page < 8u; ++page) {
        struct line line = {{0}, 0u};
        switch (page) {
        case 0u:
            append(&line, "UV-K10 PRO DIAG");
            break;
        case 1u:
            append(&line, "PY32F071 ");
            number(&line, view->clock_hz / 1000u, 10u, 1u);
            append(&line, "KHZ");
            if ((view->flags & K10_FLAG_CLOCK_KNOWN) == 0u) { append(&line, "?"); }
            break;
        case 2u:
            append(&line, "NOR ID ");
            if ((view->flags & K10_FLAG_JEDEC_READ) != 0u) {
                number(&line, view->jedec_id & UINT32_C(0xffffff), 16u, 6u);
            } else { append(&line, "------"); }
            break;
        case 3u:
            append(&line, "FLASH ");
            if (view->flash_error != 0u) {
                append(&line, "ERR "); number(&line, view->flash_error, 10u, 1u);
            } else if ((view->flags & K10_FLAG_JEDEC_READ) == 0u) {
                append(&line, "WAIT");
            } else if (view->flash_capacity == 0u) {
                append(&line, "SIZE UNKNOWN");
            } else if (view->flash_capacity != K10_NOR_EXPECTED_CAPACITY_BYTES) {
                append(&line, "SIZE MISMATCH");
            } else { append(&line, "4MIB"); }
            break;
        case 4u:
            append(&line, "SI4732 ");
            if (view->receiver_error != 0u) {
                append(&line, "ERR "); number(&line, view->receiver_error, 10u, 1u);
            } else if ((view->flags & K10_FLAG_RECEIVER_REVISION) != 0u) {
                append(&line, "PN "); number(&line, view->receiver_part, 16u, 2u);
            } else { append(&line, "WAIT"); }
            break;
        case 5u:
            if (view->keypad_error == KEYPAD_DISABLED) { append(&line, "KEYPAD OFF"); }
            else if (view->keypad_error != KEYPAD_OK) {
                append(&line, "KEYPAD ERR "); number(&line, view->keypad_error, 10u, 1u);
            } else {
                append(&line, "KEY "); append(&line, keypad_label(view->key));
                append(&line, " RAW ");
                if (view->raw_key == KEYPAD_NONE) { append(&line, "--"); }
                else { number(&line, view->raw_key, 10u, 1u); }
            }
            break;
        case 6u:
            if (view->keypad_error == KEYPAD_DISABLED) { append(&line, "PA14 LEFT UNCHANGED"); }
            else if (view->keypad_error != KEYPAD_OK) { append(&line, "INPUT UNAVAILABLE"); }
            else {
                append(&line, view->ptt ? "PTT ON  EVT " : "PTT OFF EVT ");
                number(&line, view->key_events, 10u, 1u);
            }
            break;
        default:
            if (view->stage != K10_STAGE_READY) {
                append(&line, "BOOT STAGE "); number(&line, view->stage, 10u, 1u);
                break;
            }
            append(&line, "UP "); number(&line, view->uptime_ms / 1000u, 10u, 1u);
            append(&line, "S LCD E"); number(&line, view->display_error, 10u, 1u);
            break;
        }
        draw_line(framebuffer, page, &line, page == 0u);
    }
    return true;
}
