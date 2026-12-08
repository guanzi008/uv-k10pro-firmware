#ifndef V7_FM_RADIO_H
#define V7_FM_RADIO_H
#include <stdbool.h>
#include <stdint.h>

#if K10_FEATURE_SI4732 || K10_FEATURE_BK1080
#if K10_FEATURE_BK1080
#include "bk1080.h"
#endif
#include "k10/nor_settings.h"

struct fm_scan {
#if K10_FEATURE_BK1080
    struct bk1080_seek recent;
#endif
#if K10_FEATURE_SI4732
    bool busy;
#endif
    uint32_t due;
    uint16_t frequency, stations[K10_FM_PRESET_COUNT];
    uint8_t mode, count;
    int8_t direction;
};
#endif

/* 收音机存放在接收工具共用工作区。FM 频率以 10 kHz 计。 */
struct fm_radio {
    uint16_t low, high, step, frequency, vfo;
    uint32_t input;
    const char *notice;
    uint8_t index, digits, edit;
    bool memory, changed, watch;
    uint8_t phase;
#if K10_FEATURE_SI4732
    uint8_t band;
    bool si_available, previous_vhf_path;
#endif
    uint16_t bk_audio;
    uint32_t deadline;
#if K10_FEATURE_SI4732 || K10_FEATURE_BK1080
    struct fm_scan scan;
#endif
};

bool fm_radio_open(struct fm_radio *radio);
bool fm_radio_close(struct fm_radio *radio);
void fm_radio_key(struct fm_radio *radio, uint8_t key);
void fm_radio_poll(struct fm_radio *radio, uint32_t now);
bool fm_radio_show_call(const struct fm_radio *radio);
void fm_radio_draw(const struct fm_radio *radio, uint8_t *fb);
#if K10_FEATURE_SI4732 || K10_FEATURE_BK1080
bool fm_radio_cancel_scan(struct fm_radio *radio);
#endif
#if K10_FEATURE_SI4732
bool fm_radio_si_controls_ready(const struct fm_radio *radio);
#endif
#endif
