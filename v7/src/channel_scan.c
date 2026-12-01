#include "channel_scan.h"
#include "k10/spi_nor.h"

#define SCAN_ALL 32u
#define SCAN_MEMBERS 48u
#define HOME_PRIORITY 0x5a5au

struct scan_list {
    uint16_t priority[2], unused[2], member[SCAN_MEMBERS];
};

/* 原厂 0x0800F310 在载入时去除无效成员，保留顺序和重复项。用栈暂存，避免占用常驻 RAM。 */
static unsigned load_list(uint8_t number, uint16_t home, uint8_t bands, struct scan_list *list)
{
    if (number >= SCAN_ALL || !spi_nor_read(0x16010u + 128u * number, list, sizeof *list))
        return 0;
    unsigned count = 0;
    uint8_t priority_slot[2] = {49, 49};
    for (unsigned i = 0; i < SCAN_MEMBERS; ++i) {
        uint16_t ch = list->member[i];
        if (!channels_valid(ch, bands))
            continue;
        list->member[count++] = ch;
        for (unsigned p = 0; p < 2; ++p)
            if (list->priority[p] == ch && priority_slot[p] == 49)
                priority_slot[p] = count;
    }
    for (unsigned p = 0; p < 2; ++p) {
        if (list->priority[p] == HOME_PRIORITY) {
            list->priority[p] = home;
            priority_slot[p] = 0;
        } else if (priority_slot[p] == 49) {
            list->priority[p] = VFO_INDEX;
        }
    }
    if (priority_slot[0] == priority_slot[1])
        list->priority[1] = VFO_INDEX;
    return count;
}

bool channel_scan_begin(struct scan_cursor *cursor, uint16_t home, uint8_t list, uint8_t bands)
{
    if (home >= CHANNEL_COUNT || list > SCAN_ALL)
        return false;
    if (list != SCAN_ALL) {
        struct scan_list contents;
        if (!load_list(list, home, bands, &contents))
            return false;
    }
    *cursor = (struct scan_cursor){.home = home, .list = list, .forward = true};
    return true;
}

bool channel_scan_next(struct scan_cursor *cursor, uint16_t current, uint8_t current_list, uint8_t bands,
                       uint16_t *index, struct channel *channel)
{
    if (current_list == SCAN_ALL) {
        cursor->phase = (cursor->phase + 1u) % 3u;
        return channels_next(current, cursor->forward, bands, index, channel);
    }
    /* 用全信道启动时原厂清空组缓存。扫到一个指定组的台时只剩本机书签这个位置。 */
    if (cursor->list == SCAN_ALL) {
        cursor->phase = 0;
        *index = cursor->home;
        return channels_read(*index, channel);
    }

    struct scan_list list;
    unsigned count = load_list(cursor->list, cursor->home, bands, &list);
    if (!count)
        return false;
    uint16_t next = current;
    /* 0x0801233C 依次取两个优先项和一个普通项，跳过缺失的优先项。 */
    while (cursor->phase < 2) {
        uint16_t priority = list.priority[cursor->phase++];
        if (priority != VFO_INDEX) {
            next = priority;
            goto selected;
        }
    }
    cursor->phase = 0;
    unsigned slot = cursor->position;
    for (unsigned i = 0; i <= count; ++i) {
        if (cursor->forward)
            slot = slot >= count ? 0 : slot + 1;
        else
            slot = slot ? slot - 1 : count;
        uint16_t ch = slot ? list.member[slot - 1] : cursor->home;
        if ((slot && ch == cursor->home) || ch == list.priority[0] || ch == list.priority[1])
            continue;
        next = ch;
        cursor->position = slot;
        break;
    }
selected:
    if (!channels_read(next, channel))
        return false;
    *index = next;
    return true;
}
