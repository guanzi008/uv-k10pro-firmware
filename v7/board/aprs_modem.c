#include "aprs.h"
#if K10_FEATURE_APRS
#include <string.h>

/* 原厂 TIM16 中断 0x0801C2F4，每次推进一个空口比特。REG71 使用原厂 1200/2200 Hz 字。 */
enum { MARK_WORD = 12389, SPACE_WORD = 22714 };
void aprs_modulator_start(struct aprs_modulator *tx, const uint8_t *data, unsigned length, uint16_t delay_ms)
{
    memset(tx, 0, sizeof *tx);
    if (!data || !length || length > 255 || delay_ms < 30 || delay_ms > 1000)
        return;
    tx->data = data;
    tx->length = (uint8_t)length;
    tx->flags = (uint8_t)(delay_ms * 1200u / 8000u);
    tx->stage = 1;
}

uint16_t aprs_modulator_step(struct aprs_modulator *tx)
{
    if (!tx->stage)
        return 0;
    bool data = tx->stage == 2;
    uint8_t word = data ? tx->data[tx->cursor] : 0x7e;
    bool one = (word >> tx->bit) & 1u;
    if (data && tx->ones == 5) {
        tx->ones = 0;
        one = false;
    } else {
        tx->ones = data && one ? tx->ones + 1u : 0;
        if (++tx->bit == 8) {
            tx->bit = 0;
            if (data) {
                if (++tx->cursor == tx->length) {
                    tx->stage = 3;
                    tx->flags = 5;
                }
            } else if (!--tx->flags) {
                tx->stage = tx->stage == 1 ? 2 : 0;
            }
        }
    }
    if (!one)
        tx->space = !tx->space;
    return tx->space ? SPACE_WORD : MARK_WORD;
}

static unsigned hdlc_bit(struct aprs_demodulator *rx, bool one, struct aprs_packet *out)
{
    rx->window |= (uint8_t)one << rx->count;
    if (++rx->count != 8)
        return false;
    /* 保留未来 7 位，完整看见 0x7E 后才提交它前面的最后一个数据位。 */
    if (rx->window == 0x7e) {
        unsigned length = rx->active && !rx->bits && aprs_unpack(out, rx->frame, rx->length) ? rx->length : 0;
        rx->active = true;
        rx->length = 0;
        rx->count = rx->window = rx->ones = rx->byte = rx->bits = 0;
        return length;
    }
    one = rx->window & 1u;
    rx->window >>= 1;
    --rx->count;
    if (!rx->active)
        return false;
    if (one) {
        if (++rx->ones > 5) {
            rx->active = false;
            return false;
        }
    } else {
        bool stuffed = rx->ones == 5;
        rx->ones = 0;
        if (stuffed)
            return false;
    }
    rx->byte |= (uint8_t)one << rx->bits;
    if (++rx->bits == 8) {
        if (rx->length == sizeof rx->frame) {
            rx->active = false;
            return false;
        }
        rx->frame[rx->length++] = rx->byte;
        rx->byte = rx->bits = 0;
    }
    return false;
}

unsigned aprs_receive_sample(struct aprs_demodulator *rx, int16_t sample, struct aprs_packet *packet)
{
    /* 对板载 ADC 的实际 8 kHz 输入做双频正交相关。相关窗约一个比特；
     * 两音交界给采样时钟纠相，在每个比特中心判决，再进行 NRZI 解码。 */
    static const int8_t weights[4][7] = {
        {32,19,-10,-30,-26,0,26}, {0,26,30,10,-19,-32,-19},
        {32,-5,-30,15,26,-23,-19}, {0,32,-10,-29,19,23,-26}
    };
    rx->history[rx->sample] = sample / 32;
    if (++rx->sample == 7)
        rx->sample = 0;
    int32_t sum[4] = {0};
    unsigned index = rx->sample;
    for (unsigned i = 0; i < 7; ++i) {
        for (unsigned j = 0; j < 4; ++j)
            sum[j] += rx->history[index] * weights[j][i];
        if (++index == 7)
            index = 0;
    }
    for (unsigned i = 0; i < 4; ++i)
        sum[i] /= 8;
    bool tone = sum[2] * sum[2] + sum[3] * sum[3] > sum[0] * sum[0] + sum[1] * sum[1];
    if (tone != rx->tone) {
        rx->tone = tone;
        /* 40 个相位单位为一个比特；每个 8 kHz 样本前进 6 单位。 */
        rx->phase = rx->phase < 20 ? rx->phase / 2u : (rx->phase + 40u) / 2u;
    }
    unsigned phase = rx->phase + 6u;
    bool center = rx->phase < 20 && phase >= 20;
    rx->phase = phase % 40u;
    if (!center)
        return false;
    bool one = tone == rx->previous;
    rx->previous = tone;
    return hdlc_bit(rx, one, packet);
}
#endif
