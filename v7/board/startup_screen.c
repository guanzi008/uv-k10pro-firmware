#include "startup_screen.h"
#include "battery.h"
#include "k10/nor_settings.h"
#include "k10/spi_nor.h"
#include "settings_picture.h"
#include <string.h>

static void draw_line(uint8_t *fb, unsigned page, const uint8_t *line, unsigned advance)
{
    unsigned len = 0;
    while (len < 15 && line[len] && line[len] != 0xff)
        ++len;
    unsigned x = len * advance < 128 ? (128u - len * advance) / 2u : 0;
    for (unsigned i = 0; i < len;) {
        uint8_t ch = line[i++];
        uint32_t address;
        unsigned width, step;
        if (ch >= 0xa1 && ch <= 0xfe && i < len && line[i] >= 0xa1 && line[i] <= 0xfe) {
            address = 0x56c00u + ((ch-0xa1u) * 94u + line[i++] - 0xa1u) * 32u;
            step = 2u * advance;
            width = 16;
        } else {
            step = advance;
            width = 7;
            if (ch < 0x21 || ch > 0x7f) { x += step; continue; }
            address = 0x56600u + (ch-0x21u)*14u;
        }
        if (x + step > 128)
            break;
        uint8_t glyph[32];
        if (spi_nor_read(address,glyph,2u*width)) {
            memcpy(fb+page*128u+x,glyph,width);
            memcpy(fb+(page+1u)*128u+x,glyph+width,width);
        }
        x += step;
    }
}

static void voltage(uint8_t *fb)
{
    uint16_t value;
    uint8_t label[10] = "--.--V";
    battery_poll();
    if (battery_centivolts(&value)) {
        unsigned n = 0, volts = value / 100u;
        if (volts >= 100u) label[n++] = '0' + volts / 100u;
        if (volts >= 10u) label[n++] = '0' + volts / 10u % 10u;
        label[n++] = '0' + volts % 10u;
        label[n++] = '.';
        label[n++] = '0' + value / 10u % 10u;
        label[n++] = '0' + value % 10u;
        label[n++] = 'V';
        label[n] = 0;
    }
    draw_line(fb,2,(const uint8_t *)"VOLTAGE",10);
    draw_line(fb,4,label,10);
}

bool startup_screen_draw(uint8_t fb[1024])
{
    uint8_t mode;
    if (!spi_nor_read(K10_SETTINGS_GENERAL+23u,&mode,1))
        return false;
    if (mode == 4)
        return false;
    memset(fb, mode ? 0 : 0xff, 1024);
    if (!mode)
        return true;
    if (mode == 1) {
        uint8_t text[32];
        if (!spi_nor_read(K10_SETTINGS_GENERAL+248u,text,sizeof text))
            return false;
        draw_line(fb,2,text,8);
        draw_line(fb,4,text+16,8);
        return true;
    }
    if (mode == 3) {
        uint8_t header[8];
        if (spi_nor_read(K10_PICTURE_BASE,header,sizeof header) &&
            !memcmp(header,"\x5a\x5a\xbc\x9a\x00\x04",6) && spi_nor_read(K10_PICTURE_BASE+8u,fb,1024))
            return true;
        memset(fb,0,1024);
    }
    voltage(fb);
    return true;
}
