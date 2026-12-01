#include "ft8_rx.h"
#include "goertzel.h"

#include "decode.h"

#include <string.h>

#define PHASE_SAMPLES (FT8_RX_SYMBOL_SAMPLES / 2)
#define CANDIDATES 16
#define MAX_ITERATIONS 15

bool ft8_rx_begin(struct ft8_rx *rx, uint16_t first_bin)
{
    if (first_bin < FT8_RX_MIN_FIRST_BIN || first_bin > FT8_RX_MAX_FIRST_BIN) {
        return false;
    }
    memset(rx->bank, 0, sizeof(rx->bank));
    rx->first_bin = first_bin;
    rx->total = 0;
    for (unsigned phase = 0; phase < 2; ++phase) {
        for (unsigned bin = 0; bin < FT8_RX_BINS; ++bin) {
            double hz = (first_bin + bin) * 6.25 + phase * 3.125;
            rx->coefficient[phase * FT8_RX_BINS + bin] = goertzel_coefficient(hz, FT8_RX_SAMPLE_RATE);
        }
    }
    return true;
}

static uint8_t magnitude(uint64_t power)
{
    if (!power) {
        return 0;
    }
    unsigned exponent = 63u - (unsigned)__builtin_clzll(power);
    unsigned leading = (unsigned)(exponent < 4 ? power << (4 - exponent) : power >> (exponent - 4));
    /* 用二进制指数和高位尾数近似功率对数，每 dB 约对应 2 个计数，供同步评分比较。 */
    unsigned level = 6 * exponent + (6 * (leading - 16) + 8) / 16;
    return (uint8_t)(level > 255 ? 255 : level);
}

static inline void push(struct ft8_rx *rx, unsigned phase, int32_t sample)
{
    struct ft8_filter_bank *b = &rx->bank[phase];
    for (unsigned i = 0; i < 2 * FT8_RX_BINS; ++i) {
        int32_t q = sample + goertzel_mul(b->q1[i], rx->coefficient[i]) - b->q2[i];
        b->q2[i] = b->q1[i];
        b->q1[i] = q;
    }
    if (++b->samples == FT8_RX_SYMBOL_SAMPLES) {
        for (unsigned f = 0; f < 2; ++f) {
            for (unsigned bin = 0; bin < FT8_RX_BINS; ++bin) {
                unsigned i = f * FT8_RX_BINS + bin;
                struct goertzel g = {b->q1[i], b->q2[i]};
                /* 每个符号写四行，先按两种起始时刻，再按两种音频格偏移排列。 */
                unsigned row = (b->blocks * 2u + phase) * 2u + f;
                rx->waterfall[row * FT8_RX_BINS + bin] = magnitude(goertzel_power(&g, rx->coefficient[i]));
                b->q1[i] = 0;
                b->q2[i] = 0;
            }
        }
        ++b->blocks;
        b->samples = 0;
    }
}

size_t ft8_rx_feed(struct ft8_rx *rx, const int16_t *pcm, size_t count)
{
    if (!rx->first_bin) {
        return 0;
    }
    size_t available = FT8_RX_SLOT_SAMPLES - rx->total;
    size_t used = count < available ? count : available;
    for (size_t i = 0; i < used; ++i, ++rx->total) {
        int32_t sample = pcm[i] >> 4;
        if (rx->bank[0].blocks < FT8_RX_BLOCKS) {
            push(rx, 0, sample);
        }
        /* 第二组滤波器晚半个符号（80 ms）启动，覆盖落在相邻时间格之间的报文。 */
        if (rx->total >= PHASE_SAMPLES) {
            push(rx, 1, sample);
        }
    }
    return used;
}

unsigned ft8_rx_decode(struct ft8_rx *rx, void (*emit)(void *, const struct ft8_rx_message *), void *context)
{
    unsigned results = 0;
    (void)ft8_rx_decode_serviced(rx, emit, context, NULL, NULL, &results);
    return results;
}

bool ft8_rx_decode_serviced(struct ft8_rx *rx, void (*emit)(void *, const struct ft8_rx_message *),
                            void *context, bool (*service)(void *), void *service_context,
                            unsigned *decoded_count)
{
    if (rx->total != FT8_RX_SLOT_SAMPLES || !emit) {
        return 0;
    }
    ftx_waterfall_t wf = {
        .max_blocks = FT8_RX_BLOCKS, .num_blocks = FT8_RX_BLOCKS, .num_bins = FT8_RX_BINS,
        .time_osr = 2, .freq_osr = 2, .mag = rx->waterfall,
        .block_stride = 4 * FT8_RX_BINS, .protocol = FTX_PROTOCOL_FT8
    };
    ftx_candidate_t candidates[CANDIDATES];
    unsigned results = 0;
    bool complete = true;
    uint8_t seen[CANDIDATES][FTX_PAYLOAD_LENGTH_BYTES];
    int count = ftx_find_candidates_serviced(&wf, CANDIDATES, candidates, 12, service, service_context);
    if (count < 0) {
        complete = false;
        goto done;
    }
    for (int i = 0; i < count; ++i) {
        const ftx_candidate_t *candidate = &candidates[i];
        ftx_message_t message;
        ftx_decode_status_t status;
        bool aborted;
        if (!ftx_decode_candidate_with_work_serviced(&wf, candidate, MAX_ITERATIONS, &message, &status,
                                                    &rx->decode, service, service_context, &aborted)) {
            if (aborted) {
                complete = false;
                break;
            }
            continue;
        }
        /* 相邻格可能解出同一报文，对通过校验的载荷去重后再送到面板。 */
        unsigned previous = 0;
        while (previous < results && memcmp(seen[previous], message.payload, sizeof(message.payload))) {
            ++previous;
        }
        if (previous != results) {
            continue;
        }
        struct ft8_rx_message decoded = {
            .frequency_eighth_hz = 50u * (rx->first_bin + (unsigned)candidate->freq_offset) +
                                   25u * candidate->freq_sub,
            .time_ms = 160 * candidate->time_offset + 80 * candidate->time_sub,
            .sync_score = candidate->score
        };
        ftx_message_offsets_t offsets;
        if (ftx_message_decode(&message, NULL, decoded.text, &offsets) == FTX_MESSAGE_RC_OK) {
            memcpy(seen[results++], message.payload, sizeof(message.payload));
            emit(context, &decoded);
        }
    }
done:
    if (decoded_count)
        *decoded_count = results;
    return complete;
}
