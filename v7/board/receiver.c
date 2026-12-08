#include "receiver.h"
#include "broadcast.h"
#include "fm_radio.h"
#include "aprs_page.h"
#include "cps_usb.h"
#include "settings.h"
#include "panel.h"
#include "receive_board.h"

#include "channel_display.h"
#include "cw.h"
#include "doppler-orbit.h"
#include "ft8_rx.h"
#include "spectrum.h"

#include "k10/frontpanel.h"
#include "k10/hal.h"
#include "k10/si4732.h"
#include "k10/spi_nor.h"

#include <string.h>

#define FM_SCAN_BINS 64u
#define LCD_TEXT_WIDTH 21
#define RSSI_DBM_BIAS 192

/* 菜单编号沿用 receive_mode。只有已编入的页面能取得采集区的所有权。 */
static enum receive_mode mode;
static const char *status_text;
#if K10_FEATURE_SI4732
static uint32_t fm_hz;
#endif
#if K10_HAS_ADC || K10_FEATURE_DOPPLER
static uint32_t nominal_hz;
#endif

/* 同一时刻只处理一种接收任务，RAM 按启用模式中的最大工作区分配。 */
static union {
#if K10_FEATURE_APRS
    struct aprs_page aprs;
#endif
    uint32_t cps[512u / sizeof(uint32_t)];  /* USB 与前台采集互斥，确保四字节对齐。 */
#if K10_HAS_FM_RADIO
    struct fm_radio fm_radio;
#endif
#if K10_HAS_SPECTRUM
    struct spectrum_scan spectrum;
#endif
#if K10_FEATURE_CW
    struct {
        struct cw_decoder decoder;
        char text[LCD_TEXT_WIDTH * 3 + 1];
        uint16_t pitch;
        uint8_t length, wpm;
    } cw;
#endif
#if K10_FEATURE_DOPPLER
    struct {
        struct doppler_look look;
        struct doppler_state state;
        struct gnss_fix fix;
        uint32_t fix_received_at;
        bool observe;
    } tracking;
#endif
#if K10_FEATURE_FT8
    struct ft8_rx ft8;
#endif
} acquisition;
#if K10_FEATURE_APRS
static bool aprs_workspace;

static void acquire_aprs_workspace(void)
{
    if (!aprs_workspace) {
        acquisition.aprs.last.sender[0] = acquisition.aprs.last.text[0] = 0;
        acquisition.aprs.listening = false;
        acquisition.aprs.reply.stage = 0;
        aprs_workspace = true;
    }
}

bool receiver_background_audio_active(void)
{
    return mode == RECEIVE_IDLE && aprs_workspace && acquisition.aprs.listening;
}

void receiver_background_audio_stop(void)
{
    if (receiver_background_audio_active()) {
        rx_adc_stop();
        acquisition.aprs.listening = false;
    }
}
#endif
#if K10_HAS_GNSS
static struct gnss_receiver gnss;
static bool background_position;
#endif
#if K10_FEATURE_DOPPLER
static struct doppler_orbit orbit;
static bool satellite_valid, orbit_ready, look_valid;
static uint32_t last_doppler_ms;
#endif
#if K10_HAS_ADC
static uint32_t last_audio_ms;
#endif
#if K10_FEATURE_FT8
static uint16_t ft8_bin;
static uint32_t ft8_next_slot;
static bool capturing, capture_frame, ft8_finished;
/* 屏幕跨时隙保留两条正文。频率、时差与同步评分由完整译码回调提供。 */
static char ft8_text[2][sizeof(((struct ft8_rx_message *)0)->text)];
static unsigned ft8_count;

static bool ft8_service(void *context)
{
    /* 译码中及时解析串口并暂存按键，页面切换仍由外层主循环执行。 */
    (void)context;
#if K10_HAS_GNSS
    gnss_uart_poll(&gnss, hal_millis());
#endif
    return panel_keypad_sample_deferred();
}
#endif
#if K10_HAS_SPECTRUM
static bool spectrum_dirty;
static bool spectrum_dbm;
#if K10_FEATURE_BK_SPECTRUM
static bool spectrum_curve;
/* 原厂初始化数据为 -120，0x0800C55C 将用户调整限制在 -160 至 +60 dBm。 */
static int16_t spectrum_reference = -120;
static int stock_height(int dbm)
{
    return (int8_t)((dbm - spectrum_reference) / 2);
}

static void stock_marker(struct spectrum_scan *scan)
{
    /* 0x08012D2C 对已经量化的有符号字节找首个最高值，相等时取靠左频点。 */
    unsigned marker = 0;
    int highest = -160;
    for (unsigned bin = 0; bin < scan->bins; ++bin) {
        int height = stock_height(scan->dbm[bin]);
        if (height > highest) {
            marker = bin;
            highest = height;
        }
    }
    scan->marker = marker;
}
#endif

static uint32_t receiver_millis(void *context)
{
    (void)context;
    return hal_millis();
}
#endif

#if K10_FEATURE_BK_SPECTRUM
static uint8_t band_offset[BK4829_STOCK_BANDS];

static bool tune_bk(void *context, uint32_t hz)
{
    (void)context;
    return bk4829_tune_rx_hz(hz);
}

static bool sweep_bk(void *context, uint32_t hz)
{
    (void)context;
    return bk4829_sweep_rx_hz(hz);
}

static bool rssi_bk(void *context, uint8_t *strength)
{
    (void)context;
    if (!bk4829_read_strength(strength)) {
        return false;
    }
    if (spectrum_dbm) {
        unsigned band = bk4829_stock_band(bk4829_rx_hz());
        if (band >= BK4829_STOCK_BANDS) {
            return false;
        }
        int dbm = (int)*strength - band_offset[band];
        acquisition.spectrum.dbm[acquisition.spectrum.completed] = dbm;
        /* 原厂在第 1、6、11…126 点请求重绘，主循环合并尚未送屏的请求。 */
        if (!spectrum_curve && acquisition.spectrum.completed % 5u == 0)
            spectrum_dirty = true;
        int biased = dbm + RSSI_DBM_BIAS;
        *strength = (uint8_t)(biased < 0 ? 0 : biased > UINT8_MAX ? UINT8_MAX : biased);
    }
    return true;
}

static bool read_band_offsets(uint32_t start, uint32_t step, uint16_t bins)
{
    enum { STRIDE = 24 };
    uint8_t data[(BK4829_STOCK_BANDS - 1) * STRIDE + 2];
    if (spi_nor_capacity_bytes() < 0x20100u) {
        return false;
    }
    for (unsigned i = 0; i < bins; ++i) {
        if (bk4829_stock_band(start + i * step) >= BK4829_STOCK_BANDS) {
            return false;
        }
    }
    /* 原厂 NOR 从 0x20010 起，每 24 B 一组校准。进页时一次读出七段零点。 */
    if (!spi_nor_read(0x20010u, data, sizeof(data))) {
        return false;
    }
    for (unsigned i = 0; i < BK4829_STOCK_BANDS; ++i) {
        unsigned offset = data[i * STRIDE];
        if (data[i * STRIDE + 1] || offset < 128 || offset > 224) {
            return false;
        }
        band_offset[i] = (uint8_t)offset;
    }
    return true;
}
#endif

#if K10_FEATURE_SI4732
static bool tune_fm(void *context, uint32_t hz)
{
    (void)context;
    bool ok = si4732_fm_tune((uint16_t)(hz / 10000u));
    if (ok)
        fm_hz = hz;
    return ok;
}

static bool rssi_fm(void *context, uint8_t *strength)
{
    (void)context;
    return si4732_fm_rssi(strength);
}
#endif

static bool spectrum_mode(void)
{
    return (K10_FEATURE_BK_SPECTRUM && mode == RECEIVE_SPECTRUM) ||
           (K10_FEATURE_SI4732 && mode == RECEIVE_FM);
}

#if K10_HAS_SPECTRUM
static bool pause_spectrum(void)
{
    spectrum_dirty = true;
    /* 频率读回失败时，仍应尝试恢复独立的带宽寄存器。 */
    bool tuned = spectrum_stop(&acquisition.spectrum) == SPECTRUM_IDLE;
    bool bandwidth = !K10_FEATURE_BK_SPECTRUM || mode != RECEIVE_SPECTRUM || bk4829_end_sweep();
    if (!tuned || !bandwidth) {
        status_text = "RESTORE FAILED";
        return false;
    }
    status_text = NULL;
    return true;
}
#endif

static bool stop_for(enum receive_mode next)
{
    bool restored = true;
    (void)next;
    if (mode == RECEIVE_CPS)
        cps_usb_close();
#if K10_FEATURE_APRS
    if (mode == RECEIVE_APRS)
        aprs_page_close(&acquisition.aprs);
    receiver_background_audio_stop();
    if (next != RECEIVE_IDLE && next != RECEIVE_APRS)
        aprs_workspace = false;
#endif
#if K10_HAS_SPECTRUM
    if (spectrum_mode())
        restored = pause_spectrum();
    else if (K10_FEATURE_BK_SPECTRUM)
        restored = bk4829_end_sweep();
#endif
#if K10_HAS_ADC
    rx_adc_stop();
#endif
#if K10_HAS_GNSS
    if (!background_position) {
        gnss_uart_stop();
        memset(&gnss, 0, sizeof gnss);
    }
#endif
#if K10_FEATURE_FT8
    capturing = false;
#endif
#if K10_HAS_FM_RADIO
    if (mode == RECEIVE_FM_RADIO && !fm_radio_close(&acquisition.fm_radio))
        restored = false;
#endif
#if K10_FEATURE_SI4732
    if (mode == RECEIVE_BROADCAST && !broadcast_close())
        restored = false;
    if (mode == RECEIVE_FM && !si4732_power_down())
        restored = false;
#endif
    bk4829_rx_off();
    mode = RECEIVE_IDLE;
    status_text = NULL;
    return restored;
}

bool receiver_stop(void)
{
    return stop_for(RECEIVE_IDLE);
}

#if K10_HAS_SPECTRUM
static enum receiver_result begin_spectrum(enum receive_mode cmd, uint32_t start, uint32_t step)
{
    bool fm = K10_FEATURE_SI4732 && (!K10_FEATURE_BK_SPECTRUM || cmd == RECEIVE_FM);
    uint16_t bins = fm ? FM_SCAN_BINS : SPECTRUM_MAX_BINS;
    uint32_t resolution = fm ? 10000u : 10u;
    if (!step || step > (UINT32_MAX - start) / (bins - 1u) ||
        start % resolution || step % resolution) {
        return RECEIVER_BAD_ARGUMENT;
    }
    uint32_t end = start + (bins - 1u) * step;
    uint32_t hold = 0;
    struct spectrum_scan *scan = &acquisition.spectrum;
    struct spectrum_radio radio = {.millis = receiver_millis};
#if K10_FEATURE_SI4732
    if (fm) {
        hold = fm_hz;
        radio.tune_rx_hz = tune_fm;
        radio.read_rssi = rssi_fm;
        if (start < 64000000u || end > 108000000u) {
            return RECEIVER_BAD_ARGUMENT;
        }
    }
#endif
#if K10_FEATURE_BK_SPECTRUM
    if (!fm) {
        if (!bk4829_frequency_supported(start) || !bk4829_frequency_supported(end) ||
            (start <= 630000000u && end >= 840000000u)) {
            return RECEIVER_BAD_ARGUMENT;
        }
        hold = bk4829_rx_hz();
        radio.tune_rx_hz = tune_bk;
        radio.read_rssi = rssi_bk;
        radio.tune_point_hz = sweep_bk;
    }
#endif
    if (mode == cmd)
        hold = scan->restore_hz;
    if (!stop_for(cmd)) {
        return RECEIVER_IO_ERROR;
    }
#if K10_FEATURE_SI4732
    if (fm && !si4732_init())
        return RECEIVER_NO_SI4732;
#endif
    if (!hold) {
        hold = start;
    }
    if (K10_FEATURE_BK_SPECTRUM && !fm && !bk4829_probe())
        return RECEIVER_IO_ERROR;
    scan->status = SPECTRUM_IDLE;
    scan->restore_pending = false;
    if (!radio.tune_rx_hz(NULL, hold) || (K10_FEATURE_BK_SPECTRUM && !fm && !bk4829_begin_sweep()) ||
        !spectrum_begin(scan, radio, start, step, bins, fm ? 18 : 6, hold)) {
#if K10_FEATURE_SI4732
        if (fm)
            (void)si4732_power_down();
#endif
        if (K10_FEATURE_BK_SPECTRUM && !fm) {
            bk4829_end_sweep();
            bk4829_rx_off();
        }
        return RECEIVER_IO_ERROR;
    }
    mode = cmd;
#if K10_FEATURE_BK_SPECTRUM
    spectrum_dbm = !fm && read_band_offsets(start, step, bins);
    if (spectrum_dbm && !spectrum_curve)
        scan->marker = 0;
#endif
    spectrum_dirty = true;
    return RECEIVER_OK;
}
#endif

#if K10_FEATURE_CW
static void on_cw(void *context, char c)
{
    (void)context;
    if (acquisition.cw.length == sizeof(acquisition.cw.text) - 1) {
        memmove(acquisition.cw.text, acquisition.cw.text + LCD_TEXT_WIDTH, acquisition.cw.length - LCD_TEXT_WIDTH);
        acquisition.cw.length -= LCD_TEXT_WIDTH;
    }
    acquisition.cw.text[acquisition.cw.length++] = c;
    acquisition.cw.text[acquisition.cw.length] = '\0';
}
#endif

#if K10_FEATURE_FT8
static void on_ft8(void *context, const struct ft8_rx_message *message)
{
    (void)context;
    if (ft8_count < sizeof ft8_text / sizeof ft8_text[0]) {
        memcpy(ft8_text[ft8_count++], message->text, sizeof message->text);
    }
}
#endif

#if K10_FEATURE_DOPPLER
bool receiver_set_tle(const char *line1, const char *line2)
{
    struct doppler_satellite elements;
    if (!doppler_read_tle(line1, line2, &elements))
        return false;
    /* 可解析但无法传播的元素仍显示 CHECK TLE。校验失败的输入则完整保留旧星历。 */
    orbit_ready = doppler_prepare_orbit(&elements, &orbit);
    if (mode == RECEIVE_DOPPLER) {
        acquisition.tracking.observe = false;
        look_valid = false;
        last_doppler_ms = hal_millis() - 1000u;
    }
    satellite_valid = true;
    return true;
}
#endif

enum receiver_result receiver_start(enum receive_mode cmd, uint32_t arg0, uint32_t arg1, uint32_t now)
{
    /* 裁掉的菜单编号仍是保留值。先校验请求，再停止当前正在使用的接收机。 */
    (void)arg0;
    (void)arg1;
    (void)now;
    switch (cmd) {
#if K10_FEATURE_APRS
    case RECEIVE_APRS:
        if (!bk4829_frequency_supported(arg0) || (arg1 != 1 && arg1 != 2))
            return RECEIVER_BAD_ARGUMENT;
        if (!receiver_stop())
            return RECEIVER_IO_ERROR;
        acquire_aprs_workspace();
        if (!aprs_page_open(&acquisition.aprs, arg1 == 1, now))
            return RECEIVER_IO_ERROR;
        (void)gnss_uart_start(now);
        mode = RECEIVE_APRS;
        return RECEIVER_OK;
#endif
#if K10_HAS_FM_RADIO
    case RECEIVE_FM_RADIO:
        if (!stop_for(cmd))
            return RECEIVER_IO_ERROR;
        if (!fm_radio_open(&acquisition.fm_radio)) {
            (void)fm_radio_close(&acquisition.fm_radio);
#if K10_FEATURE_SI4732 && !K10_FEATURE_BK1080
            return RECEIVER_NO_SI4732;
#else
            return RECEIVER_IO_ERROR;
#endif
        }
        mode = RECEIVE_FM_RADIO;
        return RECEIVER_OK;
#endif
    case RECEIVE_CPS:
        if (!settings_flush() || !stop_for(cmd) || !cps_usb_open((uint8_t *)acquisition.cps))
            return RECEIVER_IO_ERROR;
        status_text = NULL;
        mode = RECEIVE_CPS;
        return RECEIVER_OK;
#if K10_HAS_SPECTRUM
#if K10_FEATURE_BK_SPECTRUM
    case RECEIVE_SPECTRUM:
#endif
#if K10_FEATURE_SI4732
    case RECEIVE_FM:
#endif
        return begin_spectrum(cmd, arg0, arg1);
#endif
#if K10_FEATURE_DOPPLER
    case RECEIVE_DOPPLER:
        if (arg1 > 1)
            return RECEIVER_BAD_ARGUMENT;
        break;
#endif
#if K10_FEATURE_CW
    case RECEIVE_CW: {
        unsigned pitch = arg1 & 0xffffu, wpm = arg1 >> 16;
        if (pitch < 350 || pitch > 1100 || wpm < 8 || wpm > 35)
            return RECEIVER_BAD_ARGUMENT;
        break;
    }
#endif
#if K10_FEATURE_FT8
    case RECEIVE_FT8:
        if (arg1 < FT8_RX_MIN_FIRST_BIN || arg1 > FT8_RX_MAX_FIRST_BIN)
            return RECEIVER_BAD_ARGUMENT;
        break;
#endif
    default:
        return RECEIVER_BAD_ARGUMENT;
    }
#if K10_HAS_ADC || K10_FEATURE_DOPPLER
    if (!bk4829_frequency_supported(arg0))
        return RECEIVER_BAD_ARGUMENT;
    if (!stop_for(cmd) || !bk4829_probe()) {
        return RECEIVER_IO_ERROR;
    }
    bool audio = cmd != RECEIVE_DOPPLER;
    bk4829_set_audio(audio || arg1 == 1 ? BK4829_AUDIO_USB : BK4829_AUDIO_FM);
    if (!bk4829_tune_rx_hz(arg0) || (K10_HAS_GNSS && cmd != RECEIVE_CW && !gnss_uart_start(now))) {
        receiver_stop();
        return RECEIVER_IO_ERROR;
    }
    nominal_hz = arg0;
#if K10_FEATURE_DOPPLER
    if (cmd == RECEIVE_DOPPLER) {
        look_valid = false;
        acquisition.tracking.observe = false;
        last_doppler_ms = now - 1000u;
    }
#endif
#if K10_FEATURE_CW
    if (cmd == RECEIVE_CW) {
        acquisition.cw.length = 0;
        acquisition.cw.text[0] = '\0';
        acquisition.cw.pitch = (uint16_t)arg1;
        acquisition.cw.wpm = (uint8_t)(arg1 >> 16);
        if (!cw_start(&acquisition.cw.decoder, acquisition.cw.pitch, acquisition.cw.wpm, on_cw, NULL) || !rx_adc_start()) {
            receiver_stop();
            return RECEIVER_IO_ERROR;
        }
        last_audio_ms = now;
    }
#endif
#if K10_FEATURE_FT8
    if (cmd == RECEIVE_FT8) {
        ft8_bin = (uint16_t)arg1;
        ft8_next_slot = 0;
        ft8_count = 0;
        ft8_finished = false;
    }
#endif
    mode = cmd;
    return RECEIVER_OK;
#endif
}

#if K10_FEATURE_DOPPLER
static void doppler_poll(uint32_t now)
{
    /* 装载 TLE 时已准备轨道系数。此处把传播与地面观测分两次轮询，
     * 让主循环在两步之间处理键盘、PC13 和串口；两步共用同一定位时刻。 */
    if (!acquisition.tracking.observe) {
        if (now - last_doppler_ms < 1000u)
            return;
        last_doppler_ms = now;
        if (orbit_ready && gnss_snapshot(&gnss, now, &acquisition.tracking.fix) &&
            doppler_propagate(&orbit, &acquisition.tracking.fix, &acquisition.tracking.state)) {
            acquisition.tracking.fix_received_at = gnss.fix_ms;
            acquisition.tracking.observe = true;
            return;
        }
        look_valid = false;
    } else {
        acquisition.tracking.observe = false;
        look_valid = gnss.valid && now - acquisition.tracking.fix_received_at <= GNSS_FIX_MAX_AGE_MS &&
            doppler_observe(&acquisition.tracking.state, &acquisition.tracking.fix, nominal_hz,
                            &acquisition.tracking.look);
    }
    uint32_t wanted_hz = nominal_hz;
    /* 目标在地平线以上且星历有效才跟踪。失锁或星历过期时回到标称频率。 */
    if (look_valid && acquisition.tracking.look.elevation_deg > 0 && acquisition.tracking.look.element_age_days > -1 &&
        acquisition.tracking.look.element_age_days < 14 && bk4829_frequency_supported(acquisition.tracking.look.receive_hz)) {
        wanted_hz = acquisition.tracking.look.receive_hz;
    }
    if ((wanted_hz + 5u) / 10u * 10u == bk4829_rx_hz()) {
        return;
    }
    status_text = bk4829_tune_rx_hz(wanted_hz) ? NULL : "BK4829 TUNE ERROR";
}
#endif

#if K10_HAS_ADC
static void audio_poll(uint32_t now)
{
#if K10_FEATURE_FT8
    if (mode == RECEIVE_FT8 && !capturing) {
        struct gnss_fix fix;
        if (!gnss_snapshot(&gnss, now, &fix)) {
            return;
        }
        /* 锁定 15 秒 UTC 时隙，仅在开头 0.4 秒内启动，避免重复或截断采集。 */
        uint32_t slot = (uint32_t)(fix.utc_s / 15);
        double phase = fix.utc_s - (double)slot * 15;
        if (slot < ft8_next_slot) {
            return;
        }
        ft8_next_slot = slot + 1u;
        if (phase > 0.4) {
            return;
        }
        if (!ft8_rx_begin(&acquisition.ft8, ft8_bin) || !rx_adc_start()) {
            status_text = "ADC START FAILED";
            return;
        }
        last_audio_ms = now;
        status_text = NULL;
        capturing = true;
        capture_frame = true;
    }
#endif
    if (K10_FEATURE_CW && mode == RECEIVE_CW && status_text) {
        return;
    }
    int16_t pcm[RX_PCM_BLOCK];
    int result = rx_adc_take(pcm);
    if (result < 0 || (result == 0 && now - last_audio_ms > 100u)) {
        rx_adc_stop();
#if K10_FEATURE_FT8
        capturing = false;
#endif
        status_text = result < 0 ? "ADC DMA OVERRUN" : "ADC NO SAMPLES";
        return;
    }
    if (result == 0) {
        return;
    }
    last_audio_ms = now;
#if K10_FEATURE_CW
    if (mode == RECEIVE_CW) {
        cw_feed(&acquisition.cw.decoder, pcm, RX_PCM_BLOCK);
        return;
    }
#endif
#if K10_FEATURE_FT8
    (void)ft8_rx_feed(&acquisition.ft8, pcm, RX_PCM_BLOCK);
    if (acquisition.ft8.total == FT8_RX_SLOT_SAMPLES) {
        rx_adc_stop();
        ft8_count = 0;
        /* 面板计数由 on_ft8 在写入两条显示槽时维护。译码器可能得到更多不同报文。 */
        bool complete = ft8_rx_decode_serviced(&acquisition.ft8, on_ft8, NULL,
                                               ft8_service, NULL, NULL);
        capturing = false;
        ft8_finished = complete;
        if (!complete)
            status_text = "FT8 DECODE PAUSED";
    }
#endif
}
#endif

bool receiver_background_position(bool on, uint32_t now)
{
#if K10_HAS_GNSS
    if (on && !gnss_uart_start(now))
        return false;
    background_position = on;
    if (!on && mode != RECEIVE_DOPPLER && mode != RECEIVE_FT8 && mode != RECEIVE_APRS) {
        gnss_uart_stop();
        memset(&gnss, 0, sizeof gnss);
    }
    return true;
#else
    (void)now;
    return !on;
#endif
}

void receiver_background_poll(uint32_t now)
{
#if K10_FEATURE_APRS
    /* 原厂普通接收 IRQ 0x080082BC 在裸载波时按每信道开关启动 ADC。 */
    if (mode == RECEIVE_IDLE && bk4829_aprs_carrier()) {
        acquire_aprs_workspace();
        if (acquisition.aprs.listening)
            aprs_audio_poll(&acquisition.aprs, now);
        else
            (void)aprs_audio_start(&acquisition.aprs, now);
    } else {
        receiver_background_audio_stop();
    }
#endif
#if K10_HAS_GNSS
    if (background_position)
        gnss_uart_poll(&gnss, now);
#else
    (void)now;
#endif
}

#if K10_FEATURE_APRS
void receiver_aprs_compose(const char *preset, uint32_t now)
{
    if (mode != RECEIVE_APRS) return;
    aprs_page_key(&acquisition.aprs,2,now);
    if (preset) {
        /* 机身预制正文限 48 B，含终止符的副本归本次草稿所有。 */
        size_t n = 0;
        while (n < 48 && preset[n]) ++n;
        memcpy(acquisition.aprs.message,preset,n);
        acquisition.aprs.message[n] = 0;
    }
}

bool receiver_aprs_prepare_beacon(uint32_t now)
{
    if (mode != RECEIVE_IDLE)
        return false;
    receiver_background_audio_stop();
    acquire_aprs_workspace();
    return aprs_prepare_frame(&acquisition.aprs, &gnss, now, true, true);
}

void receiver_aprs_begin_prepared(uint32_t now)
{
    aprs_begin_prepared(&acquisition.aprs, now);
}

bool receiver_aprs_reply_due(uint32_t now)
{
    return mode == RECEIVE_IDLE && aprs_workspace && aprs_reply_due(&acquisition.aprs, now);
}

bool receiver_aprs_prepare_reply(uint32_t now)
{
    receiver_background_audio_stop();
    return aprs_prepare_reply(&acquisition.aprs, now);
}

void receiver_aprs_finished(uint32_t now, bool completed)
{
    if ((mode == RECEIVE_IDLE || mode == RECEIVE_APRS) && aprs_workspace)
        aprs_reply_finished(&acquisition.aprs, now, completed);
}

bool receiver_aprs_cancel_reply(void)
{
    if (!aprs_workspace || !acquisition.aprs.reply.stage)
        return false;
    acquisition.aprs.reply.stage = 0;
    return true;
}
#endif

void receiver_poll(uint32_t now)
{
    (void)now;
    if (mode == RECEIVE_CPS) {
        cps_usb_poll();
        return;
    }
#if K10_HAS_GNSS
    gnss_uart_poll(&gnss, now);
#endif
    switch (mode) {
#if K10_FEATURE_APRS
    case RECEIVE_APRS:
        aprs_page_poll(&acquisition.aprs, &gnss, now);
        break;
#endif
#if K10_HAS_FM_RADIO
    case RECEIVE_FM_RADIO:
        fm_radio_poll(&acquisition.fm_radio, now);
        break;
#endif
#if K10_FEATURE_SI4732
    case RECEIVE_BROADCAST:
        broadcast_poll();
        break;
#endif
#if K10_HAS_SPECTRUM
    case RECEIVE_SPECTRUM:
    case RECEIVE_FM: {
        enum spectrum_status previous = acquisition.spectrum.status;
        enum spectrum_status result = spectrum_step(&acquisition.spectrum, now);
        if (result == SPECTRUM_COMPLETE) {
            spectrum_dirty = true;
#if K10_FEATURE_BK_SPECTRUM
            if (mode == RECEIVE_SPECTRUM && spectrum_dbm && !spectrum_curve)
                stock_marker(&acquisition.spectrum);
#endif
            spectrum_repeat(&acquisition.spectrum);
        } else if (result != previous && (result == SPECTRUM_RESTORE_ERROR || result == SPECTRUM_IO_ERROR)) {
            spectrum_dirty = true;
            status_text = result == SPECTRUM_RESTORE_ERROR ? "RESTORE FAILED" : "RECEIVER ERROR";
        }
        break;
    }
#endif
#if K10_FEATURE_DOPPLER
    case RECEIVE_DOPPLER:
        doppler_poll(now);
        break;
#endif
#if K10_HAS_ADC
    case RECEIVE_CW:
    case RECEIVE_FT8:
        audio_poll(now);
        break;
#endif
    default:
        break;
    }
}

bool receiver_active(void)
{
    return mode != RECEIVE_IDLE;
}

#if K10_HAS_FM_RADIO
bool receiver_cancel_fm_scan(void)
{
    return mode == RECEIVE_FM_RADIO && fm_radio_cancel_scan(&acquisition.fm_radio);
}
#endif

#if K10_HAS_FM_RADIO
bool receiver_fm_ignores_ptt(void)
{
    return mode == RECEIVE_FM_RADIO && !acquisition.fm_radio.watch;
}
#endif

enum receive_mode receiver_current(void)
{
    return mode;
}

uint32_t receiver_refresh_period(void)
{
    return spectrum_mode() ? 100u : 250u;
}

bool receiver_refresh_needed(void)
{
#if K10_FEATURE_APRS
    if (mode == RECEIVE_APRS) {
        bool dirty = acquisition.aprs.dirty;
        acquisition.aprs.dirty = false;
        return dirty || aprs_review_scrolls(&acquisition.aprs);
    }
#endif
#if K10_FEATURE_FT8
    /* 采集开头显示一次，随后将时间留给 DMA 半块处理。 */
    if (mode == RECEIVE_FT8 && capturing)
        return capture_frame;
#endif
#if K10_HAS_SPECTRUM
    if (spectrum_mode()) {
        bool dirty = spectrum_dirty;
        spectrum_dirty = false;
        return dirty;
    }
#endif
    return true;
}

#if K10_HAS_SPECTRUM
static void spectrum_key(uint8_t key)
{
    struct spectrum_scan *scan = &acquisition.spectrum;
    if (key == 17) {
        bool running = scan->status == SPECTRUM_RUNNING;
        if (!pause_spectrum() || running) {
            return;
        }
        if (K10_FEATURE_BK_SPECTRUM && mode == RECEIVE_SPECTRUM && !bk4829_begin_sweep()) {
            status_text = "RX FILTER ERROR";
            return;
        }
        spectrum_repeat(scan);
    } else if (scan->status == SPECTRUM_IDLE) {
        int marker = scan->marker + (key == 12 ? 1 : -1);
        if (marker >= 0 && marker < scan->bins) {
            scan->marker = (uint16_t)marker;
            spectrum_dirty = true;
        }
    } else {
        uint32_t range_step = (scan->bins / 2u) * scan->step_hz;
        if ((key == 12 && range_step > UINT32_MAX - scan->start_hz) ||
            (key == 13 && range_step >= scan->start_hz)) {
            return;
        }
        uint32_t start = key == 12 ? scan->start_hz + range_step : scan->start_hz - range_step;
        enum receive_mode previous = mode;
        if (begin_spectrum(previous, start, scan->step_hz) == RECEIVER_IO_ERROR) {
            /* 平移会先停旧扫描。新调谐失败时保留旧频谱页，允许 MENU 重试或 EXIT 恢复。 */
            mode = previous;
            status_text = "RECEIVER ERROR";
            spectrum_dirty = true;
        }
    }
}
#endif

#if K10_FEATURE_SI4732
static void reopen_radio(void)
{
    if (receiver_start(RECEIVE_FM_RADIO, 0, 0, hal_millis()) != RECEIVER_OK) {
        memset(&acquisition.fm_radio, 0, sizeof acquisition.fm_radio);
        mode = RECEIVE_FM_RADIO;
    }
}
#endif

void receiver_key(uint8_t key)
{
#if K10_FEATURE_BK_SPECTRUM
    if (mode == RECEIVE_SPECTRUM && spectrum_dbm) {
        if (!key) {
            spectrum_curve = !spectrum_curve;
            if (!spectrum_curve && acquisition.spectrum.frame_ready && acquisition.spectrum.status == SPECTRUM_RUNNING)
                stock_marker(&acquisition.spectrum);
            spectrum_dirty = true;
            return;
        }
        if (!spectrum_curve && (key == 2 || key == 8)) {
            if (key == 2 && spectrum_reference < 60)
                ++spectrum_reference;
            if (key == 8 && spectrum_reference > -160)
                --spectrum_reference;
            if (acquisition.spectrum.frame_ready && acquisition.spectrum.status == SPECTRUM_RUNNING)
                stock_marker(&acquisition.spectrum);
            spectrum_dirty = true;
            return;
        }
    }
#endif
    if (mode == RECEIVE_CPS) {
        if (key == 1 || key == 2)
            status_text = cps_usb_select_bluetooth(key == 2) ? NULL : "BLUETOOTH OFF / BUSY";
        return;
    }
#if K10_FEATURE_APRS
    if (mode == RECEIVE_APRS) {
        aprs_page_key(&acquisition.aprs, key, hal_millis());
        return;
    }
#endif
#if K10_HAS_FM_RADIO
    if (mode == RECEIVE_FM_RADIO) {
#if K10_FEATURE_SI4732
        if (key == 8u && fm_radio_si_controls_ready(&acquisition.fm_radio)) {
            if (begin_spectrum(RECEIVE_FM, 87500000u, 200000u) != RECEIVER_OK)
                reopen_radio();
            return;
        }
#endif
        fm_radio_key(&acquisition.fm_radio, key);
        return;
    }
#endif
#if K10_FEATURE_SI4732
    if (mode == RECEIVE_FM && key == 1u) {
        reopen_radio();
        return;
    }
    if (mode == RECEIVE_BROADCAST) {
        if (key == 1u && !broadcast_editing()) {
            if (begin_spectrum(RECEIVE_FM, 87500000u, 200000u) != RECEIVER_OK) {
                /* 切换失败时保留可操作页面，用户可以重选波段或退出。 */
                mode = RECEIVE_BROADCAST;
                broadcast_fm_failed();
            }
        } else {
            broadcast_key(key, false);
        }
        return;
    }
    if (mode == RECEIVE_FM && key >= 2u && key <= 6u) {
        if (pause_spectrum()) {
            mode = RECEIVE_BROADCAST;
            broadcast_select(key);
        }
        return;
    }
#endif
    if (key != 12 && key != 13 && key != 17)
        return;
#if K10_HAS_SPECTRUM
    if (spectrum_mode()) {
        spectrum_key(key);
        return;
    }
#endif
#if K10_FEATURE_FT8
    if (mode == RECEIVE_FT8 && key != 17 && !capturing) {
        int bin = ft8_bin + (key == 12 ? 8 : -8);
        if (bin >= FT8_RX_MIN_FIRST_BIN && bin <= FT8_RX_MAX_FIRST_BIN) {
            ft8_bin = (uint16_t)bin;
            ft8_count = 0;
            ft8_finished = false;
            status_text = NULL;
        }
    }
#endif
}

#if K10_HAS_SPECTRUM || K10_FEATURE_CW || K10_HAS_GNSS
static char *literal(char *out, const char *text)
{
    while (*text) {
        *out++ = *text++;
    }
    *out = '\0';
    return out;
}
#endif

#if K10_HAS_GNSS
static void draw_coordinate(uint8_t *fb, unsigned page, const char *label, double degrees)
{
    char line[22];
    char *out = literal(line, label);
    *out++ = degrees < 0 ? '-' : '+';
    if (degrees < 0)
        degrees = -degrees;
    uint32_t scaled = (uint32_t)(degrees * 10000.0 + 0.5);
    out = format_number(out, scaled / 10000u, 1);
    *out++ = '.';
    format_number(out, scaled % 10000u, 4);
    frontpanel_draw_text(fb, page, line, false);
}

static void draw_fix(uint8_t *fb, const struct gnss_fix *fix)
{
    char line[22];
    if (gnss.dimension >= 2)
        frontpanel_draw_text_at(fb, 2, 0, gnss.dimension == 2 ? "2D" : "3D", false);
    if (fix->has_speed) {
        literal(format_number(line, fix->speed_knots, 1), "KT");
        frontpanel_draw_text_at(fb, 2, 24, line, false);
    }
    if (fix->has_course) {
        literal(format_number(line, fix->course_deg, 1), "DEG");
        frontpanel_draw_text_at(fb, 2, 78, line, false);
    }
    draw_coordinate(fb, 5, "LAT ", fix->latitude_deg);
    draw_coordinate(fb, 6, "LON ", fix->longitude_deg);
}

enum position_status receiver_draw_position(uint8_t *fb, uint32_t now)
{
    /* 附件页直接读取后台快照，不改变 GPS 电源或普通信道调谐。 */
    struct gnss_fix fix;
    if (!background_position)
        return POSITION_OFF;
    if (!gnss_snapshot(&gnss, now, &fix))
        return POSITION_WAIT;
    draw_fix(fb, &fix);
    return POSITION_FIX;
}
#endif

#if K10_HAS_ADC
static void split_text(uint8_t *framebuffer, unsigned page, const char *text)
{
    char line[LCD_TEXT_WIDTH + 1] = {0};
    unsigned copy = 0;
    for (unsigned i = 0; i < LCD_TEXT_WIDTH && text[i]; ++i) {
        line[copy++] = text[i];
    }
    frontpanel_draw_text(framebuffer, page, line, false);
}
#endif

#if K10_HAS_SPECTRUM
#if K10_FEATURE_BK_SPECTRUM
static void stock_frequency(uint8_t *fb, unsigned page, unsigned x, char tag, uint32_t hz)
{
    char line[16] = {tag, ':'};
    char *end = format_frequency(line+2,hz);
    end[-1] = 0; /* 原厂 C、M 频率均显示四位 MHz 小数。 */
    display_small_ascii(fb,page,x,line,false);
}

static char *signed_dbm(char *p, int dbm)
{
    if (dbm < 0) {
        *p++ = '-';
        dbm = -dbm;
    }
    return literal(format_number(p,(unsigned)dbm,1),"dbm");
}

static void draw_stock_spectrum(const struct spectrum_scan *scan, uint8_t *fb)
{
    char line[18];
    unsigned marker = scan->marker;
    if (status_text || scan->status == SPECTRUM_IDLE)
        frontpanel_draw_text_at(fb,0,0,status_text ? status_text : "HOLD",false);
    stock_frequency(fb,1,0,'C',scan->start_hz + scan->step_hz * (scan->bins / 2u));
    strcpy(line,"R:");
    signed_dbm(line+2,spectrum_reference);
    display_small_ascii(fb,1,64,line,true);
    strcpy(line,"S:");
    /* 以 128 个步进计算扫宽，避免 128 * step 的中间乘法溢出。 */
    uint32_t span_khz = scan->step_hz / 1000u * scan->bins + scan->step_hz % 1000u * scan->bins / 1000u;
    literal(format_number(line+2,span_khz,1),"KHz");
    display_small_ascii(fb,2,0,line,false);
    stock_frequency(fb,2,64,'M',scan->start_hz + scan->step_hz * marker);
    unsigned valid = scan->frame_ready ? scan->bins : scan->completed;
    for (unsigned x = 0; x < valid; ++x) {
        /* 原厂先有符号除 2 向零取整，再以有符号字节送入柱状图。 */
        spectrum_stock_column(fb,x,stock_height(scan->dbm[x]));
    }
    if (scan->status == SPECTRUM_RUNNING) {
        for (unsigned i = scan->completed; i < scan->completed + 3u && i < scan->bins; ++i)
            fb[3u * 128u + i] = 0x3c;
    }
    if (marker < valid) {
        static const uint8_t cursor[] = {0x08,0x1c,0x3e,0x3e,0x1c,0x08};
        for (unsigned i = 0; i < sizeof cursor; ++i) {
            unsigned x = marker + i - 3u;
            if (x < scan->bins)
                fb[3u * 128u + x] = cursor[i];
        }
        int delta = stock_height(scan->dbm[marker]);
        signed_dbm(line,spectrum_reference + delta*2);
        display_small_ascii(fb,3,marker <= 83u ? marker+3u : marker-46u,line,false);
    }
}
#endif
static void draw_spectrum(uint8_t *fb)
{
    const struct spectrum_scan *scan = &acquisition.spectrum;
#if K10_FEATURE_BK_SPECTRUM
    if (mode == RECEIVE_SPECTRUM && spectrum_dbm && !spectrum_curve) {
        draw_stock_spectrum(scan,fb);
        return;
    }
#endif
    uint16_t marker = scan->marker;
    uint32_t marked_hz = scan->start_hz + scan->step_hz * marker;
    char line[22];
    frontpanel_draw_text_at(fb, 0, 0, mode == RECEIVE_FM ? "FM" : "RF", false);
    format_frequency(line, marked_hz);
    frontpanel_draw_text_at(fb, 0, 24, line, false);
    const char *label = status_text ? " ERR" : scan->status == SPECTRUM_IDLE ? "HOLD" :
                        scan->frame_ready ? "LIVE" : "SCAN";
    frontpanel_draw_text_at(fb, 0, 104, label, true);
    if (status_text) {
        frontpanel_draw_text(fb, 1, status_text, false);
    } else {
        uint32_t unit = scan->step_hz >= 1000000u ? 1000000u : 1000u;
        uint32_t fraction = (scan->step_hz % unit) / (unit / 1000u);
        char *end = format_number(line, scan->step_hz / unit, 1);
        if (fraction) {
            *end++ = '.';
            end = format_number(end, fraction, 3);
            while (end[-1] == '0') {
                --end;
            }
        }
        literal(end, unit == 1000u ? "K" : "M");
        frontpanel_draw_text_at(fb, 1, 0, line, false);
        if (mode == RECEIVE_FM)
            strcpy(line, "1 RADIO 2-6");
        else
            literal(format_number(line, scan->bins, 1), "PT");
        frontpanel_draw_text_at(fb, 1, mode == RECEIVE_FM ? 33 : 50, line, false);
        if (scan->frame_ready) {
            int level = (int)scan->strength[marker] - (spectrum_dbm ? RSSI_DBM_BIAS : scan->noise);
            line[0] = level < 0 ? '-' : '+';
            literal(format_number(line + 1, (uint32_t)(level < 0 ? -level : level), 1), spectrum_dbm ? "DBM" : "REL");
            frontpanel_draw_text_at(fb, 1, 128u - 6u * (unsigned)strlen(line), line, false);
        }
    }
    spectrum_draw(scan, fb, marker);
    format_frequency(line, scan->start_hz);
    frontpanel_draw_text_at(fb, 7, 0, line, false);
    format_frequency(line, scan->start_hz + scan->step_hz * (scan->bins - 1u));
    frontpanel_draw_text_at(fb, 7, 128u - 6u * (unsigned)strlen(line), line, false);
}
#endif

bool receiver_draw(uint8_t *fb, uint32_t now)
{
    (void)now;
    if (!mode)
        return false;
    memset(fb, 0, 1024);
#if K10_FEATURE_APRS
    if (mode == RECEIVE_APRS) {
        aprs_page_draw(&acquisition.aprs, fb);
        return true;
    }
#endif
    if (mode == RECEIVE_CPS) {
        frontpanel_draw_text(fb, 0, "PC PROGRAMMING", true);
        enum cps_bluetooth_state state = cps_usb_bluetooth_state();
        static const char *const bt[] = {"", "WAITING FOR MODULE", "WAITING FOR PHONE", "BLUETOOTH LINKED"};
        const char *link = state == CPS_BT_OFF ? (cps_usb_configured() ? "USB CONNECTED" : "WAITING FOR PC")
                                              : bt[state];
        frontpanel_draw_text(fb, 2, "1 USB  2 BLUETOOTH", false);
        frontpanel_draw_text(fb, 4, link, false);
        if (status_text)
            frontpanel_draw_text(fb, 5, status_text, false);
        frontpanel_draw_text(fb, 7, "EXIT CLOSE", false);
        return true;
    }
#if K10_HAS_FM_RADIO
    if (mode == RECEIVE_FM_RADIO) {
        if (fm_radio_show_call(&acquisition.fm_radio))
            return false;
        fm_radio_draw(&acquisition.fm_radio, fb);
        return true;
    }
#endif
#if K10_FEATURE_SI4732
    if (mode == RECEIVE_BROADCAST) {
        broadcast_draw(fb, false, NULL);
        return true;
    }
#endif
#if K10_HAS_SPECTRUM
    if (spectrum_mode()) {
        draw_spectrum(fb);
        return true;
    }
#endif
#if K10_HAS_ADC || K10_FEATURE_DOPPLER
    char line[22];
    const char *title = K10_FEATURE_DOPPLER && mode == RECEIVE_DOPPLER ? "SAT RX DOPPLER" :
                        K10_FEATURE_CW && mode == RECEIVE_CW ? "CW DECODER" :
                        K10_FEATURE_FT8 ? "FT8 DECODER" : "";
    frontpanel_draw_text(fb, 0, title, true);
    uint32_t tuned = bk4829_rx_hz();
    strcpy(format_frequency(line, tuned ? tuned : nominal_hz), " MHZ");
    frontpanel_draw_text(fb, 7, line, false);
    if (status_text) {
        frontpanel_draw_text(fb, 1, status_text, false);
        return true;
    }
#endif
#if K10_FEATURE_DOPPLER
    if (mode == RECEIVE_DOPPLER) {
        struct gnss_fix fix;
        bool has_fix = gnss_snapshot(&gnss, now, &fix);
        const char *state = !has_fix ? "WAIT GPS FIX" : !satellite_valid ? "LOAD TLE" :
                            !look_valid ? "CHECK TLE" :
                            acquisition.tracking.look.element_age_days >= 14 || acquisition.tracking.look.element_age_days <= -1 ? "TLE TOO OLD" :
                            acquisition.tracking.look.elevation_deg <= 0 ? "BELOW HORIZON" : "TRACKING RX";
        frontpanel_draw_text(fb, 1, state, false);
        if (look_valid) {
            char *out = format_number(literal(line, "AZ "), (uint32_t)acquisition.tracking.look.azimuth_deg, 1);
            out = literal(out, " EL ");
            if (acquisition.tracking.look.elevation_deg < 0) {
                *out++ = '-';
            }
            format_number(out, (uint32_t)(acquisition.tracking.look.elevation_deg < 0 ? -acquisition.tracking.look.elevation_deg : acquisition.tracking.look.elevation_deg), 1);
            frontpanel_draw_text(fb, 3, line, false);
            uint32_t delta = (uint32_t)(acquisition.tracking.look.shift_hz < 0 ? -acquisition.tracking.look.shift_hz : acquisition.tracking.look.shift_hz);
            line[0] = acquisition.tracking.look.shift_hz < 0 ? '-' : '+';
            strcpy(format_number(line + 1, delta, 1), " HZ");
            frontpanel_draw_text(fb, 4, line, false);
        }
        if (has_fix)
            draw_fix(fb, &fix);
    }
#endif
#if K10_FEATURE_CW
    if (mode == RECEIVE_CW) {
        char *out = format_number(line, acquisition.cw.pitch, 1);
        out = format_number(literal(out, " HZ "), acquisition.cw.wpm, 1);
        strcpy(out, " WPM");
        frontpanel_draw_text(fb, 1, line, false);
        for (unsigned i = 0; i * LCD_TEXT_WIDTH < acquisition.cw.length; ++i) {
            split_text(fb, 3 + i, acquisition.cw.text + i * LCD_TEXT_WIDTH);
        }
    }
#endif
#if K10_FEATURE_FT8
    if (mode == RECEIVE_FT8) {
        capture_frame = false;
        struct gnss_fix fix;
        const char *state = capturing ? "RECEIVING SLOT" :
                            ft8_finished && !ft8_count ? "NO MESSAGE" :
                            gnss_snapshot(&gnss, now, &fix) ? "WAIT UTC SLOT" : "WAIT GPS TIME";
        frontpanel_draw_text(fb, 1, state, false);
        strcpy(format_number(line, ((uint32_t)ft8_bin * 25u) / 4u, 1), " HZ WINDOW");
        frontpanel_draw_text(fb, 2, line, false);
        for (unsigned i = 0; i < ft8_count; ++i) {
            split_text(fb, 3 + i * 2, ft8_text[i]);
            if (strlen(ft8_text[i]) > LCD_TEXT_WIDTH) {
                split_text(fb, 4 + i * 2, ft8_text[i] + LCD_TEXT_WIDTH);
            }
        }
    }
#endif
    return true;
}
