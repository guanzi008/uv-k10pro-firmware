#ifndef V7_CHANNEL_SCAN_H
#define V7_CHANNEL_SCAN_H

#include "channels.h"

struct scan_cursor {
    uint16_t home;
    uint8_t list, position, phase;
    bool forward;
};

/* home 是启动扫描时的书签。运行期间换方向只从列表头重新排程。 */
bool channel_scan_begin(struct scan_cursor *cursor, uint16_t home, uint8_t list, uint8_t bands);
bool channel_scan_next(struct scan_cursor *cursor, uint16_t current, uint8_t current_list, uint8_t bands,
                       uint16_t *index, struct channel *channel);

#endif
