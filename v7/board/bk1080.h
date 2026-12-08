#ifndef V7_BK1080_H
#define V7_BK1080_H

#include <stdbool.h>
#include <stdint.h>

/* 普通广播 FM。频率以 10 kHz 表示，芯片以 100 kHz 调谐。 */
bool bk1080_probe(void);
bool bk1080_tune(uint16_t frequency);
bool bk1080_power_down(void);

struct bk1080_seek {
    uint16_t channel, offset;
};

enum bk1080_station { BK1080_NO_STATION, BK1080_STATION, BK1080_READ_FAILED };
bool bk1080_seek_seed(struct bk1080_seek *seek, uint16_t frequency);
enum bk1080_station bk1080_seek_test(struct bk1080_seek *seek, uint16_t frequency, uint16_t minimum);

#endif
