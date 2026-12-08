#ifndef V7_RADIO_MEMORY_H
#define V7_RADIO_MEMORY_H

#include "k10/nor_settings.h"

/* 原厂 0x0800F49C 四个广播波段共享 8 B 头、8 B VFO 与台位结构。 */
struct radio_station {
    uint32_t frequency;   /* 10 Hz */
    uint8_t demod, reserved;
    int16_t bfo;
};
_Static_assert(sizeof(struct radio_station) == 8, "broadcast record size");

static inline unsigned radio_slots(unsigned group)
{
    return group == 3 ? 128u : 32u;
}

static inline uint32_t radio_group_address(unsigned group)
{
    return K10_FM_STATE + 512u * group;
}

bool radio_reserved(unsigned position);
bool radio_frequency_valid(unsigned group, uint32_t word);
bool settings_radio_band(uint8_t group);
bool settings_radio_preset(unsigned group, unsigned index, const struct radio_station *station);
bool settings_radio_selection(unsigned group, bool memory, unsigned index, const struct radio_station *vfo);
#endif
