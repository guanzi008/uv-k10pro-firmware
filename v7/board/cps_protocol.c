#include "cps_protocol.h"
#include "crc32.h"
#include "firmware_version.h"
#include "cps_usb.h"
#include "cps_settings.h"
#include "channels.h"
#include "settings.h"
#include "settings_picture.h"
#include "aprs.h"
#include "cps_bluetooth.h"
#include "receive_board.h"
#include "k10/spi_nor.h"

#include <string.h>

enum { ATTR = 0x11000, BLOCK = 128, RECORD = 64 };
static const uint8_t whitening[16] = {
    0x16,0x6c,0x14,0xe6,0x2e,0x91,0x0d,0x40,0x21,0x35,0xd5,0x40,0x13,0x03,0xe9,0x80
};
static unsigned le16(const uint8_t *p) { return p[0] | ((unsigned)p[1] << 8); }
static uint32_t le32(const uint8_t *p) { return le16(p) | (uint32_t)le16(p + 2) << 16; }
static void put16(uint8_t *p, unsigned v) { p[0] = v; p[1] = v >> 8; }


/* 只检查机身保护区是否处于未设置的擦除态。内容不出机身，未知状态不开端口。 */
bool cps_access_allowed(void)
{
    uint8_t flags[16];
    if (!spi_nor_read(0x18000u, flags, 16))
        return false;
    for (unsigned i = 0; i < 16; ++i)
        if (flags[i] != 0xffu)
            return false;
    return spi_nor_read(0x17000u, flags, 4u) && le32(flags) == UINT32_MAX;
}

void cps_stream_reset(struct cps_stream *s) { memset(s, 0, sizeof *s); }

static bool same_attribute(bool ble, uint8_t existing, uint8_t requested)
{
    /* Android calculates the band from the just-written channel. The high
     * half of the actual NOR attribute belongs to the radio. */
    return requested == existing ||
           (ble && requested < BK4829_STOCK_BANDS && requested == (existing & 15u));
}

/* 原厂 PC 按 128 字节发送整个 1024 字节表，最后 25 字节含 VFO/预留。
 * 先预检整包，已存在的普通信道属性由记录事务生成，删除仅标记该槽。 */
static bool channel_block(bool ble, bool write, uint32_t address, unsigned count, uint8_t *data)
{
    if (ble && !write && ((address == 0x14060u && count == 16u) ||
                          (address == 0x17000u && count == 4u && cps_access_allowed())))
        return spi_nor_read(address, data, count);
    if (address >= K10_PICTURE_BASE && address < K10_PICTURE_BASE + K10_PICTURE_BYTES)
        return write && settings_picture_block(address-K10_PICTURE_BASE,data,count);
    if (cps_config_group(address, count) != CPS_NO_GROUP || (ble && cps_phone_group(address,count) != CPS_NO_GROUP))
        return write ? settings_import_public(address, data, count) : settings_read_public(address, data, count);
    if (count == RECORD && address % RECORD == 0 && address / RECORD < CHANNEL_COUNT) {
        if (write)
            return settings_import_channel(address / RECORD, data);
        return spi_nor_read(address, data, RECORD);
    }
    if (ble && address >= ATTR && address < ATTR + CHANNEL_COUNT && count == 1) {
        uint8_t existing;
        if (!write)
            return spi_nor_read(address,data,1);
        return spi_nor_read(address,&existing,1) &&
               (same_attribute(true, existing, *data) ||
                (*data == 0xffu && settings_delete_memory(address-ATTR)));
    }
    if (address < ATTR || address >= ATTR + CHANNEL_COUNT || (address - ATTR) % BLOCK != 0)
        return false;
    unsigned first = address - ATTR;
    unsigned used = CHANNEL_COUNT - first;
    if (used > BLOCK)
        used = BLOCK;
    if (!write)
        return count == used && spi_nor_read(address, data, used);
    uint8_t current[BLOCK];
    if ((count != BLOCK && !(ble && count == used)) || !spi_nor_read(address, current, count))
        return false;
    for (unsigned i = 0; i < used; ++i)
        if (data[i] != 0xff && !same_attribute(ble, current[i], data[i]))
            return false;
    if (memcmp(data + used, current + used, count - used))
        return false;
    for (unsigned i = 0; i < used; ++i)
        if (data[i] == 0xff && current[i] != 0xff && !settings_delete_memory(first + i))
            return false;
    return true;
}

static unsigned handle(struct cps_stream *s, unsigned length)
{
    uint8_t *b = s->frame + 4;
    unsigned command = le16(b);
    bool ble = s->bluetooth_stage != CPS_BT_OFF;
    /* 手机及模块的 UART 帧使用实际负载长度。0x320 报告模块版本与地址，
     * 回复只有公开广播名称。0x322/323 是模块就绪和连接变化的通知。 */
    if (ble && length != 4u + le16(b + 2))
        return 0;
    if (ble && command == 0x320u && (length == 26u || length == 28u)) {
        cps_bt_report_version(b + 4);
        if (cps_bt_observer(s) && !cps_access_allowed())
            return 0;
        if (!spi_nor_read(0x13118u, b + 4, 16))
            return 0;
        put16(b, 0x321);
        put16(b + 2, 20);
        memset(b + 20, 0, 4);
        return 24;
    }
    if (ble && ((command == 0x322 && (length == 4 || length == 8)) ||
                (command == 0x323 && (length == 5 || length == 8) && b[4] <= 1))) {
        uint8_t stage = command == 0x323 && b[4] ? CPS_BT_LINKED : CPS_BT_READY;
        if (stage != s->bluetooth_stage || stage == CPS_BT_READY) {
            s->connected = false;
            s->session = 0;
        }
        s->bluetooth_stage = stage;
        return 0;
    }
    if (ble && s->bluetooth_stage != CPS_BT_LINKED)
        return 0;
    if (command == 0x02bc && length == 28 && le16(b + 2) == (ble ? 24u : 4u)) {
        s->connected = false;
        s->session = 0;
        if (!cps_access_allowed())
            return 0;
        s->connected = !cps_bt_observer(s);
        s->session = s->connected ? le32(b + 4) : 0;
        aprs_companion_position(b);
        memset(b, 0, 56);
        put16(b, 0x02bd);
        put16(b + 2, 52);
        memcpy(b + 4, K10_VERSION, sizeof(K10_VERSION) - 1u);
        return 56;
    }
    bool write = command == 0x02c5;
    if (!(write || command == 0x02c3) || cps_bt_observer(s) || !s->connected ||
        length != (write ? 144u : 16u) || le16(b + 2) != (ble && write ? 140u : 12u) ||
        le16(b + 10) != (ble && write ? 1u : 0u) ||
        le32(b + 12) != s->session)
        return 0;
    uint32_t address = le32(b + 4);
    unsigned count = le16(b + 8);
    if (!channel_block(ble, write, address, count, b + (write ? 16u : 12u)))
        return 0;
    put16(b, command + 1u);
    put16(b + 2, write ? 4u : 8u + count);
    return write ? 8u : 12u + count;
}

/* 逐字节接收：CDC bulk 包边界独立于 CPS 帧边界。完整输入通过 CRC 后才派发。 */
void cps_stream_byte(struct cps_stream *s, uint8_t byte)
{
    if (s->reply_length)
        return;
    uint8_t *f = s->frame;
    if (s->received == 0 && byte != 0xab)
        return;
    if (s->received == 1 && byte != 0xcd) {
        s->received = byte == 0xab;
        return;
    }
    f[s->received++] = byte;
    if (s->received < 4)
        return;
    unsigned length = le16(f + 2);
    if (length < 4 || length > CPS_FRAME_MAX - 8) {
        s->received = 0;
        return;
    }
    if (s->received != length + 8u)
        return;
    s->received = 0;
    if (f[6 + length] != 0xdc || f[7 + length] != 0xba)
        return;
    if (!s->bluetooth_stage)
        for (unsigned i = 0; i < length + 2; ++i)
            f[4+i] ^= whitening[i % 16];
    if (le16(f + 4 + length) != crc16_x25(f + 4, length))
        return;
    length = handle(s, length);
    if (!length)
        return;
    put16(f + 2, length);
    /* 官方设备回复的两个字节为固定 0xffff，再与负载一起执行线路白化。 */
    put16(f + 4 + length, s->bluetooth_stage ? crc16_x25(f + 4,length) : 0xffff);
    if (!s->bluetooth_stage)
        for (unsigned i = 0; i < length + 2; ++i)
            f[4+i] ^= whitening[i % 16];
    f[6 + length] = 0xdc;
    f[7 + length] = 0xba;
    s->reply_length = length + 8u;
}
