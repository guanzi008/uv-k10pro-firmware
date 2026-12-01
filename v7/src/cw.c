#include "cw.h"
#include "goertzel.h"

#include <limits.h>

#define CW_WINDOW 80
#define CW_WINDOW_MS 10u

/* 摩尔斯树从下标 1 起。短点转到 2n，长划转到 2n+1，字符间隔到来时查表。 */
static const char morse[128] = {
    [2] = 'E', [3] = 'T', [4] = 'I', [5] = 'A', [6] = 'N', [7] = 'M',
    [8] = 'S', [9] = 'U', [10] = 'R', [11] = 'W', [12] = 'D', [13] = 'K', [14] = 'G', [15] = 'O',
    [16] = 'H', [17] = 'V', [18] = 'F', [20] = 'L', [22] = 'P', [23] = 'J',
    [24] = 'B', [25] = 'X', [26] = 'C', [27] = 'Y', [28] = 'Z', [29] = 'Q',
    [32] = '5', [33] = '4', [35] = '3', [39] = '2', [47] = '1',
    [48] = '6', [56] = '7', [60] = '8', [62] = '9', [63] = '0',
    [42] = '+', [49] = '=', [50] = '/', [54] = '(', [76] = '?',
    [85] = '.', [94] = '\'', [97] = '-', [107] = '!', [109] = ')',
    [115] = ',', [120] = ':', [106] = ';', [82] = '"'
};

bool cw_start(struct cw_decoder *cw, uint16_t tone_hz, uint8_t wpm,
              void (*emit)(void *, char), void *context)
{
    if (tone_hz < 350 || tone_hz > 1100 || wpm < 8 || wpm > 35 || !emit) {
        return false;
    }
    *cw = (struct cw_decoder){
        .emit = emit, .context = context, .dit_ms = 1200u / wpm, .morse_code = 1
    };
    cw->coefficients[0] = goertzel_coefficient(tone_hz, 8000);
    cw->coefficients[1] = goertzel_coefficient(tone_hz - 200u, 8000);
    cw->coefficients[2] = goertzel_coefficient(tone_hz + 200u, 8000);
    return true;
}

static void add_mark(struct cw_decoder *cw, unsigned duration)
{
    if (duration < cw->dit_ms / 2u) {
        return;
    }
    if (cw->morse_code < 64 && duration <= 5u * cw->dit_ms) {
        cw->morse_code = (uint8_t)(2u * cw->morse_code + (duration >= 2u * cw->dit_ms));
    } else {
        cw->morse_code = sizeof(morse);
    }
}

static void cw_detect(struct cw_decoder *cw, bool tone)
{
    if (cw->mark == tone) {
        cw->edges = 0;
        if (cw->run < UINT16_MAX) {
            ++cw->run;
        }
    } else if (++cw->edges == 2) {
        /* 开、关键都要连续两窗（20 ms）才确认为跳变，短脉冲不会改变符号。 */
        if (cw->mark) {
            add_mark(cw, cw->run * CW_WINDOW_MS);
        } else {
            if (cw->word) {
                cw->emit(cw->context, ' ');
            }
            cw->word = false;
            cw->letter_in_gap = false;
        }
        cw->mark = tone;
        cw->edges = 0;
        cw->run = 2;
    }
    if (cw->mark || cw->edges) {
        return;
    }
    unsigned gap = cw->run * CW_WINDOW_MS;
    if (gap >= 2u * cw->dit_ms && cw->morse_code != 1) {
        char letter = cw->morse_code < sizeof(morse) ? morse[cw->morse_code] : 0;
        cw->emit(cw->context, letter ? letter : '?');
        cw->morse_code = 1;
        cw->letter_in_gap = true;
    }
    if (gap >= 5u * cw->dit_ms && cw->letter_in_gap) {
        cw->word = true;
    }
}

void cw_feed(struct cw_decoder *cw, const int16_t *pcm, size_t count)
{
    if (!cw->emit) {
        return;
    }
    while (count--) {
        int32_t sample = *pcm++ >> 4;
        for (unsigned i = 0; i < 3; ++i) {
            struct goertzel g = {cw->q[i][0], cw->q[i][1]};
            goertzel_push(&g, sample, cw->coefficients[i]);
            cw->q[i][0] = g.q1;
            cw->q[i][1] = g.q2;
        }
        if (++cw->samples != CW_WINDOW) {
            continue;
        }
        uint64_t power[3];
        for (unsigned i = 0; i < 3; ++i) {
            struct goertzel g = {cw->q[i][0], cw->q[i][1]};
            power[i] = goertzel_power(&g, cw->coefficients[i]);
            cw->q[i][0] = 0;
            cw->q[i][1] = 0;
        }
        cw->samples = 0;
        /* 中心音调同时超过绝对门限和两旁 ±200 Hz 的合计能量门限才算有键。 */
        cw_detect(cw, power[0] >= 25600 && 2 * power[0] > 3 * (power[1] + power[2]));
    }
}
