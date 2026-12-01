#include "decimal.h"
#include "aprs.h"
#if K10_FEATURE_APRS
#include "settings.h"
#include "side_keys.h"
#include "k10/nor_settings.h"
#include "k10/spi_nor.h"
#include <string.h>

enum { SLOTS = 64, PAGE = 256, RAW = 24, MAX_RAW = 231 };
struct cursor {
    uint32_t sequence;
    uint8_t slot, count;
};

static uint32_t base(enum aprs_ring ring)
{
    return K10_APRS_HISTORY + (unsigned)ring * K10_APRS_RING_BYTES;
}

/* 原厂开机 0x080070D8 查找连续序号的末尾。槽和序号分别按 64 和 2^31 环回。 */
static bool latest(enum aprs_ring ring, struct cursor *c)
{
    if ((unsigned)ring > APRS_OUTBOX)
        return false;
    *c = (struct cursor){0};
    bool discontinuity = false;
    for (unsigned slot = 0; slot < SLOTS; ++slot) {
        uint32_t sequence;
        if (!spi_nor_read(base(ring) + PAGE * slot, &sequence, sizeof sequence))
            return false;
        if (sequence > INT32_MAX)
            break;
        ++c->count;
        if (slot && sequence != ((c->sequence + 1u) & INT32_MAX))
            discontinuity = true;
        if (!discontinuity) {
            c->sequence = sequence;
            c->slot = (uint8_t)slot;
        }
    }
    return true;
}

bool aprs_history_read(enum aprs_ring ring, unsigned age, struct aprs_packet *packet)
{
    struct cursor c;
    if (!latest(ring, &c) || age >= c.count)
        return false;
    unsigned slot = (c.slot - age) & (SLOTS - 1u);
    uint8_t page[PAGE + 1];
    if (!spi_nor_read(base(ring) + PAGE * slot, page, PAGE))
        return false;
    /* 原厂 0x08010540 保存去掉 FCS 的线帧，以零结尾。历史中的尾随栈字节没有含义。 */
    uint8_t *frame = page + RAW;
    unsigned n = 0;
    while (n <= MAX_RAW && frame[n])
        ++n;
    if (n > MAX_RAW)
        return false;
    uint16_t crc = aprs_fcs(frame, n);
    frame[n] = (uint8_t)crc;
    frame[n + 1] = (uint8_t)(crc >> 8);
    if (!aprs_unpack(packet, frame, n + 2))
        return false;
    if (ring == APRS_OUTBOX) {
        memcpy(packet->sender, page + 8, 9);
        packet->sender[9] = 0;
    }
    return true;
}

void aprs_history_move(enum aprs_ring ring, uint8_t *age, bool older, struct aprs_packet *packet)
{
    unsigned next = older ? *age + 1u : *age ? *age - 1u : 0u;
    if (next < SLOTS && aprs_history_read(ring, next, packet))
        *age = (uint8_t)next;
}

bool aprs_history_save(enum aprs_ring ring, unsigned kind, const char *name,
                       const uint8_t *frame, unsigned wire_length)
{
    struct cursor c;
    if (wire_length < 19 || wire_length > APRS_FRAME_MAX || kind > 7 || !latest(ring, &c))
        return false;
    unsigned n = wire_length - 2;
    if (n > MAX_RAW)
        n = MAX_RAW;
    uint8_t page[PAGE] = {0};
    uint32_t sequence = c.count ? (c.sequence + 1u) & INT32_MAX : 0u;
    uint32_t timestamp = side_keys_rtc_seconds();
    memcpy(page, &sequence, 4);
    memcpy(page + 4, &timestamp, 4);
    unsigned j = 0;
    while (j < 11 && name[j]) {
        page[8 + j] = (uint8_t)name[j];
        ++j;
    }
    page[20] = (uint8_t)kind;
    memset(page + 21, 0xff, 3);
    memcpy(page + RAW, frame, n);
    unsigned slot = c.count ? (c.slot + 1u) % SLOTS : 0;
    return settings_aprs_history_page(base(ring) + slot * PAGE, page);
}

static bool addressed_here(const uint8_t *info, unsigned size)
{
    if (size <= 11 || info[10] != ':' || (size >= 14 && memcmp(info + 11, "ack", 3) == 0))
        return false;
    char call[9];
    uint8_t raw[6], ssid;
    if (!spi_nor_read(K10_SETTINGS_APRS + 0x28u, raw, sizeof raw) ||
        !spi_nor_read(K10_SETTINGS_APRS + 14u, &ssid, 1))
        return false;
    memset(call, ' ', sizeof call);
    unsigned n = 0;
    while (n < 6 && raw[n] && raw[n] != 0xff) {
        call[n] = (char)raw[n];
        ++n;
    }
    if (!n)
        return false;
    if (ssid && ssid <= 15) {
        call[n++] = '-';
        decimal_bytes((uint8_t *)call + n, ssid, 1);
    }
    return memcmp(call, info + 1, sizeof call) == 0;
}

unsigned aprs_history_receive(const struct aprs_packet *packet, const uint8_t *frame, unsigned length)
{
    unsigned kind = packet->kind;
    uint8_t enabled;
    if (kind >= 8 || !spi_nor_read(K10_SETTINGS_APRS + 7u, &enabled, 1) || !(enabled & (1u << kind)))
        return true;
    if (kind == 2 && !addressed_here(frame + packet->info_offset, length - 2u - packet->info_offset))
        return true;
    bool saved = aprs_history_save(kind == 2 ? APRS_INBOX : APRS_REPORTS, kind, packet->sender, frame, length);
    return (saved ? APRS_HISTORY_OK : 0) | (kind == 2 ? APRS_LOCAL_MESSAGE : 0);
}
#endif
