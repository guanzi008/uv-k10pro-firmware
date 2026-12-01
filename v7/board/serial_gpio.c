#include "serial_gpio.h"
#include "k10/board.h"
#include "k10/mmio.h"

enum { MODE, TYPE, SPEED, PULL, AF };
struct field { uint8_t offset, shift, mask, serial; };
static const struct field fields[2][5] = {
    {{0,18,3,2},{4,9,1,0},{8,18,3,3},{12,18,3,1},{0x24,4,15,1}},
    {{0,22,3,2},{4,11,1,0},{8,22,3,3},{12,22,3,1},{0x24,12,15,4}}
};
static const uint8_t orders[][5] = {
    {MODE,AF,TYPE,SPEED,PULL}, {TYPE,SPEED,PULL,AF,MODE},
    {MODE,TYPE,SPEED,PULL,AF}, {AF,TYPE,SPEED,PULL,MODE}
};

void serial_gpio_set(enum serial_pin pin, uint8_t saved[5], bool enable)
{
    uintptr_t base = pin == GNSS_TX_PA9 ? K10_GPIOA_BASE : K10_GPIOB_BASE;
    if (enable) {
        const uint8_t *order = orders[pin == GNSS_TX_PA9 ? 0 : 2];
        for (unsigned i = 0; i < 5; ++i) {
            unsigned id = order[i];
            const struct field *f = &fields[pin][id];
            saved[id] = (mmio_read32(base + f->offset) >> f->shift) & f->mask;
        }
    }
    /* PA9 结束命令时先退复用模式；PB11 的串口已停，最后归还模式。 */
    const uint8_t *order = orders[pin == GNSS_TX_PA9 ? (enable ? 1 : 0) : (enable ? 3 : 1)];
    for (unsigned i = 0; i < 5; ++i) {
        unsigned id = order[i];
        const struct field *f = &fields[pin][id];
        unsigned value = enable ? f->serial : saved[id];
        mmio_modify32(base + f->offset, (uint32_t)f->mask << f->shift, value << f->shift);
    }
}
