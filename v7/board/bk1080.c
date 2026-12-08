#if K10_FEATURE_BK1080
#include "bk1080.h"
#include "receive_board.h"
#include "k10/board.h"
#include "k10/hal.h"
#include "k10/mmio.h"

enum {
    SCL = 1u << 8, SDA = 1u << 9, BUS = SCL | SDA,
    MODER = K10_GPIOB_BASE, OTYPER = MODER + 4u, PULL = MODER + 12u,
    IDR = MODER + 16u, RELEASE = MODER + 24u, LOW = MODER + 40u
};
enum { POWER = 2, CHANNEL = 3, CONFIG = 5, CALIBRATE = 25, OUTPUT = 4 };

static bool initialized, powered, previous_output, stop_failed;

static void lines(unsigned mask, bool high)
{
    mmio_write32(high ? RELEASE : LOW, mask);
    hal_delay_us(5);
}

static bool high(unsigned mask)
{
    return (mmio_read32(IDR) & mask) == mask;
}

static bool clock_high(void)
{
    lines(SCL, true);
    for (unsigned attempt = 0; attempt < 100u; ++attempt) {
        if (high(SCL))
            return true;
        hal_delay_us(5);
    }
    return false;
}

static bool send_byte(unsigned byte)
{
    for (unsigned bit = 0x80; bit; bit >>= 1) {
        lines(SDA, byte & bit);
        if (!clock_high())
            return false;
        lines(SCL, false);
    }
    lines(SDA, true);
    bool ack = clock_high() && !high(SDA);
    lines(SCL, false);
    return ack;
}

/* 0x080180A4/0x08018128：0x80 后跟寄存器地址及读写位。
 * 读操作直接在同一帧接收两个字节，首字节 ACK，末字节 NACK。 */
static bool transfer(unsigned index, uint16_t *value, bool read)
{
    lines(BUS, true);
    if (!high(BUS))
        return false;
    lines(SDA, false);
    lines(SCL, false);
    bool ok = send_byte(0x80) && send_byte(2u * index + read);
    if (ok && read) {
        uint16_t received = 0;
        for (unsigned i = 0; i < 2 && ok; ++i) {
            lines(SDA, true);
            for (unsigned bit = 0; bit < 8 && ok; ++bit) {
                ok = clock_high();
                received = (uint16_t)(received * 2u + high(SDA));
                lines(SCL, false);
            }
            lines(SDA, i != 0);
            ok = ok && clock_high();
            lines(SCL, false);
        }
        *value = received;
    } else if (ok) {
        ok = send_byte(*value >> 8) && send_byte(*value & 0xffu);
    }
    lines(SDA, false);
    bool stopped = clock_high();
    lines(BUS, true);
    return ok && stopped && high(BUS);
}

static bool write_register(unsigned index, uint16_t value)
{
    return transfer(index, &value, false);
}

bool bk1080_power_down(void)
{
    if (!powered)
        return true;
    if (stop_failed)
        bk4829_set_output(OUTPUT, true);
    bool ok = write_register(POWER, 0x0241);
    bk4829_set_output(OUTPUT, previous_output);
    powered = stop_failed = !ok;
    if (stop_failed)
        initialized = false;
    return ok;
}

bool bk1080_probe(void)
{
    mmio_modify32(K10_RCC_BASE + 0x34u, 0, 2u);
    (void)mmio_read32(K10_RCC_BASE + 0x34u);
    mmio_modify32(OTYPER, 0, BUS);
    lines(BUS, true);
    mmio_modify32(PULL, 0x000f0000, 0x00050000);
    mmio_modify32(MODER, 0x000f0000, 0x00050000);

    uint16_t id;
    return transfer(1, &id, true) && id == 0x1080;
}

static bool power_up(void)
{
    uint16_t outputs = bk4829_read_register(0x33);
    if (outputs == 0xffff)
        return false;
    previous_output = (outputs & (1u << 2)) != 0;
    bk4829_set_output(OUTPUT, true); /* 原厂 0x080186B0 经 REG33 bit 2 选择广播通路。 */
    if (!bk1080_probe()) {
        bk4829_set_output(OUTPUT, previous_output);
        initialized = false;
        return false;
    }
    powered = true;
    if (initialized) {
        if (!write_register(POWER, 0x0201))
            return false;
    } else {
        /* 原厂 8.01.49 在 0x0801E620 保存的广播寄存器初值。 */
        static const uint16_t initial[] = {
            0x0008, 0x1080, 0x0201, 0x0000, 0x40c0, 0x0a1f, 0x002e, 0x02ff,
            0x5b11, 0x0000, 0x411e, 0x0000, 0xce00, 0x0000, 0x0000, 0x1000,
            0x3197, 0x0000, 0x13ff, 0x9852, 0x0000, 0x0000, 0x0008, 0x0000,
            0x51e1, 0xa8bc, 0x2645, 0x00e4, 0x1cd8, 0x3a50, 0xeae0, 0x3000,
            0x0200, 0x0000
        };
        for (unsigned i = 0; i < sizeof initial / sizeof initial[0]; ++i)
            if (!write_register(i, initial[i]))
                return false;
        hal_delay_ms(250);
        if (!write_register(CALIBRATE, 0xa83c) || !write_register(CALIBRATE, 0xa8bc))
            return false;
        hal_delay_ms(60);
        initialized = true;
    }
    return write_register(CONFIG, 0x0a5f);
}

bool bk1080_tune(uint16_t frequency)
{
    if (frequency < 7600 || frequency > 10800)
        return false;
    uint16_t channel = frequency / 10u - 760u;
    if (stop_failed && !bk1080_power_down())
        return false;
    if ((powered || power_up()) && write_register(CHANNEL, channel)) {
        hal_delay_ms(10);
        if (write_register(CHANNEL, 0x8000 | channel))
            return true;
    }
    initialized = false;
    (void)bk1080_power_down();
    return false;
}

bool bk1080_seek_seed(struct bk1080_seek *seek, uint16_t frequency)
{
    uint16_t quality;
    if (!powered || !transfer(7, &quality, true))
        return false;
    seek->channel = frequency / 10u;
    seek->offset = quality >> 4;
    return true;
}

enum bk1080_station bk1080_seek_test(struct bk1080_seek *seek, uint16_t frequency, uint16_t minimum)
{
    struct bk1080_seek previous = *seek;
    uint16_t quality, status;
    if (!powered || !transfer(7, &quality, true))
        return BK1080_READ_FAILED;
    seek->channel = frequency / 10u;
    seek->offset = quality >> 4;
    if ((quality & 15u) < 2u)
        return BK1080_NO_STATION;
    if (!transfer(10, &status, true))
        return BK1080_READ_FAILED;
    if ((status & 0x1000u) || (status & 0xffu) < 10u ||
        (seek->offset >= 280u && seek->offset <= 3815u))
        return BK1080_NO_STATION;
    /* 原厂 0x08017F30 用有符号 12 位频偏筛除强台旁边的假台。 */
    unsigned low = minimum / 10u;
    if (seek->channel > low && seek->channel == previous.channel + 1u &&
        (previous.offset < 20u || previous.offset >= 2048u))
        return BK1080_NO_STATION;
    if (seek->channel >= low && seek->channel + 1u == previous.channel &&
        (previous.offset < 2048u || previous.offset > 4075u))
        return BK1080_NO_STATION;
    return BK1080_STATION;
}
#endif
