/* SPI2 电气边界模型，供 replay_settings.py 加载主机版正式 NOR 和设置代码。 */
#include "k10/board.h"
#include "k10/mmio.h"
#include "k10/nor_settings.h"
#include "k10/spi_nor.h"
#include "settings.h"
#include <assert.h>
#include <string.h>

uint8_t flash_model[K10_SETTINGS_MEMORY + K10_SETTINGS_SECTOR];
uint32_t op_addresses[256], op_commands[256];
unsigned op_count, trip, tear, read_fail, reads;
bool offline, protect;
static uint32_t now, busy_until, addr, bytes, gpio[16], rcc[32], spi[16];
static uint8_t opcode, reply, page[K10_SETTINGS_PAGE];
static bool cs, rx, wel;

uint32_t hal_millis(void) { return now / 1000u; }
void hal_delay_us(uint32_t us) { now += us; }

static uint32_t *reg_at(uintptr_t a)
{
    if (a >= K10_GPIOA_BASE && a < K10_GPIOA_BASE + sizeof gpio)
        return &gpio[(a - K10_GPIOA_BASE) / 4];
    if (a >= K10_RCC_BASE && a < K10_RCC_BASE + sizeof rcc)
        return &rcc[(a - K10_RCC_BASE) / 4];
    assert(a >= K10_SPI2_BASE && a < K10_SPI2_BASE + sizeof spi);
    return &spi[(a - K10_SPI2_BASE) / 4];
}

uint32_t mmio_read32(uintptr_t a)
{
    if (a == K10_SPI2_BASE + 8)
        return offline ? 0x20 : 2 | (rx ? 1 : 0);
    return *reg_at(a);
}

static void mutate(void)
{
    assert(wel && bytes >= 4 && op_count < 256);
    wel = false;
    op_addresses[op_count] = addr;
    op_commands[op_count++] = opcode;
    unsigned size = opcode == 0x20 ? K10_SETTINGS_SECTOR : bytes - 4;
    assert(size && addr + size <= sizeof flash_model);
    if (opcode == 0x20)
        assert(size == 4096 && !(addr & 4095));
    else
        assert((addr % K10_SETTINGS_PAGE) + size <= K10_SETTINGS_PAGE);
    for (unsigned i = 0; i < size; ++i) {
        unsigned mask = 0xffu;
        if (trip && op_count == trip) {
            offline = true;
            /* tear=0 在操作前断电，1 按字节/位部分完成，2 在操作完成后断电。 */
            mask = tear == 2 ? 255u : tear == 0 ? 0u : (i % 2 ? 0xa5u : 0x5au);
        }
        if (opcode == 0x20)
            flash_model[addr + i] |= mask;
        else
            flash_model[addr + i] &= (uint8_t)(page[i] | ~mask);
    }
    busy_until = now + (opcode == 0x20 ? 160000u : 2000u);
}

void mmio_write32(uintptr_t a, uint32_t v)
{
    if ((a == K10_GPIOA_BASE + 0x18 || a == K10_GPIOA_BASE + 0x28) && v == 8) {
        bool select = a == K10_GPIOA_BASE + 0x28;
        if (select) {
            assert(!cs);
            bytes = addr = 0;
        } else if (cs && !offline) {
            if (opcode == 0x06)
                wel = !protect;
            if (opcode == 0x20 || opcode == 0x02)
                mutate();
        }
        cs = select;
    }
    *reg_at(a) = v;
}

void mmio_write8(uintptr_t a, uint8_t value)
{
    assert(cs && !rx && a == K10_SPI2_BASE + 0x0c);
    reply = 0xff;
    if (!bytes) {
        opcode = value;
        assert(opcode == 0x06 || opcode == 0x05 || opcode == 0x02 || opcode == 0x03 ||
               opcode == 0x20 || opcode == 0x9f);
        if (opcode == 0x03 && ++reads == read_fail)
            offline = true;
    } else if (opcode == 0x9f) {
        const uint8_t id[] = {0x85, 0x60, 0x16};
        assert(bytes <= 3);
        reply = id[bytes - 1];
    } else if (opcode == 0x05) {
        reply = (now < busy_until ? 1u : 0u) | (wel ? 2u : 0u);
    } else if (bytes <= 3) {
        addr = addr << 8 | value;
    } else if (opcode == 0x03) {
        assert(addr + bytes - 4 < sizeof flash_model);
        reply = flash_model[addr + bytes - 4];
    } else {
        assert(opcode == 0x02 && bytes < 4 + K10_SETTINGS_PAGE);
        page[bytes - 4] = value;
    }
    ++bytes;
    rx = true;
}

uint8_t mmio_read8(uintptr_t a)
{
    assert(cs && rx && a == K10_SPI2_BASE + 0x0c);
    rx = false;
    return reply;
}

/* 主机 SPI 回放也处理七个工厂预置 VFO；ARM 回放单独核对正式边界函数。 */
static const uint32_t reset_bands[][2] = {
    {25000000,76000000},{108000000,135999900},{136000000,173999900},
    {174000000,349999900},{350000000,399999900},{400000000,469999900},{470000000,580000000}
};
bool bk4829_stock_limits(unsigned band,uint32_t *low,uint32_t *high)
{
    if (band>=7) return false;
    *low=reset_bands[band][0]; *high=reset_bands[band][1];
    return true;
}

unsigned bk4829_stock_band(uint32_t hz)
{
    for (unsigned i=0;i<7;++i)
        if (hz>=reset_bands[i][0] && hz<=reset_bands[i][1]) return i;
    return 7;
}

bool channels_band_table(uint8_t group,uint32_t *table)
{
    *table=0x19010;
    for (unsigned i=0; i<group && group<=8; ++i) {
        uint32_t base=0x1c000u+272u*i, signature;
        if (!spi_nor_read(base,&signature,4)) return false;
        if (signature!=0x5a5a9876u) break;
        if (i+1==group) *table=base+16u;
    }
    return true;
}

bool simulate_boot(void)
{
    cs = rx = offline = wel = protect = false;
    op_count = trip = read_fail = reads = 0;
    now = busy_until = 0;
    uint8_t id[3];
    return spi_nor_init() && spi_nor_read_jedec(id) && settings_recover();
}

/* 正式面板的缓存可见性另由 ARM 按键回放覆盖。 */
void channels_invalidate_attributes(void) {}

#include "channels.h"
bool simulate_save(unsigned side, uint16_t source, uint32_t hz, int32_t shift, uint16_t destination, unsigned audio)
{
    struct channel chan = {.hz = hz, .rx_shift_hz = shift, .audio = (enum channel_audio)audio};
    return settings_save_memory(side, source, &chan, destination);
}
