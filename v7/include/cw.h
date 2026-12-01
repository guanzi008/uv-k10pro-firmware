#ifndef K10_CW_H
#define K10_CW_H

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

struct cw_decoder {
    void (*emit)(void *context, char text);
    void *context;
    int32_t coefficients[3];
    int32_t q[3][2];
    uint16_t dit_ms;
    uint16_t run;
    uint8_t samples;
    uint8_t edges;
    uint8_t morse_code;
    bool mark, word, letter_in_gap;
};

/* 输入为 8 kHz 有符号单声道 PCM，音调范围 350–1100 Hz，速度范围每分钟 8–35 字。
 * 回调逐字输出，词间输出空格。末尾须继续送入静音以判定字符间隔，未知码输出 '?'。 */
bool cw_start(struct cw_decoder *cw, uint16_t tone_hz, uint8_t wpm,
              void (*emit)(void *, char), void *context);
void cw_feed(struct cw_decoder *cw, const int16_t *pcm, size_t count);

#endif
