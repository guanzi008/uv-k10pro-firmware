#ifndef K10_SPECTRUM_H
#define K10_SPECTRUM_H

#include <stdbool.h>
#include <stdint.h>

#define SPECTRUM_MAX_BINS 128
#define SPECTRUM_WIDTH 128
#define SPECTRUM_HEIGHT 64

struct spectrum_radio {
    void *context;
    bool (*tune_rx_hz)(void *context, uint32_t hz);
    bool (*read_rssi)(void *context, uint8_t *strength);
    bool (*tune_point_hz)(void *context, uint32_t hz);
    uint32_t (*millis)(void *context);
};

enum spectrum_status {
    SPECTRUM_IDLE,
    SPECTRUM_RUNNING,
    SPECTRUM_COMPLETE,
    SPECTRUM_IO_ERROR,
    SPECTRUM_RESTORE_ERROR
};

struct spectrum_scan {
    struct spectrum_radio radio;
    uint32_t start_hz, step_hz, restore_hz;
    uint32_t tuned_ms;
    uint16_t bins, completed, settle_ms;
    uint16_t marker;
    enum spectrum_status status;
    bool tuned;
    bool restore_pending;
    bool frame_ready;
    uint8_t noise, span;
    uint8_t pending[SPECTRUM_MAX_BINS];
    uint8_t strength[SPECTRUM_MAX_BINS];
#if K10_FEATURE_BK_SPECTRUM
    /* 原厂柱状图用当前逐点校准电平；与平滑曲线共用采集时序及 FT8 工作区。 */
    int16_t dbm[SPECTRUM_MAX_BINS];
#endif
    uint8_t peak[SPECTRUM_MAX_BINS];
    uint8_t peak_hold[SPECTRUM_MAX_BINS];
};

/* 从开始到停止或扫完一帧期间独占接收机。调用者提供频段内的频点和原接收频率，
 * 后者在正常结束、主动停止或读写失败时用于恢复调谐。 */
bool spectrum_begin(struct spectrum_scan *scan, struct spectrum_radio radio,
                    uint32_t start_hz, uint32_t step_hz, uint16_t bins, uint16_t settle_ms,
                    uint32_t restore_hz);
enum spectrum_status spectrum_step(struct spectrum_scan *scan, uint32_t now_ms);
enum spectrum_status spectrum_stop(struct spectrum_scan *scan);
/* 复用相同步进和起点。扫完下一帧前继续显示上一帧完整数据。 */
bool spectrum_repeat(struct spectrum_scan *scan);
/* 仅写 LCD 第 2–6 页（从 0 编号），标题和频率标记由面板绘制。 */
void spectrum_draw(const struct spectrum_scan *scan, uint8_t *framebuffer, uint16_t marker);
#if K10_FEATURE_BK_SPECTRUM
void spectrum_stock_column(uint8_t *framebuffer, unsigned x, int height);
#endif

#endif
