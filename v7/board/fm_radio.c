#include "fm_radio.h"
#include "decimal.h"
#include "receive_board.h"

#if K10_HAS_FM_RADIO
#include "panel.h"
#include "settings.h"
#include "k10/frontpanel.h"
#include "k10/hal.h"
#include "k10/keypad.h"
#include "k10/nor_settings.h"
#include "k10/spi_nor.h"
#include <string.h>

#if K10_FEATURE_SI4732
#include "broadcast.h"
#include "k10/si4732.h"
#include "radio_memory.h"
#endif

#if K10_FEATURE_SI4732 && K10_FEATURE_BK1080
/* 原厂双芯片板用 BK1080 听 FM，用 Si4732 听 AM 和 SSB。 */
static bool use_bk1080;
#else
#define use_bk1080 K10_FEATURE_BK1080
#endif

static bool fm_tune(uint16_t frequency)
{
#if K10_FEATURE_BK1080
    if (use_bk1080)
        return bk1080_tune(frequency);
#endif
#if K10_FEATURE_SI4732
    return si4732_fm_listen_tune(frequency);
#else
    return false;
#endif
}

static bool fm_power_down(void)
{
#if K10_FEATURE_BK1080
    if (use_bk1080)
        return bk1080_power_down();
#endif
#if K10_FEATURE_SI4732
    return si4732_power_down();
#else
    return true;
#endif
}

static bool fm_setup(void)
{
#if K10_FEATURE_SI4732
    return use_bk1080 || si4732_fm_setup(broadcast_reference_clock());
#else
    return true;
#endif
}

static bool fm_prepare(void)
{
#if K10_FEATURE_SI4732
    if (!use_bk1080 && !si4732_init())
        return false;
#endif
    return fm_setup();
}

enum { NORMAL, FREQUENCY, SAVE_PRESET };
enum fm_audio { PLAYING, IN_CALL, HOLD, STOP_FAILED, START_FAILED };

static bool in_band(const struct fm_radio *r, uint32_t word)
{
    return word >= r->low * 1000u && word <= r->high * 1000u;
}

static bool station(struct fm_radio *r, uint16_t freq)
{
    bk4829_set_audio_gate(false);
    /* 原厂芯片将 10 kHz 频率字向下折算成 100 kHz 信道。显示与保存使用实际频点。 */
    if (use_bk1080)
        freq -= freq % 10u;
    if (!fm_tune(freq)) {
        r->notice = "TUNE FAILED";
        return false;
    }
    r->frequency = freq;
    r->notice = NULL;
    bk4829_set_audio_gate(true);
    return true;
}

enum { SCAN_IDLE, SCAN_CONFIRM, SCAN_ONE, SCAN_ALL };
enum { SCAN_FIRST_MS = 300, SCAN_STEP_MS = 100, SI_SEEK_TIMEOUT_MS = 40000 };

static bool scan_detach(struct fm_radio *r)
{
#if K10_FEATURE_SI4732
    if (r->scan.busy) {
        if (!si4732_fm_seek_cancel())
            return false;
        r->scan.busy = false;
    }
#else
    (void)r;
#endif
    return true;
}

static bool scan_restore(struct fm_radio *r)
{
    if (!scan_detach(r)) {
        (void)fm_power_down();
#if K10_FEATURE_SI4732
        r->scan.busy = false;
#endif
        if (!fm_prepare())
            return false;
    }
    return station(r, r->frequency);
}

bool fm_radio_cancel_scan(struct fm_radio *r)
{
    unsigned mode = r->scan.mode;
    if (mode == SCAN_IDLE)
        return false;
    r->scan.mode = SCAN_IDLE;
    if (mode != SCAN_CONFIRM && r->phase == PLAYING)
        (void)scan_restore(r);
    return true;
}

static void scan_failed(struct fm_radio *r, const char *reason)
{
    r->scan.mode = SCAN_IDLE;
    (void)scan_restore(r);
    r->notice = reason;
}

static void scan_tune(struct fm_radio *r, uint16_t frequency, uint32_t due)
{
    if (!scan_detach(r) || !fm_tune(frequency)) {
        scan_failed(r, "SCAN TUNE FAILED");
        return;
    }
    r->scan.frequency = frequency;
#if K10_FEATURE_SI4732
    if (!use_bk1080) {
        r->scan.busy = true;
        if (!si4732_fm_seek(r->low, r->high, r->step, r->scan.direction > 0)) {
            scan_failed(r, "SCAN TUNE FAILED");
            return;
        }
        due = hal_millis() + SI_SEEK_TIMEOUT_MS;
    }
#endif
    r->scan.due = due;
}

static uint16_t scan_next(const struct fm_radio *r, uint16_t current)
{
    int next = current + r->scan.direction * r->step;
    if (next < r->low)
        return r->high;
    return next > r->high ? r->low : (uint16_t)next;
}

static void scan_begin(struct fm_radio *r, bool all)
{
    if (!all && r->memory) {
        r->notice = "SWITCH TO VFO";
        return;
    }
    struct fm_scan *scan = &r->scan;
    scan->mode = all ? SCAN_ALL : SCAN_ONE;
    scan->count = 0;
    scan->direction = 1;
    bk4829_set_audio_gate(false);
#if K10_FEATURE_BK1080
    /* 原厂由当前频点（全搜时由下限）初始化相邻台判定，再开始扫描。 */
    if (use_bk1080 && !bk1080_seek_seed(&scan->recent, all ? r->low : r->frequency)) {
        scan_failed(r, "SCAN READ FAILED");
        return;
    }
#endif
    r->notice = NULL;
    scan_tune(r, all ? r->low : scan_next(r, r->frequency), hal_millis() + SCAN_FIRST_MS);
}

static void scan_poll(struct fm_radio *r, uint32_t now)
{
    struct fm_scan *scan = &r->scan;
    if (scan->mode < SCAN_ONE)
        return;
    bool hit, ended;
#if K10_FEATURE_BK1080
    if (use_bk1080) {
        if ((int32_t)(now - scan->due) < 0)
            return;
        enum bk1080_station sample = bk1080_seek_test(&scan->recent, scan->frequency, r->low);
        if (sample == BK1080_READ_FAILED) {
            scan_failed(r, "SCAN READ FAILED");
            return;
        }
        hit = sample == BK1080_STATION;
        ended = scan->frequency == r->high;
    } else
#endif
    {
#if K10_FEATURE_SI4732
        uint16_t frequency;
        int sample = si4732_fm_seek_poll(&frequency);
        /* 无信号且 50 kHz 步进时，整段 22 MHz 最坏约 35 秒。 */
        if (!sample && (int32_t)(now - scan->due) < 0)
            return;
        if (sample <= 0 || frequency < r->low || frequency > r->high) {
            scan_failed(r, "SCAN READ FAILED");
            return;
        }
        scan->busy = false;
        scan->frequency = frequency;
        hit = sample == 2;
        ended = !hit || frequency == r->high;
#else
        return;
#endif
    }
    if (scan->mode == SCAN_ALL) {
        if (hit)
            scan->stations[scan->count++] = scan->frequency;
        if (!ended && scan->count < K10_FM_PRESET_COUNT) {
            scan_tune(r, scan->frequency + r->step, now + SCAN_STEP_MS);
            return;
        }
        scan->mode = SCAN_IDLE;
        if (!settings_fm_scan(scan->stations, scan->count, r->vfo)) {
            scan_failed(r, "PRESET SAVE FAILED");
            return;
        }
        r->memory = scan->count != 0;
        r->index = 0;
        r->changed = false;
        if (station(r, r->memory ? scan->stations[0] : r->vfo))
            r->notice = r->memory ? "PRESETS SAVED" : "NO STATION";
    } else if (hit || ended) {
        scan->mode = SCAN_IDLE;
        r->frequency = scan->frequency;
        if (hit) {
            r->vfo = r->frequency;
            r->changed = true;
        }
        if (use_bk1080)
            bk4829_set_audio_gate(true);
        else if (!station(r, r->frequency))
            return; /* Si4732 完成硬件搜索后再以回报频率进入普通播放。 */
        r->notice = hit ? NULL : "NO STATION";
    } else {
        scan_tune(r, scan_next(r, scan->frequency), now + SCAN_STEP_MS);
    }
}

static bool recall(struct fm_radio *r, uint8_t index, int direction)
{
    for (unsigned i = 0; i < K10_FM_PRESET_COUNT; ++i) {
        uint32_t word;
        if (!spi_nor_read(K10_FM_PRESETS + 8u * index, (uint8_t *)&word, sizeof word)) {
            r->notice = "PRESET READ FAILED";
            return false;
        }
        if (in_band(r, word)) {
            if (!station(r, (uint16_t)(word / 1000u)))
                return false;
            r->index = index;
            r->memory = true;
            return true;
        }
        index = (index + direction + K10_FM_PRESET_COUNT) % K10_FM_PRESET_COUNT;
    }
    r->notice = "NO FM PRESETS";
    return false;
}

static bool open_fm(struct fm_radio *r)
{
    uint8_t region = 1, header[16];
    if (!spi_nor_read(0x13030u, &region, 1))
        region = 1;
    r->low = region == 0u ? 7600u : 8600u;
    r->high = region == 0u ? 8800u : 10800u;
    /* 中文原厂 0x0800F49C 的广播台表。单独打开 FM 始终使用第 0 组。 */
    if (!spi_nor_read(K10_FM_STATE, header, sizeof header))
        memset(header, 0xff, sizeof header);
    r->step = use_bk1080 ? 10u : header[3] == 0 ? 5u : header[3] == 2 ? 20u : 10u;
    r->index = header[1] < K10_FM_PRESET_COUNT ? header[1] : 0u;
    uint32_t word;
    memcpy(&word, header + 8, sizeof word);
    r->vfo = r->low;
    if (in_band(r, word))
        r->vfo += (uint16_t)((word / 1000u - r->low) / r->step * r->step);
    r->memory = r->changed = false;
    r->frequency = 0;
    return (header[0] == 1u && recall(r, r->index, 1)) || station(r, r->vfo);
}

bool fm_radio_open(struct fm_radio *r)
{
    memset(r, 0, sizeof *r);
    bk4829_set_audio_gate(false);
    if (!bk4829_probe())
        return false;
#if K10_FEATURE_SI4732
    r->si_available = si4732_init();
#if K10_FEATURE_BK1080
    bool found_bk1080 = !r->si_available || bk1080_probe();
    use_bk1080 = found_bk1080 && si4732_power_down();
    if (found_bk1080 && !use_bk1080)
        return false;
#else
    if (!r->si_available)
        return false;
#endif
#endif
    uint8_t priority;
    /* 0x0800F970 和 0x08008122。0 同时监听对讲，1 及非法值只听广播。 */
    r->watch = spi_nor_read(0x13020u, &priority, 1) && priority == 0;
    if (r->watch) {
        if (!panel_broadcast_rx_tune())
            return false;
        r->bk_audio = bk4829_read_register(0x47);
        if (r->bk_audio == 0xffffu)
            return false;
        bk4829_write_register(0x47, 0x6042);
        bk4829_fm_watch(true);
    }
#if K10_FEATURE_SI4732
    if (use_bk1080 && r->si_available) {
        uint16_t outputs = bk4829_read_register(0x33);
        if (outputs == 0xffffu)
            return false;
        r->previous_vhf_path = (outputs & 4u) != 0;
    }
    if (r->si_available && (!spi_nor_read(K10_SETTINGS_RADIO, &r->band, 1) || r->band > 3u))
        r->band = 0;
    if (r->band) {
        if (use_bk1080)
            bk4829_set_output(4, false);
        broadcast_select(r->band + 1u);
        return true;
    }
#endif
    return fm_setup() && open_fm(r);
}

static bool save_fm(const struct fm_radio *r)
{
    return !r->changed || settings_fm_state(r->memory, r->index, r->vfo);
}

bool fm_radio_close(struct fm_radio *r)
{
    bk4829_set_audio_gate(false);
    bk4829_fm_watch(false);
#if K10_FEATURE_SI4732
    if (r->band) {
        bool closed = broadcast_close();
        if (use_bk1080)
            bk4829_set_output(4, r->previous_vhf_path);
        return closed;
    }
#endif
    (void)scan_detach(r);
    bool off = fm_power_down();
    return save_fm(r) && off;
}

bool fm_radio_show_call(const struct fm_radio *r)
{
    return r->phase == IN_CALL || r->phase == HOLD;
}

void fm_radio_poll(struct fm_radio *r, uint32_t now)
{
    bool am = false;
#if K10_FEATURE_SI4732
    am = r->band != 0;
#endif
    if (!r->watch) {
        goto play;
    }
    if (!am && !r->frequency)
        return;
    bk4829_squelch_poll(now);
    bool call = bk4829_fm_call();
    if (call) {
        if (r->phase == IN_CALL)
            return;
        if (r->phase == STOP_FAILED && (int32_t)(now - r->deadline) < 0)
            return;
        bk4829_set_audio_gate(false);
        /* 原厂从 0x08010374 关闭广播音源，接着在 0x080104B4 恢复对讲解调。 */
        (void)scan_detach(r);
        bool off;
#if K10_FEATURE_SI4732
        if (am)
            off = broadcast_pause();
        else
#endif
            off = fm_power_down();
        if (!off) {
            r->notice = "FM STOP FAILED";
            r->phase = STOP_FAILED;
            r->deadline = now + 1000u;
            return;
        }
#if K10_FEATURE_SI4732
        r->scan.busy = false;
#endif
        bk4829_write_register(0x47, r->bk_audio);
#if K10_FEATURE_SI4732
        if (am && use_bk1080)
            bk4829_set_output(4, r->previous_vhf_path);
#endif
        bk4829_set_audio_gate(true);
        r->phase = IN_CALL;
        r->notice = NULL;
        return;
    }
    if (r->phase == IN_CALL || r->phase == STOP_FAILED) {
        bk4829_set_audio_gate(false);
        bk4829_write_register(0x47, 0x6042);
        /* 0x08011FB2 装入 500，0x0800CC74 每 10 ms 减一，第二次来话重计。 */
        r->phase = HOLD;
        r->deadline = now + 5000u;
        return;
    }
    if (r->phase == PLAYING)
        goto play;
    if ((int32_t)(now - r->deadline) < 0)
        return;
#if K10_FEATURE_SI4732
    if (am) {
        r->phase = PLAYING;
        r->notice = NULL;
        if (use_bk1080)
            bk4829_set_output(4, false);
        broadcast_resume();
        return;
    }
#endif
    bool scanning = r->scan.mode >= SCAN_ONE;
    bool prepared = fm_prepare();
    if (prepared && scanning) {
        r->phase = PLAYING;
        r->notice = NULL;
        scan_tune(r, r->scan.frequency, now + SCAN_FIRST_MS);
        return;
    }
    if (prepared && fm_tune(r->frequency)) {
        bk4829_set_audio_gate(true);
        r->phase = PLAYING;
        r->notice = NULL;
    } else {
        (void)fm_power_down();
        r->phase = START_FAILED;
        r->notice = "FM RESUME FAILED";
        r->deadline = now + 1000u;
    }
    return;

play:
#if K10_FEATURE_SI4732
    if (am) {
        broadcast_poll();
        return;
    }
#endif
    scan_poll(r, now);
}

static void confirm(struct fm_radio *r)
{
    if (r->edit == FREQUENCY) {
        if (r->digits && r->digits <= 5 && r->input >= r->low && r->input <= r->high) {
            if (station(r, (uint16_t)r->input)) {
                r->vfo = r->frequency;
                r->memory = false;
                r->changed = true;
            }
        } else {
            r->notice = "FREQ OUT OF RANGE";
        }
    } else if (r->digits && r->digits <= 2 && r->input >= 1 && r->input <= K10_FM_PRESET_COUNT) {
        if (settings_fm_preset((uint8_t)(r->input - 1u), r->frequency))
            r->notice = "PRESET SAVED";
        else
            r->notice = "PRESET SAVE FAILED";
    } else {
        r->notice = "PRESET 01-32";
    }
    r->edit = NORMAL;
}

#if K10_FEATURE_SI4732
static void next_band(struct fm_radio *r)
{
    uint8_t next = (r->band + 1u) & 3u;
    if (!(r->band ? broadcast_save_selection() : save_fm(r))) {
        r->notice = "BAND SAVE FAILED";
        return;
    }
    bool leaving_bk1080 = use_bk1080 && !r->band;
    if (leaving_bk1080) {
        bk4829_set_audio_gate(false);
        if (!fm_power_down()) {
            r->notice = "FM STOP FAILED";
            return;
        }
    }
    if (!settings_radio_band(next)) {
        if (leaving_bk1080)
            (void)station(r, r->frequency);
        r->notice = "BAND SAVE FAILED";
        return;
    }
    if (leaving_bk1080)
        bk4829_set_output(4, false);
    r->band = next;
    r->changed = false;
    r->notice = NULL;
    if (next) {
        broadcast_select(next + 1u);
    } else {
        r->frequency = 0;
        bool paused = broadcast_pause();
        if (use_bk1080)
            bk4829_set_output(4, r->previous_vhf_path);
        if (!paused || !fm_prepare() || !open_fm(r))
            (void)fm_power_down();
    }
}

bool fm_radio_si_controls_ready(const struct fm_radio *r)
{
    return r->si_available && r->phase == PLAYING &&
           (r->band ? !broadcast_editing() : !r->edit && r->scan.mode == SCAN_IDLE);
}
#endif

void fm_radio_key(struct fm_radio *r, uint8_t key)
{
    if (r->phase != PLAYING)
        return;
#if K10_FEATURE_SI4732
    if (key == KEYPAD_BAND && fm_radio_si_controls_ready(r)) {
        next_band(r);
        return;
    }
    if (r->band) {
        r->notice = NULL;
        broadcast_key(key, true);
        return;
    }
#endif
    if (!r->frequency) {
        if (key == 17u && !fm_radio_open(r))
            (void)fm_radio_close(r);
        return;
    }
    if (r->scan.mode != SCAN_IDLE) {
        if (r->scan.mode == SCAN_CONFIRM && key == 17u)
            scan_begin(r, true);
        else if (r->scan.mode == SCAN_ONE && (key == 12u || key == 13u)) {
            r->scan.direction = key == 12u ? -1 : 1;
            scan_tune(r, scan_next(r, r->scan.frequency), hal_millis() + SCAN_STEP_MS);
        }
        return;
    }
    if (r->edit) {
        if (key <= 9u && r->digits < 6u) {
            r->input = 10u * r->input + key;
            ++r->digits;
        } else if (key == 17u) {
            confirm(r);
        }
        return;
    }
    if (key == 3u) {
        scan_begin(r, false);
        return;
    }
    if (key == 4u) {
        r->scan.mode = SCAN_CONFIRM;
        return;
    }
    if (key == 0u || key == 2u) {
        r->edit = key == 0u ? FREQUENCY : SAVE_PRESET;
        r->digits = 0;
        r->input = 0;
        r->notice = NULL;
        return;
    }
    if (key == 1u || key == KEYPAD_VFO_MR) {
        if (r->memory) {
            if (!station(r, r->vfo))
                return;
            r->memory = false;
        } else if (!recall(r, r->index, 1)) {
            return;
        }
        r->changed = true;
    } else if (key == 12u || key == 13u) {
        int direction = key == 12u ? -1 : 1;
        if (r->memory) {
            uint8_t next = (r->index + direction + K10_FM_PRESET_COUNT) % K10_FM_PRESET_COUNT;
            if (!recall(r, next, direction))
                return;
        } else {
            int next = r->frequency + direction * r->step;
            if (next < r->low) next = r->high;
            if (next > r->high) next = r->low;
            if (!station(r, (uint16_t)next))
                return;
            r->vfo = r->frequency;
        }
        r->changed = true;
    }
}

void fm_radio_draw(const struct fm_radio *r, uint8_t *fb)
{
#if K10_FEATURE_SI4732
    if (r->band) {
        broadcast_draw(fb, true, r->notice);
        return;
    }
#endif
    char line[22];
    frontpanel_draw_text(fb, 0, "FM RADIO", true);
    if (!r->frequency) {
        frontpanel_draw_text(fb, 2, "RADIO START FAILED", false);
        frontpanel_draw_text(fb, 5, "MENU RETRY", false);
        frontpanel_draw_text(fb, 7, "EXIT CLOSE", false);
        return;
    }
    uint16_t frequency = r->frequency;
    if (r->scan.mode >= SCAN_ONE)
        frequency = r->scan.frequency;
    char *end = format_decimal(line, frequency / 100u);
    *end++ = '.';
    end = format_number(end, frequency % 100u, 2);
    strcpy(end, " MHz");
    frontpanel_draw_text(fb, 1, line, false);
    if (r->scan.mode != SCAN_IDLE) {
        if (r->scan.mode == SCAN_CONFIRM) {
            frontpanel_draw_text(fb, 3, "REPLACE FM PRESETS?", false);
            frontpanel_draw_text(fb, 5, "MENU CONFIRM", false);
        } else {
            frontpanel_draw_text(fb, 3, r->scan.mode == SCAN_ONE ? "SEEKING" : "SCANNING FM", false);
            if (r->scan.mode == SCAN_ALL) {
                strcpy(line, "FOUND ");
                format_decimal(line + 6, r->scan.count);
                frontpanel_draw_text(fb, 5, line, false);
            } else
                frontpanel_draw_text(fb, 5, "UP/DOWN DIRECTION", false);
        }
        frontpanel_draw_text(fb, 7, "EXIT CANCEL", false);
        return;
    }
    if (r->memory) {
        strcpy(line, "PRESET ");
        format_decimal(line + 7, r->index + 1u);
        frontpanel_draw_text(fb, 2, line, false);
    }
    if (r->edit) {
        frontpanel_draw_text(fb, 3, r->edit == FREQUENCY ? "ENTER MHz x100" : "SAVE TO 01-32", false);
        if (r->digits) {
            format_decimal(line, r->input);
            frontpanel_draw_text(fb, 4, line, true);
        }
        frontpanel_draw_text(fb, 6, "MENU CONFIRM", false);
    } else {
        if (r->notice)
            frontpanel_draw_text(fb, 3, r->notice, false);
        frontpanel_draw_text(fb, 4, "0 FREQ  1 PRESET/VFO", false);
        frontpanel_draw_text(fb, 5, "2 SAVE  3 SEEK", false);
        frontpanel_draw_text(fb, 6, "4 AUTO PRESET", false);
#if K10_FEATURE_SI4732
        if (r->si_available) {
            frontpanel_draw_text(fb, 7, "BAND NEXT  8 SPEC", false);
            return;
        }
#endif
    }
    frontpanel_draw_text(fb, 7, "UP/DOWN TUNE   EXIT", false);
}
#endif
