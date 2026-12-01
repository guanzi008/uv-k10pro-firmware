#ifndef K10_FT8_RX_H
#define K10_FT8_RX_H

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include "decode.h"

#ifndef FT8_RX_BINS
#define FT8_RX_BINS 24
#endif
#define FT8_RX_MIN_FIRST_BIN 32
#define FT8_RX_MAX_FIRST_BIN (512 - FT8_RX_BINS)
#define FT8_RX_BLOCKS 88
#define FT8_RX_SAMPLE_RATE 8000
#define FT8_RX_SYMBOL_SAMPLES 1280
#define FT8_RX_SLOT_SAMPLES (FT8_RX_BLOCKS * FT8_RX_SYMBOL_SAMPLES + FT8_RX_SYMBOL_SAMPLES / 2)

struct ft8_filter_bank {
    int32_t q1[2 * FT8_RX_BINS];
    int32_t q2[2 * FT8_RX_BINS];
    uint16_t samples;
    uint8_t blocks;
};

struct ft8_rx {
    uint8_t waterfall[FT8_RX_BLOCKS * 4 * FT8_RX_BINS];
    /* 两组 Goertzel 只在采样期使用。全部瀑布行收齐后用同一区域放译码似然和比特，
     * 每个新时隙由 begin 重建滤波器和系数。 */
    union {
        struct {
            struct ft8_filter_bank bank[2];
            /* 可调窗内最低为 200 Hz、最高低于 3200 Hz，Q14 的 2cos 系数均适合有符号半字。 */
            int16_t coefficient[2 * FT8_RX_BINS];
        };
        ftx_decode_work_t decode;
    };
    uint16_t first_bin;
    uint32_t total;
};

struct ft8_rx_message {
    unsigned frequency_eighth_hz; /* 音频频率，以 1/8 Hz 为单位。 */
    int time_ms; /* 相对于本次采集开始的毫秒偏移。 */
    int sync_score;
    char text[35];
};

/* first_bin 每格 6.25 Hz。对齐 UTC 的 15 秒边界后连续送入 8 kHz 有符号单声道 PCM。
 * 每时隙采集 14.16 秒，频率和时间分别按半格、半符号交错取样。 */
bool ft8_rx_begin(struct ft8_rx *rx, uint16_t first_bin);
size_t ft8_rx_feed(struct ft8_rx *rx, const int16_t *pcm, size_t count);
/* 收齐一帧再译码，回调只接收 CRC 校验通过且去重后的报文。 */
unsigned ft8_rx_decode(struct ft8_rx *rx, void (*emit)(void *, const struct ft8_rx_message *), void *context);
/* 服务回调返回 true 时保留已解报文并中止本帧。decoded 可为 NULL。 */
bool ft8_rx_decode_serviced(struct ft8_rx *rx, void (*emit)(void *, const struct ft8_rx_message *),
                            void *context, bool (*service)(void *), void *service_context,
                            unsigned *decoded);

#endif
