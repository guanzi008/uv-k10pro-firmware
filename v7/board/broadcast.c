#include "broadcast.h"

#if K10_FEATURE_SI4732
#include "receive_board.h"
#include "radio_memory.h"
#include "channel_display.h"
#include "crc32.h"
#include "k10/frontpanel.h"
#include "k10/keypad.h"
#include "k10/si4732.h"
#include "k10/spi_nor.h"
#include <string.h>

#define PATCH_BASE 0x0a0000u
#define PATCH_LENGTH 0x3dd8u
#define PATCH_CRC32 0x006b0145u

static const struct broadcast_band {
    const char *name;
    enum si4732_demod demod;
    uint16_t low, high, initial, step;  /* kHz */
} bands[] = {
    {"LW AM", SI4732_AM, 150, 519, 198, 1},
    {"MW AM", SI4732_AM, 520, 1799, 999, 9},
    {"SW AM", SI4732_AM, 1800, 30000, 6000, 5},
    {"LSB", SI4732_LSB, 520, 30000, 7100, 1},
    {"USB", SI4732_USB, 520, 30000, 14200, 1}
};
static const struct broadcast_band *band;
static enum { OFF, CHECK_PATCH, LOAD_PATCH, LISTEN, ERROR } state;
static uint32_t crc;
static uint16_t offset, channel_khz;
static int16_t bfo_hz;
static bool adjust_bfo, memory, changed, vfo_changed;
static struct radio_station vfo;
static uint8_t group, index, tuning_step, digits;
static uint8_t steps[2];
static enum { NO_ENTRY, ENTER_KHZ, SAVE_SLOT } entry;
static enum si4732_demod demod;
static uint32_t entry_khz;
static const char *error;

static void failed(const char *reason)
{
    bk4829_set_audio_gate(false);
    (void)si4732_power_down();
    state = ERROR;
    error = reason;
}

static bool tune(uint16_t khz, bool first)
{
    bk4829_set_audio_gate(false);
    if (!si4732_am_tune(demod, khz) ||
        (first && demod != SI4732_AM && (!si4732_am_filter() || !si4732_bfo(bfo_hz)))) {
        failed("TUNE ERROR");
        return false;
    }
    channel_khz = khz;
    state = LISTEN;
    error = NULL;
    bk4829_set_audio_gate(true);
    return true;
}

uint16_t broadcast_reference_clock(void)
{
    /* 原厂 0x0800EDD2 读校准块，0x0800EDF4 校验 REFCLK（Hz）。 */
    uint8_t bytes[2];
    uint16_t reference = 32768;
    if (spi_nor_read(0x20162u, bytes, sizeof bytes)) {
        uint16_t saved = bytes[0] | ((uint16_t)bytes[1] << 8);
        if (saved >= 31130u && saved <= 34406u)
            reference = saved;
    }
    return reference;
}

static void start_audio(void)
{
    bool ssb = demod != SI4732_AM;
    if (!si4732_am_setup(ssb, broadcast_reference_clock())) {
        failed("SI4732 SETUP FAILED");
        return;
    }
    (void)tune(channel_khz, true);
}

static void select_station(const struct radio_station *station)
{
    bool ssb = station->demod == SI4732_LSB || station->demod == SI4732_USB;
    bool reuse = state == LISTEN && (demod != SI4732_AM) == ssb;
    bk4829_set_audio_gate(false);
    channel_khz = station->frequency / 100u;
    demod = ssb ? station->demod : SI4732_AM;
    int offset_hz = station->bfo / 10 * 10;
    bfo_hz = ssb && offset_hz >= -16000 && offset_hz <= 16000 ? offset_hz : 0;
    adjust_bfo = false;
    error = NULL;
    if (!bk4829_probe()) {
        failed("AUDIO GATE UNAVAIL");
    } else if (reuse) {
        if (ssb && !si4732_bfo(bfo_hz))
            failed("SI4732 SETUP FAILED");
        else
            (void)tune(channel_khz, false);
    } else if (ssb) {
        /* 先验外置资源。擦除、截断或损坏的资源不能作为芯片命令发送。 */
        state = CHECK_PATCH;
        crc = UINT32_MAX;
        offset = 0;
    } else if (si4732_start_am(false)) {
        start_audio();
    } else {
        failed("SI4732 START FAILED");
    }
}

static bool recall(unsigned first, int direction)
{
    unsigned count = radio_slots(group);
    for (unsigned i = 0; i < count; ++i) {
        struct radio_station station;
        if (!spi_nor_read(radio_group_address(group) + 16u + 8u * first, &station, sizeof station)) {
            error = "PRESET READ FAILED";
            return false;
        }
        if (radio_frequency_valid(group, station.frequency)) {
            select_station(&station);
            index = first;
            memory = true;
            return state != ERROR;
        }
        first = (first + direction) & (count - 1u);
    }
    error = "NO PRESETS";
    return false;
}

bool broadcast_save_selection(void)
{
    if (changed && group && !settings_radio_selection(group, memory, index, vfo_changed ? &vfo : NULL)) {
        error = "PRESET SAVE FAILED";
        return false;
    }
    changed = vfo_changed = false;
    return true;
}

void broadcast_select(uint8_t key)
{
    if (key < 2u || key > 6u || !broadcast_save_selection())
        return;
    band = &bands[key - 2u];
    group = key <= 4u ? key - 1u : 0;
    memory = false;
    index = 0;
    entry = NO_ENTRY;
    tuning_step = steps[0] = steps[1] = band->step;
    vfo = (struct radio_station){.frequency = band->initial * 100u, .demod = band->demod};
    if (group) {
        uint8_t header[16];
        if (spi_nor_read(radio_group_address(group), header, sizeof header)) {
            static const uint8_t sizes[] = {1, 5, 10};
            for (unsigned i = 0; i < 2; ++i)
                steps[i] = sizes[header[4 + i] <= 2 ? header[4 + i] : 0];
            struct radio_station programmed;
            memcpy(&programmed, header + 8, sizeof programmed);
            if (radio_frequency_valid(group, programmed.frequency)) {
                if (programmed.demod < SI4732_AM || programmed.demod > SI4732_USB)
                    programmed.demod = SI4732_AM;
                tuning_step = steps[programmed.demod != SI4732_AM];
                uint32_t low = band->low * 100u, step = tuning_step * 100u;
                programmed.frequency -= (programmed.frequency - low) % step;
                vfo = programmed;
            }
            index = header[1] < radio_slots(group) ? header[1] : 0;
            if (header[0] == 1 && recall(index, 1))
                return;
        }
    }
    select_station(&vfo);
}

void broadcast_poll(void)
{
    uint8_t block[128];
    if (state != CHECK_PATCH && state != LOAD_PATCH)
        return;
    /* 每次主循环读一个校验块或发一个原厂 8 B 包，按键和 PTT 可在两包之间退出。 */
    unsigned count = state == CHECK_PATCH ? sizeof block : 8u;
    if (count > PATCH_LENGTH - offset)
        count = PATCH_LENGTH - offset;
    if (!spi_nor_read(PATCH_BASE + offset, block, count)) {
        failed("PATCH READ FAILED");
        return;
    }
    crc = crc32_update(crc, block, count);
    if (state == LOAD_PATCH && !si4732_patch_line(block)) {
        failed("PATCH LOAD FAILED");
        return;
    }
    offset += count;
    if (offset != PATCH_LENGTH)
        return;
    if (~crc != PATCH_CRC32) {
        failed("PATCH CRC ERROR");
    } else if (state == LOAD_PATCH) {
        start_audio();
    } else if (si4732_start_am(true)) {
        state = LOAD_PATCH;
        offset = 0;
        crc = UINT32_MAX;
    } else {
        failed("SI4732 START FAILED");
    }
}

bool broadcast_editing(void)
{
    return entry != NO_ENTRY;
}

void broadcast_key(uint8_t key, bool radio_page)
{
    /* 0 开始按 kHz 输入，允许属于波段快捷键的数字出现在频率中。 */
    if (entry != NO_ENTRY) {
        if (key <= 9u) {
            if (digits < 5u)
                entry_khz = 10u * entry_khz + key;
            /* 第六位标记输入超长，确认时保留当前台。 */
            if (digits < 6u)
                ++digits;
        } else if (key == 17u) {
            if (entry == SAVE_SLOT) {
                struct radio_station station = {.frequency = channel_khz * 100u, .demod = demod,
                                                 .reserved = 0xff, .bfo = bfo_hz};
                error = "INVALID PRESET";
                if (digits <= 3 && entry_khz && entry_khz <= radio_slots(group))
                    error = settings_radio_preset(group, entry_khz - 1, &station) ?
                            "PRESET SAVED" : "PRESET SAVE FAILED";
            } else if (digits && digits <= 5u && entry_khz >= band->low && entry_khz <= band->high) {
                if (tune((uint16_t)entry_khz, false)) {
                    memory = false;
                    vfo = (struct radio_station){.frequency = channel_khz * 100u, .demod = demod, .bfo = bfo_hz};
                    changed = vfo_changed = true;
                }
            } else {
                error = "FREQ OUT OF RANGE";
            }
            entry = NO_ENTRY;
        }
        return;
    }
    if (state == LISTEN && (key == 0u || (group && key == 7u))) {
        digits = entry_khz = 0;
        entry = key ? SAVE_SLOT : ENTER_KHZ;
        error = NULL;
        return;
    }
    if (!radio_page && key >= 2u && key <= 6u) {
        broadcast_select(key);
        return;
    }
    if (radio_page && key >= 4u && key <= 6u && !memory &&
        (state == LISTEN || state == ERROR)) {
        if (vfo.demod != key - 3u || state == ERROR) {
            vfo.demod = key - 3u; /* AM、LSB、USB 留在当前波段和频点。 */
            tuning_step = steps[vfo.demod != SI4732_AM];
            select_station(&vfo);
            changed = vfo_changed = true;
        }
        return;
    }
    if (state != LISTEN)
        return;
    if ((key == 10 || key == KEYPAD_VFO_MR) && group) {
        if (memory) {
            memory = false;
            select_station(&vfo);
            changed = true;
        } else if (recall(index, 1)) {
            changed = true;
        }
    } else if (key == 17 && demod != SI4732_AM) {
        adjust_bfo = !adjust_bfo;
    } else if (key == 12 || key == 13) {
        int sign = key == 12 ? 1 : -1;
        if (adjust_bfo) {
            int next = bfo_hz + sign * 10;
            if (next >= -16000 && next <= 16000) {
                if (si4732_bfo((int16_t)next)) {
                    bfo_hz = (int16_t)next;
                    if (!memory) {
                        vfo.bfo = bfo_hz;
                        changed = vfo_changed = true;
                    }
                } else
                    failed("BFO ERROR");
            }
        } else if (memory) {
            if (recall((index + sign) & (radio_slots(group) - 1u), sign))
                changed = true;
        } else {
            int next = channel_khz + sign * tuning_step;
            if (next >= band->low && next <= band->high && tune((uint16_t)next, false)) {
                vfo.frequency = channel_khz * 100u;
                changed = vfo_changed = true;
            }
        }
    }
}

void broadcast_fm_failed(void)
{
    failed("FM START FAILED");
}

bool broadcast_close(void)
{
    bool off = broadcast_pause();
    return broadcast_save_selection() && off;
}

bool broadcast_pause(void)
{
    bk4829_set_audio_gate(false);
    state = OFF;
    entry = NO_ENTRY;
    return si4732_power_down();
}

void broadcast_resume(void)
{
    struct radio_station station = {.frequency = channel_khz * 100u, .demod = demod, .bfo = bfo_hz};
    select_station(&station);
}

void broadcast_draw(uint8_t *fb, bool radio_page, const char *notice)
{
    char line[22];
    const char *label = demod == SI4732_LSB ? "LSB" : demod == SI4732_USB ? "USB" : band->name;
    if (radio_page && demod != SI4732_AM) {
        memcpy(line, band->name, 3);
        strcpy(line + 3, label);
        label = line;
    }
    frontpanel_draw_text(fb, 0, label, true);
    if (memory) {
        strcpy(line, "CH ");
        format_decimal(line + 3, index + 1u);
        frontpanel_draw_text_at(fb, 0, 81, line, true);
    }
    char *end = format_decimal(line, channel_khz);
    strcpy(end, " kHz");
    frontpanel_draw_text(fb, 1, line, false);
    if (entry != NO_ENTRY) {
        strcpy(line, entry == SAVE_SLOT ? "MEM " : "kHz ");
        if (digits)
            format_decimal(line + 4, entry_khz);
        frontpanel_draw_text(fb, 2, line, true);
        frontpanel_draw_text(fb, 3, digits > 5u ? "FREQ OUT OF RANGE" : "MENU CONFIRM", false);
    } else if (state == CHECK_PATCH || state == LOAD_PATCH) {
        strcpy(line, state == CHECK_PATCH ? "CHECK " : "LOAD ");
        end = format_decimal(line + strlen(line), 100u * offset / PATCH_LENGTH);
        strcpy(end, "%");
        frontpanel_draw_text(fb, 2, line, false);
    } else if (notice || error) {
        frontpanel_draw_text(fb, 2, notice ? notice : error, false);
    } else if (demod != SI4732_AM) {
        strcpy(line, bfo_hz < 0 ? "BFO -" : "BFO +");
        end = format_decimal(line + 5, (unsigned)(bfo_hz < 0 ? -bfo_hz : bfo_hz));
        strcpy(end, " Hz");
        frontpanel_draw_text(fb, 2, line, adjust_bfo);
        frontpanel_draw_text(fb, 3, "MENU FREQ/BFO", false);
    }
    frontpanel_draw_text(fb, 4, radio_page ? "0 kHz  VFO/MR 7 SAVE" :
                         group ? "0 kHz  A/B MEM 7 SAVE" : "0 ENTER kHz", false);
    frontpanel_draw_text(fb, 5, radio_page ? "BAND NEXT   8 SPEC" : "1 FM   2 LW   3 MW", false);
    frontpanel_draw_text(fb, 6, radio_page ? "4 AM   5 LSB  6 USB" : "4 SW   5 LSB  6 USB", false);
    frontpanel_draw_text(fb, 7, "UP/DOWN TUNE   EXIT", false);
}
#endif
