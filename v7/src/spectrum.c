#include "spectrum.h"

#include <string.h>

enum { PLOT_TOP = 16, PLOT_BOTTOM = 52, PLOT_END = 56, PEAK_HOLD_SWEEPS = 3 };

bool spectrum_begin(struct spectrum_scan *scan, struct spectrum_radio radio,
                    uint32_t start_hz, uint32_t step_hz, uint16_t bins, uint16_t settle_ms,
                    uint32_t restore_hz)
{
    if (scan->status == SPECTRUM_RUNNING || scan->restore_pending ||
        !start_hz || !step_hz || !restore_hz || bins < 2 || bins > SPECTRUM_MAX_BINS ||
        step_hz > (UINT32_MAX - start_hz) / (bins - 1u) ||
        !radio.tune_rx_hz || !radio.read_rssi) {
        return false;
    }
    memset(scan, 0, sizeof(*scan));
    scan->radio = radio;
    scan->start_hz = start_hz;
    scan->step_hz = step_hz;
    scan->bins = bins;
    scan->settle_ms = settle_ms;
    scan->restore_hz = restore_hz;
    scan->marker = bins / 2;
    scan->status = SPECTRUM_RUNNING;
    return true;
}

static enum spectrum_status finish(struct spectrum_scan *scan, enum spectrum_status status)
{
    scan->tuned = false;
    if (scan->restore_pending && scan->radio.tune_rx_hz(scan->radio.context, scan->restore_hz)) {
        scan->restore_pending = false;
    }
    scan->status = scan->restore_pending ? SPECTRUM_RESTORE_ERROR : status;
    return scan->status;
}

static enum spectrum_status tune_point(struct spectrum_scan *scan, uint32_t now_ms)
{
    const struct spectrum_radio *radio = &scan->radio;
    bool (*tune)(void *, uint32_t) = radio->tune_point_hz ? radio->tune_point_hz : radio->tune_rx_hz;
    /* 调谐即使返回失败也可能已改动射频寄存器，在调用驱动前记录恢复请求。 */
    scan->restore_pending = true;
    if (!tune(radio->context, scan->start_hz + scan->completed * scan->step_hz)) {
        return finish(scan, SPECTRUM_IO_ERROR);
    }
    scan->tuned_ms = radio->millis ? radio->millis(radio->context) : now_ms;
    scan->tuned = true;
    return scan->status;
}

static uint8_t noise_floor(const struct spectrum_scan *scan)
{
    /* 对整帧相对 RSSI 取下四分位数作噪声底，少量很强的窄带信号不会主导纵轴。 */
    uint8_t histogram[256] = {0};
    for (unsigned bin = 0; bin < scan->bins; ++bin) {
        ++histogram[scan->pending[bin]];
    }
    unsigned seen = 0;
    for (unsigned power = 0; power < 255; ++power) {
        seen += histogram[power];
        if (seen > scan->bins / 4u) {
            return (uint8_t)power;
        }
    }
    return 255;
}

static void publish(struct spectrum_scan *scan)
{
    uint8_t noise = noise_floor(scan);
    if (scan->frame_ready) {
        noise = (uint8_t)((3u * scan->noise + noise + 2u) / 4u);
    }
    uint8_t highest = 0;
    uint16_t marker = scan->marker;
    for (uint16_t bin = 0; bin < scan->bins; ++bin) {
        uint8_t sample = scan->pending[bin];
        uint8_t previous = scan->strength[bin];
        /* 上升立即跟踪，下降按 2:1 平滑；峰值另存并保持三个扫描周期。 */
        scan->strength[bin] = !scan->frame_ready || sample >= previous ? sample :
                              (uint8_t)((2u * previous + sample) / 3u);
        if (sample >= scan->peak[bin]) {
            scan->peak[bin] = sample;
            scan->peak_hold[bin] = PEAK_HOLD_SWEEPS;
        } else if (scan->peak_hold[bin]) {
            --scan->peak_hold[bin];
        } else if (scan->peak[bin] > scan->strength[bin]) {
            --scan->peak[bin];
        }
        if (sample > highest || (sample == highest && bin == scan->marker)) {
            highest = sample;
            marker = bin;
        }
    }
    scan->noise = noise;
    scan->marker = highest >= (unsigned)noise + 4u ? marker : scan->bins / 2;
    unsigned span = highest > noise ? 10u + highest - noise : 10u;
    span = span < 28 ? 28 : span > 100 ? 100 : span;
    if (scan->frame_ready && span < scan->span) {
        span = (3u * scan->span + span) / 4u;
    }
    scan->span = (uint8_t)span;
    scan->frame_ready = true;
}

enum spectrum_status spectrum_step(struct spectrum_scan *scan, uint32_t now_ms)
{
    if (scan->status != SPECTRUM_RUNNING) {
        return scan->status;
    }
    if (!scan->tuned) {
        return tune_point(scan, now_ms);
    }
    /* 调谐后的稳定时间从该点实际写入时算，毫秒计数器回绕仍可相减。 */
    if (now_ms - scan->tuned_ms < scan->settle_ms) {
        return scan->status;
    }
    if (!scan->radio.read_rssi(scan->radio.context, &scan->pending[scan->completed])) {
        return finish(scan, SPECTRUM_IO_ERROR);
    }
    if (++scan->completed != scan->bins) {
        return tune_point(scan, now_ms);
    }
    publish(scan);
    return finish(scan, SPECTRUM_COMPLETE);
}

enum spectrum_status spectrum_stop(struct spectrum_scan *scan)
{
    return finish(scan, SPECTRUM_IDLE);
}

bool spectrum_repeat(struct spectrum_scan *scan)
{
    if (!scan->bins || scan->restore_pending ||
        (scan->status != SPECTRUM_COMPLETE && scan->status != SPECTRUM_IDLE)) {
        return false;
    }
    scan->completed = 0;
    scan->status = SPECTRUM_RUNNING;
    return true;
}

static void pixel(uint8_t *fb, unsigned x, unsigned y)
{
    fb[(y / 8u) * SPECTRUM_WIDTH + x] |= (uint8_t)(1u << (y % 8u));
}

#if K10_FEATURE_BK_SPECTRUM
/* 8.01.49 的 0x080136EC 按纵向页写一根柱，范围是 LCD 第 24 至 63 行。 */
/* 同一入口用于面板绘制与原厂 256 种柱高的逐像素比较。 */
__attribute__((noinline))
void spectrum_stock_column(uint8_t *fb, unsigned x, int height)
{
    for (unsigned page = 8u; page-- > 3u; height -= 8) {
        uint8_t bits = height >= 8 ? 0xffu : height <= 0 ? 0u : (uint8_t)(0xffu << (8 - height));
        fb[page * SPECTRUM_WIDTH + x] = bits;
    }
}
#endif

static unsigned ordinate(uint8_t power, unsigned floor, unsigned scale)
{
    unsigned amplitude = power > floor ? power - floor : 0;
    unsigned height = (amplitude * scale + 128u) >> 8;
    if (height > PLOT_BOTTOM - PLOT_TOP) {
        height = PLOT_BOTTOM - PLOT_TOP;
    }
    return PLOT_BOTTOM - height;
}

void spectrum_draw(const struct spectrum_scan *scan, uint8_t *fb, uint16_t marker)
{
    memset(fb + PLOT_TOP / 8u * SPECTRUM_WIDTH, 0, (PLOT_END - PLOT_TOP) / 8u * SPECTRUM_WIDTH);
    for (unsigned x = 0; x < SPECTRUM_WIDTH; ++x) {
        pixel(fb, x, PLOT_BOTTOM);
        if (x % 4u == 0) {
            pixel(fb, x, 24);
            pixel(fb, x, 34);
            pixel(fb, x, 44);
        }
        if (x % 32u == 0 || x == SPECTRUM_WIDTH - 1u) {
            for (unsigned y = PLOT_TOP; y < PLOT_BOTTOM; y += 4) {
                pixel(fb, x, y);
            }
            pixel(fb, x, 53);
        }
    }
    if (!scan->frame_ready) {
        return;
    }

    unsigned floor = scan->noise > 5 ? scan->noise - 5u : 0;
    unsigned scale = ((PLOT_BOTTOM - PLOT_TOP) << 8) / scan->span;
    unsigned previous = ordinate(scan->strength[0], floor, scale);
    unsigned bin = 0;
    unsigned fraction = (SPECTRUM_WIDTH - 1u) / 2u;
    for (unsigned x = 0; x < SPECTRUM_WIDTH; ++x) {
        unsigned y = ordinate(scan->strength[bin], floor, scale);
        unsigned low = previous < y ? previous : y;
        unsigned high = previous > y ? previous : y;
        for (unsigned py = low; py <= high; ++py) {
            pixel(fb, x, py);
        }
        unsigned peak_y = ordinate(scan->peak[bin], floor, scale);
        if (peak_y + 2 < y) {
            pixel(fb, x, peak_y);
        }
        previous = y;
        fraction += scan->bins - 1u;
        if (fraction >= SPECTRUM_WIDTH - 1u) {
            fraction -= SPECTRUM_WIDTH - 1u;
            ++bin;
        }
    }
    if (marker < scan->bins) {
        unsigned x = marker * (SPECTRUM_WIDTH - 1u) / (scan->bins - 1u);
        pixel(fb, x, 53);
        pixel(fb, x, 54);
        pixel(fb, x, 55);
        if (x > 0) {
            pixel(fb, x - 1, 55);
        }
        if (x + 1 < SPECTRUM_WIDTH) {
            pixel(fb, x + 1, 55);
        }
    }
}
