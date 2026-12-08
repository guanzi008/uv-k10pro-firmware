#include "crc32.h"
#include "cps_settings.h"
#include "settings_picture.h"
#include "settings.h"
#include "radio_memory.h"
#include "channels.h"
#include "receive_board.h"
#include "k10/nor_settings.h"
#include "k10/spi_nor.h"

#include <string.h>

enum { SECTOR = K10_SETTINGS_SECTOR, PAGE = K10_SETTINGS_PAGE, MAX_CHANGE = 16 };
enum { FM_BANK_BYTES = 2 * PAGE };
_Static_assert(K10_FM_STATE % PAGE == 0 && K10_FM_STATE % SECTOR + FM_BANK_BYTES <= SECTOR,
               "FM bank must occupy complete pages in one settings sector");
/* 图片与原目标各有 CRC；保留修改前的字段，掉电时可辨别许多第三方写入。 */
struct manifest {
    uint32_t magic, address, length, before, after;
    uint8_t old[MAX_CHANGE];
    uint32_t header_crc;
    uint8_t committed, started, done, reserved;
    /* 三扇区旧版事务格式到此为止。64 B 信道记录才存额外的修改前数据。 */
    uint8_t more_old[48];
    uint32_t more_crc;
    /* 公开 CPS 组以 128 B 为单位，扩展原 64 B 恢复记录。 */
    uint8_t last_old[64];
    uint32_t last_crc;
};
static const uint8_t owner[16] = "K10V7-SETTINGS2";
static const uint8_t memory_owner[16] = "K10V7-MEMORY-01";
static const uint32_t magic = UINT32_C(0xb715ca62);
static uint16_t requested_index[2];
static uint32_t requested_hz[2];
static uint8_t pending_sides, pending_main, pending_lock, pending_switches, switch_values;
/* 标记确实需要发布的 NOR 事务。PC 模式退出时据此刷新 RAM 中的活动设置。 */
static uint32_t settings_generation, general_generation;
uint32_t settings_write_generation(void) { return settings_generation; }
uint32_t settings_general_generation(void) { return general_generation; }

static uint16_t power_index[2];
static uint8_t pending_power, power_values[2];
static const uint8_t switch_offsets[] = {0x05, 0x1c, 0x27};

static bool erased(const uint8_t *bytes, unsigned count)
{
    while (count--)
        if (*bytes++ != 0xffu)
            return false;
    return true;
}

/* 返回 -1 表示 SPI 故障，0 是有内容，1 是全空。 */
static int blank(uint32_t address, unsigned length)
{
    uint8_t data[64];
    while (length) {
        unsigned n = length < sizeof data ? length : sizeof data;
        if (!spi_nor_read(address, data, n))
            return -1;
        if (!erased(data, n))
            return 0;
        length -= n;
        address += n;
    }
    return 1;
}

static bool erase_blank(uint32_t address)
{
    int empty = blank(address, SECTOR);
    return empty == 1 || (empty == 0 && nor_settings_erase(address) && blank(address, SECTOR) == 1);
}

static bool program(uint32_t address, const void *source, unsigned length)
{
    uint8_t check[PAGE];
    return length <= sizeof check && nor_settings_program(address, source, length) &&
           spi_nor_read(address, check, length) && !memcmp(check, source, length);
}

/* 稀疏镜像的全 FF 页不需要编程。每个非空页仍读回验证。 */
static bool program_image_page(uint32_t address, const uint8_t page[PAGE])
{
    return erased(page,PAGE) || program(address,page,PAGE);
}

static bool recover_memory(void);

static bool clear_stage(void)
{
    return erase_blank(K10_SETTINGS_IMAGE) && erase_blank(K10_SETTINGS_MANIFEST);
}

static bool owned(const uint8_t bytes[sizeof owner])
{
    return !memcmp(bytes, owner, sizeof owner);
}

static bool acquire(void)
{
    uint8_t bytes[sizeof owner];
    if (!spi_nor_read(K10_SETTINGS_OWNER, bytes, sizeof bytes))
        return false;
    if (owned(bytes))
        return true;
    /* 残缺签名与外部已有数据无法区分，保持只读。首次领用要求全部三个扇区为空。 */
    return erased(bytes, sizeof bytes) && blank(K10_SETTINGS_OWNER + sizeof bytes, 3u * SECTOR - sizeof bytes) == 1 &&
           program(K10_SETTINGS_OWNER, owner, sizeof owner);
}

/* 校验日志声明的精确字段和长度，防止损坏的日志恢复到其他区域。 */
static bool valid_patch(uint32_t address, unsigned length)
{
    if (length == PAGE && address >= K10_APRS_HISTORY && address < K10_SETTINGS_MESSAGES)
        return (address & (PAGE - 1u)) == 0;
    if (address == K10_FM_STATE && length == FM_BANK_BYTES)
        return true;
    if (address == K10_SETTINGS_RADIO && length == 1)
        return true;
    if (address == K10_PICTURE_BASE && length == K10_PICTURE_BYTES)
        return true;
    if (cps_config_group(address, length) != CPS_NO_GROUP || cps_phone_group(address,length) != CPS_NO_GROUP)
        return true;
    if (address >= K10_FM_STATE && address < K10_SETTINGS_RADIO + 2832u) {
        unsigned group = (address - K10_FM_STATE) / 512u;
        if (group > 3u)
            group = 3u;
        unsigned offset = address - radio_group_address(group);
        if (length == 16 && !offset)
            return true;
        if (length == 8 && offset >= 16u && offset < 16u + 8u * radio_slots(group) && !(offset & 7u))
            return true;
    }
    if (length == 1 && address % 64u == 0x10u &&
        (address < CHANNEL_COUNT * 64u ||
         (address >= K10_SETTINGS_VFO && address < K10_SETTINGS_VFO + 14u * 64u)))
        return true;
    if (length == 64 && address < CHANNEL_COUNT * 64u)
        return (address % 64u) == 0;
    if (length == 1 && address >= K10_SETTINGS_ATTRIBUTES && address < K10_SETTINGS_ATTRIBUTES + CHANNEL_COUNT)
        return true;
    if (address == K10_SETTINGS_BOOKMARKS)
        return length == 16;
    if (address == K10_SETTINGS_GENERAL)
        return length == 13 || length == 40;
    if (address == K10_SETTINGS_GENERAL + 0x22u && length == 1u)
        return true;
    return length == 4 && address >= K10_SETTINGS_VFO && address < K10_SETTINGS_VFO + 14u * 64u &&
           (address & 63u) == 0;
}

static bool range_crc(uint32_t address, unsigned length, uint32_t *sum)
{
    uint8_t scratch[PAGE];
    return nor_crc32(address, length, scratch, sizeof scratch, sum);
}

static bool sector_crc(uint32_t sector, uint32_t *sum)
{
    return range_crc(sector, SECTOR, sum);
}

static bool sector_matches(uint32_t base, uint32_t wanted)
{
    uint32_t actual;
    return sector_crc(base,&actual) && actual==wanted;
}

static bool write_marker(unsigned field)
{
    uint8_t value = 0;
    return program(K10_SETTINGS_MANIFEST + field, &value, 1);
}

static bool stage(struct manifest *m, const uint8_t *patch)
{
    uint8_t data[PAGE];
    unsigned sector = m->address & ~(SECTOR - 1u);
    unsigned within = m->address - sector;
    uint32_t before = UINT32_MAX, after = UINT32_MAX, old_pages = UINT32_MAX;
    for (unsigned offset = 0; offset < SECTOR; offset += sizeof data) {
        if (!spi_nor_read(sector + offset, data, sizeof data))
            return false;
        before = crc32_update(before, data, sizeof data);
        if (m->length >= PAGE && offset - within < m->length) {
            /* 历史槽和 FM 台表的旧页从日志第二页起连续存放。 */
            unsigned field = offset - within;
            old_pages = crc32_update(old_pages, data, PAGE);
            if (!program(K10_SETTINGS_MANIFEST + PAGE + field, data, PAGE))
                return false;
            memcpy(data, patch + field, PAGE);
        } else if (m->length <= 128u && within < offset + PAGE && within + m->length > offset) {
            /* 手机的第一行欢迎词和部分 24 字节联系人跨 256 B 页；两页仍属同一事务。 */
            unsigned start = within > offset ? within : offset;
            unsigned end = within + m->length < offset + PAGE ? within + m->length : offset + PAGE;
            for (unsigned pos = start; pos < end; ++pos) {
                unsigned field = pos - within;
                uint8_t old = data[pos-offset];
                if (field < sizeof m->old)
                    m->old[field] = old;
                else if (field < sizeof m->old + sizeof m->more_old)
                    m->more_old[field-sizeof m->old] = old;
                else
                    m->last_old[field-sizeof m->old-sizeof m->more_old] = old;
                data[pos-offset] = patch[field];
            }
        }
        after = crc32_update(after, data, sizeof data);
        if (!program_image_page(K10_SETTINGS_IMAGE+offset,data))
            return false;
    }
    m->before = ~before;
    m->after = ~after;
    if (m->length >= PAGE) {
        old_pages = ~old_pages;
        memcpy(m->old, &old_pages, sizeof old_pages);
    }
    return sector_matches(K10_SETTINGS_IMAGE,m->after);
}

/* 物理擦除可能仅将原扇区的部分零位置一；编程可能仅写入镜像的部分零位。
 * 同时不满足二者则存在独立修改或损坏，保护目标字节，留待处理。 */
static bool possible_torn_write(const struct manifest *m)
{
    uint32_t base = m->address & ~(SECTOR - 1u);
    unsigned within = m->address - base;
    bool erasing = true, programming = true;
    bool pages = m->length >= PAGE && m->length != K10_PICTURE_BYTES;
    uint8_t observed[64], image[64], picture_old[64];
    for (unsigned i = 0; i < SECTOR && (erasing || programming); i += sizeof image) {
        if (!spi_nor_read(base + i, observed, sizeof observed) ||
            !spi_nor_read(K10_SETTINGS_IMAGE + i, image, sizeof image))
            return false;
        if (pages && i - within < m->length) {
            if (!spi_nor_read(K10_SETTINGS_MANIFEST + PAGE + i - within, picture_old, sizeof picture_old))
                return false;
        } else if (m->length == K10_PICTURE_BYTES && i < K10_PICTURE_BYTES) {
            unsigned n = K10_PICTURE_BYTES - i;
            if (n > sizeof picture_old) n = sizeof picture_old;
            if (!spi_nor_read(K10_PICTURE_ORIGINAL+i,picture_old,n))
                return false;
        }
        for (unsigned j = 0; j < sizeof image; ++j) {
            unsigned pos = i + j;
            uint8_t old = image[j];
            if (pos >= within && pos - within < m->length) {
                unsigned field = pos - within;
                if (m->length == K10_PICTURE_BYTES || pages)
                    old = picture_old[j];
                else if (field < sizeof m->old)
                    old = m->old[field];
                else if (field < sizeof m->old + sizeof m->more_old)
                    old = m->more_old[field - sizeof m->old];
                else
                    old = m->last_old[field - sizeof m->old - sizeof m->more_old];
            }
            if ((old & observed[j]) != old)
                erasing = false;
            if ((image[j] & observed[j]) != image[j])
                programming = false;
        }
    }
    return erasing || programming;
}

/* 设置更新与复位都在验证完整镜像之后调用，用同一套擦写/逐页读回过程。 */
static bool install_sector_image(uint32_t sector,uint32_t expected)
{
    if (!nor_settings_erase(sector) || blank(sector, SECTOR) != 1)
        return false;
    uint8_t page[PAGE];
    for (unsigned offset = 0; offset < SECTOR; offset += sizeof page) {
        if (!spi_nor_read(K10_SETTINGS_IMAGE + offset, page, sizeof page))
            return false;
        if (!program_image_page(sector+offset,page))
            return false;
    }
    return sector_matches(sector,expected);
}

static bool finish(const struct manifest *m)
{
    uint32_t sector = m->address & ~(SECTOR - 1u), sum;
    if (!sector_crc(sector, &sum))
        return false;
    if (sum == m->after)
        return write_marker(offsetof(struct manifest, done));
    /* 已提交但尚未开始擦目标。其他固件随后改了此扇区时，放弃未执行的事务。 */
    if (m->started && sum != m->before)
        return write_marker(offsetof(struct manifest, done));
    if (!sector_matches(K10_SETTINGS_IMAGE,m->after) ||
        !possible_torn_write(m))
        return false;
    if (m->started && !write_marker(offsetof(struct manifest, started)))
        return false;
    return install_sector_image(sector,m->after) && write_marker(offsetof(struct manifest,done));
}

/* 原厂 0x0800658C 依次擦四个扇区。本事务只认可三个对齐的历史表首址。 */
static bool ring_manifest(const struct manifest *m)
{
    return m->length == K10_APRS_RING_BYTES && m->address >= K10_APRS_HISTORY &&
           m->address < K10_SETTINGS_MESSAGES && (m->address - K10_APRS_HISTORY) % K10_APRS_RING_BYTES == 0;
}

static bool finish_ring(struct manifest *m)
{
    uint8_t proof[offsetof(struct manifest, committed)];
    if (!spi_nor_read(K10_SETTINGS_IMAGE,proof,sizeof proof))
        return false;
    /* 清理完成的旧日志时先擦镜像再擦头。旧头部分擦回时不能重新执行清空。 */
    if (memcmp(proof,m,sizeof proof))
        return blank(K10_SETTINGS_IMAGE,SECTOR) == 1;
    for (unsigned i = 0; i < 4; ++i) {
        uint8_t bit = 1u << i;
        if (!(m->reserved & bit)) continue;
        uint32_t sector = m->address + i*SECTOR;
        if (m->started & bit) {
            uint32_t before, observed;
            memcpy(&before,m->old + 4u*i,4);
            if (!sector_crc(sector,&observed))
                return false;
            /* 关机期间若其他固件已经重写尚未开始的扇区，保留新的数据并结束旧请求。 */
            if (before != observed)
                return write_marker(offsetof(struct manifest, done));
            m->started &= (uint8_t)~bit;
            if (!program(K10_SETTINGS_MANIFEST + offsetof(struct manifest,started),&m->started,1))
                return false;
        }
        if (!erase_blank(sector)) return false;
        m->reserved &= (uint8_t)~bit;
        if (!program(K10_SETTINGS_MANIFEST + offsetof(struct manifest,reserved),&m->reserved,1))
            return false;
    }
    return write_marker(offsetof(struct manifest, done));
}

static bool recover_journal(void)
{
    uint8_t bytes[sizeof owner];
    if (spi_nor_capacity_bytes() < K10_SETTINGS_IMAGE + SECTOR)
        return false;
    if (!spi_nor_read(K10_SETTINGS_OWNER, bytes, sizeof bytes))
        return false;
    if (!owned(bytes))
        return true; /* 原厂或第三方占用的区域只读，保存请求会另行检查整段。 */
    struct manifest m;
    if (!spi_nor_read(K10_SETTINGS_MANIFEST, &m, offsetof(struct manifest, more_old)))
        return false;
    if (m.committed || !m.done)
        return true;
    bool valid = m.magic == magic && m.header_crc == crc32_bytes((const uint8_t *)&m,offsetof(struct manifest,header_crc));
    if (valid && ring_manifest(&m))
        return finish_ring(&m);
    if (!valid || !valid_patch(m.address, m.length)) {
        /* 事务头的清理在镜像完全擦净之后。若镜像仍有内容，保留事务现场。 */
        return blank(K10_SETTINGS_IMAGE, SECTOR) == 1;
    }
    if ((m.length == 1 && m.address >= K10_SETTINGS_ATTRIBUTES &&
         m.address < K10_SETTINGS_ATTRIBUTES + CHANNEL_COUNT) ||
        (m.length == 64 && m.address < CHANNEL_COUNT*64u) || m.length == K10_PICTURE_BYTES) {
        uint8_t extension[sizeof memory_owner];
        if (!spi_nor_read(K10_SETTINGS_OWNER + 16u, extension, sizeof extension) ||
            memcmp(extension, memory_owner, sizeof extension))
            return false;
    }
    if (m.length >= PAGE) {
        uint32_t crc[2], observed;
        memcpy(crc, m.old, sizeof crc);
        if (m.length == K10_PICTURE_BYTES) {
            if (!settings_picture_sources(crc[0], crc[1]))
                return false;
        } else if (!range_crc(K10_SETTINGS_MANIFEST + PAGE, m.length, &observed) || observed != crc[0]) {
            return false;
        }
    } else {
        if (m.length > sizeof m.old &&
            (!spi_nor_read(K10_SETTINGS_MANIFEST + offsetof(struct manifest, more_old), m.more_old,
                           sizeof m.more_old + sizeof m.more_crc) ||
             m.more_crc != crc32_bytes(m.more_old,sizeof m.more_old)))
            return false;
        if (m.length > 64u &&
            (!spi_nor_read(K10_SETTINGS_MANIFEST + offsetof(struct manifest, last_old), m.last_old,
                           sizeof m.last_old + sizeof m.last_crc) ||
             m.last_crc != crc32_bytes(m.last_old,sizeof m.last_old)))
            return false;
    }
    /* 清理已完成的旧事务时突然掉电，标记擦回全一或部分一。镜像已清除。 */
    int empty = blank(K10_SETTINGS_IMAGE, SECTOR);
    if (empty < 0)
        return false;
    if (empty) {
        uint32_t sum;
        return sector_crc(m.address & ~(SECTOR - 1u), &sum) &&
               (sum == m.after || (m.started && sum == m.before));
    }
    return finish(&m);
}

bool settings_clear_aprs_ring(unsigned ring)
{
    if (ring >= 3 || !settings_recover_committed())
        return false;
    struct manifest m;
    memset(&m,0xff,sizeof m);
    m.magic = magic;
    m.length = K10_APRS_RING_BYTES;
    m.address = K10_APRS_HISTORY + ring*K10_APRS_RING_BYTES;
    int empty = blank(m.address,m.length);
    if (empty != 0) return empty == 1;
    if (!acquire() || !clear_stage())
        return false;
    for (unsigned i = 0; i < 4; ++i) {
        uint32_t crc;
        if (!sector_crc(m.address + i*SECTOR,&crc)) return false;
        memcpy(m.old+4u*i,&crc,4);
    }
    m.header_crc = crc32_bytes((const uint8_t *)&m,offsetof(struct manifest,header_crc));
    unsigned size = offsetof(struct manifest,committed);
    if (!program(K10_SETTINGS_IMAGE,&m,size) || !program(K10_SETTINGS_MANIFEST,&m,size))
        return false;
    return write_marker(offsetof(struct manifest,committed)) && finish_ring(&m);
}

static bool update(uint32_t address, const uint8_t *patch, unsigned length)
{
    struct manifest m;
    uint8_t current[128];
    if (!valid_patch(address, length))
        return false;
    if (length <= sizeof current) {
        if (!spi_nor_read(address, current, length))
            return false;
        if (!memcmp(patch, current, length))
            return true;
    } else if (length != PAGE && length != FM_BANK_BYTES)
        return false;
    if (!acquire() || !clear_stage())
        return false;
    memset(&m, 0xff, sizeof m);
    m.magic = magic;
    m.address = address;
    m.length = length;
    if (!stage(&m, patch))
        return false;
    m.header_crc = crc32_bytes((const uint8_t *)&m,offsetof(struct manifest, header_crc));
    if (length <= sizeof current) {
        if (length > sizeof m.old) {
            m.more_crc = crc32_bytes(m.more_old,sizeof m.more_old);
            if (!program(K10_SETTINGS_MANIFEST + offsetof(struct manifest, more_old), m.more_old,
                         sizeof m.more_old + sizeof m.more_crc))
                return false;
        }
        if (length > 64u) {
            m.last_crc = crc32_bytes(m.last_old,sizeof m.last_old);
            if (!program(K10_SETTINGS_MANIFEST + offsetof(struct manifest, last_old), m.last_old,
                         sizeof m.last_old + sizeof m.last_crc))
                return false;
        }
    }
    if (!program(K10_SETTINGS_MANIFEST, &m, offsetof(struct manifest, committed)))
        return false;
    /* 提交标记的写入如被中断，重启后可能恢复该事务，退出页面时也重载。 */
    ++settings_generation;
    if ((address & ~(SECTOR - 1u)) == K10_SETTINGS_GENERAL)
        ++general_generation;
    return write_marker(offsetof(struct manifest, committed)) && finish(&m);
}

bool settings_aprs_history_page(uint32_t address, const uint8_t data[256])
{
    if (!valid_patch(address, PAGE) || (data[3] & 0x80u) || !settings_recover_committed())
        return false;
    int empty = blank(address, PAGE);
    if (empty < 0)
        return false;
    if (empty) {
        /* 首次使用的槽不擦扇区。先验正文、再验序号，最后只将序号 bit31 清零发布。 */
        uint8_t seq[4];
        memcpy(seq, data, sizeof seq);
        seq[3] |= 0x80u;
        return program(address + 4, data + 4, PAGE - 4) && program(address, seq, sizeof seq) &&
               program(address + 3, data + 3, 1);
    }
    return update(address, data, PAGE);
}

bool settings_recover_committed(void)
{
    return recover_journal() && recover_memory();
}

/* 原厂 0x0800F990 从此字节加载 1–10 秒双守候回复时长。 */
bool settings_watch_hold(uint8_t seconds)
{
    return seconds >= 1u && seconds <= 10u && settings_recover_committed() &&
           update(K10_SETTINGS_GENERAL + 0x22u, &seconds, 1u);
}

bool settings_recover(void)
{
    /* 此入口用于开机。掉电前未释放的按键尚未提交。 */
    pending_main = pending_sides = pending_lock = pending_switches = switch_values = pending_power = 0;
    return settings_recover_committed();
}

bool settings_fm_preset(uint8_t index, uint16_t frequency)
{
    struct radio_station station = {.frequency = frequency * 1000u, .reserved = 0xff};
    return settings_radio_preset(0, index, &station);
}

bool settings_radio_band(uint8_t group)
{
    return group <= 3u && settings_recover_committed() && update(K10_SETTINGS_RADIO, &group, 1);
}

static bool valid_station(unsigned group, const struct radio_station *station)
{
    return radio_frequency_valid(group, station->frequency) &&
           (group ? station->demod >= 1 && station->demod <= 3 : !station->demod);
}

bool settings_radio_preset(unsigned group, unsigned index, const struct radio_station *station)
{
    if (index >= radio_slots(group) || !valid_station(group, station))
        return false;
    uint32_t address = radio_group_address(group) + 16u + 8u * index;
    struct radio_station slot = *station;
    if (!settings_recover_committed() ||
        (group && !spi_nor_read(address + 5u, &slot.reserved, 1)))
        return false;
    return update(address, (const uint8_t *)&slot, sizeof slot);
}

bool settings_radio_selection(unsigned group, bool memory, unsigned index, const struct radio_station *vfo)
{
    if (group > 3 || index >= radio_slots(group) || (vfo && !valid_station(group, vfo)))
        return false;
    uint32_t address = radio_group_address(group);
    uint8_t header[16];
    if (!settings_recover_committed() || !spi_nor_read(address, header, sizeof header))
        return false;
    header[0] = memory;
    header[1] = index;
    if (vfo) {
        memcpy(header + 8, &vfo->frequency, 4);
        header[12] = vfo->demod;
        if (group)
            memcpy(header + 14, &vfo->bfo, 2);
    }
    return update(address, header, sizeof header);
}

bool settings_fm_state(bool memory, uint8_t index, uint16_t vfo)
{
    struct radio_station station = {.frequency = vfo * 1000u};
    return settings_radio_selection(0, memory, index, &station);
}

#if K10_HAS_FM_RADIO
bool settings_fm_scan(const uint16_t *frequencies, unsigned count, uint16_t vfo)
{
    struct {
        uint8_t header[16];
        struct radio_station slots[K10_FM_PRESET_COUNT];
        uint8_t reserved[FM_BANK_BYTES - 16u - 8u * K10_FM_PRESET_COUNT];
    } bank;
    _Static_assert(sizeof bank == FM_BANK_BYTES, "FM bank layout");
    uint32_t word = vfo * 1000u;
    if (count > K10_FM_PRESET_COUNT || !radio_frequency_valid(0, word) || !settings_recover_committed() ||
        !spi_nor_read(K10_FM_STATE, (uint8_t *)&bank, sizeof bank))
        return false;
    bank.header[0] = count != 0;
    bank.header[1] = 0;
    memcpy(bank.header + 8, &word, sizeof word);
    bank.header[12] = 0;
    memset(bank.slots, 0xff, sizeof bank.slots);
    for (unsigned i = 0; i < count; ++i) {
        struct radio_station station = {.frequency = frequencies[i] * 1000u};
        if (!valid_station(0, &station))
            return false;
        bank.slots[i] = station;
    }
    return update(K10_FM_STATE, (const uint8_t *)&bank, sizeof bank);
}
#endif

void settings_choose(unsigned side, uint16_t index, uint32_t nominal_hz)
{
    if (side > 1)
        return;
    requested_hz[side] = 0;
    if (index == VFO_INDEX) {
        unsigned band = bk4829_stock_band(nominal_hz);
        if (band >= BK4829_STOCK_BANDS) {
            pending_sides &= ~(1u << side);
            return;
        }
        index = CHANNEL_COUNT + band;
        requested_hz[side] = nominal_hz;
    }
    if (index >= WEATHER_FIRST + WEATHER_COUNT)
        return;
    requested_index[side] = index;
    pending_sides |= 1u << side;
}

void settings_main_side(unsigned side)
{
    if (side <= 1)
        pending_main = (uint8_t)(side + 1u);
}

void settings_key_lock(bool on)
{
    /* 0 是没有待保存的操作，1 和 2 对应明确的解锁与锁定。 */
    pending_lock = on ? 2u : 1u;
}

bool settings_general_switch(uint8_t offset, bool on)
{
    for (unsigned i = 0; i < sizeof switch_offsets; ++i) {
        if (switch_offsets[i] == offset) {
            uint8_t bit = 1u << i;
            pending_switches |= bit;
            switch_values = (switch_values & ~bit) | (on ? bit : 0);
            return true;
        }
    }
    return false;
}

bool settings_channel_power(unsigned side, uint16_t index, uint8_t power)
{
    if (side > 1 || index >= CHANNEL_COUNT + BK4829_STOCK_BANDS || power > 2)
        return false;
    if (power == 2) {
        uint8_t available;
        if (!spi_nor_read(0x1b000u, &available, 1) || available != 1)
            return false;
    }
    power_index[side] = index;
    power_values[side] = power;
    pending_power |= 1u << side;
    return true;
}

static void put16(uint8_t *p, uint16_t value)
{
    p[0] = (uint8_t)value;
    p[1] = (uint8_t)(value >> 8);
}

bool settings_flush(void)
{
    if (!pending_main && !pending_sides && !pending_lock && !pending_switches && !pending_power)
        return true;
    if (!settings_recover_committed())
        return false;
    /* 在写第一条记录前读验本次所有地址。VFO 改频仅用已分配的原厂 A/B 记录。
     * 同一次释放可能带有多个请求，先存频率再发布引用该 VFO 的书签。 */
    uint8_t book[16], general[40];
    unsigned general_bytes = pending_switches ? sizeof general : 13u;
    if (((pending_main || pending_lock || pending_switches) && !spi_nor_read(K10_SETTINGS_GENERAL, general, general_bytes)) ||
        (pending_sides && !spi_nor_read(K10_SETTINGS_BOOKMARKS, book, sizeof book)))
        return false;
    uint32_t vfo_address[2] = {0}, power_address[2] = {0};
    for (unsigned side = 0; side < 2; ++side) {
        if (!(pending_power & (1u << side)))
            continue;
        uint16_t index = power_index[side];
        uint8_t attr, old;
        unsigned addr = index < CHANNEL_COUNT ? index * 64u :
            K10_SETTINGS_VFO + (index - CHANNEL_COUNT) * 128u + side * 64u;
        addr += 0x10u;
        if (!spi_nor_read(K10_SETTINGS_ATTRIBUTES + index, &attr, 1) ||
            (attr & 15u) >= BK4829_STOCK_BANDS || !valid_patch(addr, 1) || !spi_nor_read(addr, &old, 1))
            return false;
        power_address[side] = addr;
    }
    for (unsigned side = 0; side < 2; ++side) {
        if (!(pending_sides & (1u << side)))
            continue;
        uint16_t index = requested_index[side];
        unsigned kind = index < CHANNEL_COUNT ? 8u : index < WEATHER_FIRST ? 4u : 12u;
        put16(book + 2u * side, index);
        put16(book + kind + 2u * side, index);
        if (requested_hz[side]) {
            uint32_t old;
            uint8_t attribute;
            uint32_t addr = K10_SETTINGS_VFO + (index - CHANNEL_COUNT) * 128u + side * 64u;
            if (!valid_patch(addr, sizeof old) || !spi_nor_read(addr, &old, sizeof old) ||
                old == UINT32_MAX || !spi_nor_read(0x11000u + index, &attribute, sizeof attribute) ||
                attribute == 0xffu)
                return false;
            vfo_address[side] = addr;
        }
    }
    for (unsigned side = 0; side < 2; ++side) {
        if (vfo_address[side]) {
            uint32_t word = (requested_hz[side] + 5u) / 10u;
            if (!update(vfo_address[side], (const uint8_t *)&word, sizeof word))
                return false;
        }
    }
    for (unsigned side = 0; side < 2; ++side) {
        if (power_address[side] && !update(power_address[side], &power_values[side], 1))
            return false;
        pending_power &= ~(1u << side);
    }
    if (pending_sides && !update(K10_SETTINGS_BOOKMARKS, book, sizeof book))
        return false;
    pending_sides = 0;
    if (pending_main) {
        if (general[12] == 1 || general[12] == 2)
            general[12] = pending_main;
        else
            general[12] = 0;
        general[0] = pending_main - 1u; /* 0x08006BB2 使通用主侧与双守候选侧保持一致。 */
    }
    if (pending_lock)
        general[4] = pending_lock - 1u;
    for (unsigned i = 0; i < sizeof switch_offsets; ++i)
        if (pending_switches & (1u << i))
            general[switch_offsets[i]] = (switch_values >> i) & 1u;
    if (pending_main || pending_lock || pending_switches) {
        if (!update(K10_SETTINGS_GENERAL, general, general_bytes))
            return false;
        pending_main = pending_lock = pending_switches = 0;
    }
    return true;
}

/* 四扇区扩展只在第一次编辑信道时领取。已有三扇区日志可以继续只保存书签。 */
static bool memory_owned(bool claim, bool *available)
{
    uint8_t signatures[32];
    *available = false;
    if (spi_nor_capacity_bytes() < K10_SETTINGS_MEMORY + SECTOR ||
        !spi_nor_read(K10_SETTINGS_OWNER, signatures, sizeof signatures))
        return false;
    if (owned(signatures) && !memcmp(signatures + 16, memory_owner, sizeof memory_owner)) {
        *available = true;
        return true;
    }
    if (!claim)
        return true;
    if (!erased(signatures + 16, sizeof memory_owner) || blank(K10_SETTINGS_MEMORY, SECTOR) != 1 ||
        !acquire() || !program(K10_SETTINGS_OWNER + 16u, memory_owner, sizeof memory_owner))
        return false;
    *available = true;
    return true;
}

struct memory_action {
    uint32_t tag, old_crc;
    uint16_t index;
    uint8_t old_attr, new_attr;
    uint8_t record[64];
    uint32_t crc;
    uint8_t committed, done;
};
static const uint32_t memory_tag = UINT32_C(0xc914e7a6);

static bool action_marker(unsigned offset)
{
    uint8_t value = 0;
    return program(K10_SETTINGS_MEMORY + offset, &value, 1u);
}

/* 先恢复内部整扇区操作，再完成成对记录和属性。若第三方改过这些字段，保留其选择。 */
static bool complete_memory(const struct memory_action *action)
{
    uint32_t addr = action->index * 64u;
    uint8_t record[64], attribute;
    if (!spi_nor_read(addr, record, sizeof record) ||
        !spi_nor_read(K10_SETTINGS_ATTRIBUTES + action->index, &attribute, 1u))
        return false;
    bool changed = memcmp(record, action->record, sizeof record) != 0;
    if ((attribute != action->old_attr && attribute != action->new_attr) ||
        (changed && action->old_crc != crc32_bytes(record,sizeof record)))
        return action_marker(offsetof(struct memory_action, done));
    if (changed && !update(addr, action->record, sizeof record))
        return false;
    if (!update(K10_SETTINGS_ATTRIBUTES + action->index, &action->new_attr, 1))
        return false;
    channels_invalidate_attributes();
    return action_marker(offsetof(struct memory_action, done));
}

#include "reset_job.h"

static bool recover_memory(void)
{
    bool available;
    if (!memory_owned(false, &available))
        return false;
    if (!available)
        return true;
    struct memory_action action;
    if (!spi_nor_read(K10_SETTINGS_MEMORY, &action, sizeof action))
        return false;
    if (action.committed || !action.done)
        return true;
    if (action.tag == RESET_TAG) {
        struct reset_job job;
        return spi_nor_read(K10_SETTINGS_MEMORY,&job,sizeof job) && resume_reset(&job);
    }
    if (action.tag == K10_PICTURE_JOB)
        return settings_picture_resume();
    if (action.tag != memory_tag || action.index >= CHANNEL_COUNT || (action.new_attr & 15u) >= BK4829_STOCK_BANDS ||
        ((action.new_attr & 0xf0u) && (action.old_attr == 0xffu || ((action.old_attr ^ action.new_attr) & 0xf0u))) ||
        action.crc != crc32_bytes((const uint8_t *)&action,offsetof(struct memory_action, crc)))
        return false;
    return complete_memory(&action);
}

static bool commit_channel(struct memory_action *action)
{
    if (action->old_attr == action->new_attr &&
        action->old_crc == crc32_bytes(action->record,sizeof action->record))
        return true;
    bool available;
    if (!memory_owned(true, &available) || !available || !erase_blank(K10_SETTINGS_MEMORY))
        return false;
    action->crc = crc32_bytes((const uint8_t *)action,offsetof(struct memory_action, crc));
    if (!program(K10_SETTINGS_MEMORY, action, offsetof(struct memory_action, committed)))
        return false;
    /* 外层关联事务一经提交，可能还需在退出 PC 页时恢复其两个目标。 */
    ++settings_generation;
    return action_marker(offsetof(struct memory_action, committed)) && complete_memory(action);
}

bool settings_save_memory(unsigned side, uint16_t source_index, const struct channel *channel, uint16_t destination)
{
    if (!channel || side > 1 || destination >= CHANNEL_COUNT || channel_is_weather(source_index) ||
        !settings_recover_committed())
        return false;
    bool vfo = source_index == VFO_INDEX;
    uint32_t base_hz = channel_base_frequency(channel);
    unsigned band = bk4829_stock_band(base_hz);
    if (band >= BK4829_STOCK_BANDS || (!vfo && source_index >= CHANNEL_COUNT))
        return false;
    uint16_t lookup = vfo ? CHANNEL_COUNT + band : source_index;
    uint32_t src = vfo ? K10_SETTINGS_VFO + band * 128u + side * 64u : source_index * 64u;
    uint8_t data[64], attr;
    if (!spi_nor_read(src, data, sizeof data) || !spi_nor_read(K10_SETTINGS_ATTRIBUTES + lookup, &attr, 1u) ||
        (attr & 15u) >= BK4829_STOCK_BANDS)
        return false;
    /* 已存在目标若含无法判明的配置，直接用另一个信道覆盖会改变其发射参数。
     * 同源覆盖与空槽复制都能完整保留原配置，其他覆盖只修改接收字段。 */
    struct memory_action action;
    memset(&action, 0xff, sizeof action);
    action.tag = memory_tag;
    action.index = destination;
    action.new_attr = (uint8_t)(attr & 15u);
    if (!spi_nor_read(K10_SETTINGS_ATTRIBUTES + destination, &action.old_attr, 1u) ||
        !spi_nor_read(destination * 64u, action.record, sizeof action.record))
        return false;
    action.old_crc = crc32_bytes(action.record,sizeof action.record);
    if ((action.old_attr & 15u) >= BK4829_STOCK_BANDS || (!vfo && source_index == destination)) {
        memcpy(action.record, data, sizeof data);
    } else {
        /* 只从源复制已核实的带宽、步进、解调、静噪和显示名称。异频、亚音等耦合
         * 接收和上行的字段沿用目标配置，再次调谐可能按目标的反向设置解释频率。 */
        if (action.record[0x12] == 1u || data[0x12] == 1u)
            return false;
        action.record[0x0d] = data[0x0d];
        action.record[0x0e] = data[0x0e];
        action.record[0x17] = data[0x17];
        memcpy(action.record + 0x18u, data + 0x18u, CHANNEL_NAME_BYTES);
    }
    uint32_t units = (base_hz + 5u) / 10u;
    memcpy(action.record, &units, sizeof units);
    if (channel->audio <= CHANNEL_CW)
        action.record[0x15] = (uint8_t)channel->audio;
    return commit_channel(&action);
}

bool settings_delete_memory(uint16_t destination)
{
    if (destination >= CHANNEL_COUNT || !settings_recover_committed())
        return false;
    uint8_t attribute;
    uint32_t address = K10_SETTINGS_ATTRIBUTES + destination;
    if (!spi_nor_read(address, &attribute, 1u))
        return false;
    if (attribute == 0xffu)
        return true;
    bool available;
    attribute = 0xff;
    if (!memory_owned(true, &available) || !available || !update(address, &attribute, 1u))
        return false;
    channels_invalidate_attributes();
    return true;
}

bool settings_edit_memory_record(uint16_t index, const uint8_t data[64])
{
    /* 同一记忆槽的菜单编辑保留原频率和独立属性字节（包括其高四位）。 */
    uint8_t previous[64], attribute;
    uint32_t addr = 64u * index;
    if (index >= CHANNEL_COUNT || !settings_recover_committed() ||
        !spi_nor_read(K10_SETTINGS_ATTRIBUTES + index, &attribute, 1u) ||
        (attribute & 15u) >= BK4829_STOCK_BANDS || !spi_nor_read(addr, previous, sizeof previous))
        return false;
    if (memcmp(data, previous, 4) || memcmp(data + 48, previous + 48, 12) ||
        memcmp(data + 62, previous + 62, 2))
        return false;
    return update(addr, data, sizeof previous);
}

/* 普通 CPS 导入可以改变标称频率，记录和频段属性使用同一可恢复事务。 */
bool settings_import_channel(uint16_t index, const uint8_t data[64])
{
    uint32_t units;
    memcpy(&units, data, sizeof units);
    if (index >= CHANNEL_COUNT || units < 2500000u || units > 58000000u ||
        !settings_recover_committed())
        return false;
    unsigned band = bk4829_stock_band(units * 10u);
    if (band >= BK4829_STOCK_BANDS)
        return false;
    struct memory_action action;
    memset(&action, 0xff, sizeof action);
    action.tag = memory_tag;
    action.index = index;
    action.new_attr = (uint8_t)band;
    if (!spi_nor_read(index * 64u, action.record, sizeof action.record) ||
        !spi_nor_read(K10_SETTINGS_ATTRIBUTES + index, &action.old_attr, 1u))
        return false;
    /* 记录包只携带频率。已有槽的其他属性位由独立属性表拥有。 */
    if ((action.old_attr & 15u) < BK4829_STOCK_BANDS)
        action.new_attr |= action.old_attr & 0xf0u;
    action.old_crc = crc32_bytes(action.record,sizeof action.record);
    if (memcmp(action.record + 48, data + 48, 12) || memcmp(action.record + 62, data + 62, 2)) {
        /* CPS 在全新擦除槽中可给预留位填零；已有记录不接受改变预留位的操作。 */
        if (action.old_attr != 0xff || !erased(action.record, sizeof action.record))
            return false;
        for (unsigned i = 48; i < 64; ++i)
            if (i != 60 && i != 61 && data[i] != 0 && data[i] != 0xff)
                return false;
        memcpy(action.record + 48, data + 48, 16);
    }
    memcpy(action.record, data, 48u);
    memcpy(action.record + 60u, data + 60u, 2u);
    return commit_channel(&action);
}

bool settings_import_public(uint32_t address, const uint8_t *data, unsigned count)
{
    enum cps_group group = cps_config_group(address, count);
    if (group == CPS_NO_GROUP)
        group = cps_phone_group(address, count);
    uint8_t old[128];
    if (group == CPS_NO_GROUP || !settings_recover_committed() || !spi_nor_read(address, old, count))
        return false;
    if (!memcmp(data, old, count))
        return true;
    return cps_fields_valid(group, address, data, old, count) && update(address, data, count);
}

bool settings_read_public(uint32_t address, uint8_t *data, unsigned count)
{
    enum cps_group group = cps_config_group(address, count);
    if (group == CPS_NO_GROUP)
        group = cps_phone_group(address,count);
    return group != CPS_NO_GROUP && spi_nor_read(address, data, count) &&
           cps_fields_readable(group, address, data, count);
}

void settings_picture_will_publish(void) { ++settings_generation; }

bool settings_picture_workspace(bool claim)
{
    bool available;
    return memory_owned(claim,&available) && available;
}

/* 复用完整扇区镜像，第四个已登记扇区同时保留新图及旧图。 */
bool settings_picture_publish(uint32_t before_picture,uint32_t after_picture)
{
    if (!settings_picture_sources(before_picture,after_picture) ||
        !clear_stage())
        return false;
    struct manifest m;
    memset(&m,0xff,sizeof m);
    m.magic = magic;
    m.address = K10_PICTURE_BASE;
    m.length = K10_PICTURE_BYTES;
    uint32_t crc[2] = {before_picture,after_picture};
    memcpy(m.old,crc,sizeof crc);
    uint8_t page[PAGE];
    uint32_t before = UINT32_MAX, after = UINT32_MAX;
    for (unsigned offset = 0; offset < SECTOR; offset += PAGE) {
        if (!spi_nor_read(K10_PICTURE_BASE+offset,page,PAGE))
            return false;
        before = crc32_update(before,page,PAGE);
        if (offset < K10_PICTURE_BYTES) {
            unsigned n = K10_PICTURE_BYTES-offset;
            if (n > PAGE) n = PAGE;
            if (!spi_nor_read(K10_PICTURE_INCOMING+offset,page,n))
                return false;
        }
        after = crc32_update(after,page,PAGE);
        if (!program_image_page(K10_SETTINGS_IMAGE+offset,page))
            return false;
    }
    m.before = ~before;
    m.after = ~after;
    if (!sector_matches(K10_SETTINGS_IMAGE,m.after))
        return false;
    m.header_crc = crc32_bytes((const uint8_t *)&m,offsetof(struct manifest,header_crc));
    if (!program(K10_SETTINGS_MANIFEST,&m,offsetof(struct manifest,committed)))
        return false;
    ++settings_generation;
    return write_marker(offsetof(struct manifest,committed)) && finish(&m);
}
