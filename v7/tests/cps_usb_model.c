/* 主机侧寄存器模型。同一正式 CPS 源文件只替换寄存器和时钟边界。 */
#include <assert.h>
#include <stdbool.h>
#include <stdint.h>
#include <string.h>

static uint32_t rcc_en, rcc_reset, rcc_apb2, speed = 48000000;
static uint8_t index_reg, global[16], epreg[4][32];
static uint8_t tx_fifo[4][64], rx_fifo[4][64], tx_n[4], rx_n[4], rx_i[4];
static bool tx_ready[4];
static uint8_t ep_address;
void usb_model_clock(unsigned hz) { speed = hz; }
bool hal_clock_known(void) { return speed != 0; }
uint32_t hal_clock_hz(void) { return speed; }
static uint8_t usb_read8(uintptr_t address)
{
    unsigned i = address - 0x40005c00;
    if (i >= 32) {
        unsigned ep = (i-32)/4;
        assert(ep < 4 && rx_i[ep] < rx_n[ep]);
        return rx_fifo[ep][rx_i[ep]++];
    }
    if (i < 16) {
        uint8_t v = global[i];
        if (i == 4 || i == 5 || i == 6)
            global[i] = 0;
        return v;
    }
    return i == 17 ? rx_n[0] : epreg[index_reg][i];
}
static uint16_t usb_read16(uintptr_t address)
{
    assert(address == 0x40005c1c && index_reg == 2);
    return rx_n[index_reg];
}
static void usb_write8(uintptr_t address, uint8_t value)
{
    unsigned i = address - 0x40005c00;
    if (i >= 32) {
        unsigned ep = (i-32)/4;
        assert(ep < 4 && tx_n[ep] < 64);
        tx_fifo[ep][tx_n[ep]++] = value;
    } else if (i < 16) {
        global[i] = value;
        if (i == 14) { assert(value < 4); index_reg = value; }
        if (i == 0) ep_address = value;
    } else if (i == 16) {
        assert(!index_reg);
        if (value & 0x40) { epreg[0][i] &= ~1u; rx_n[0] = rx_i[0] = 0; }
        if (value & 0x80) epreg[0][i] &= ~0x10u;
        if (value & 2) { epreg[0][i] |= 2; tx_ready[0] = true; }
        if (value & 0x20) epreg[0][i] |= 4;
    } else if (i == 21) {
        if (value & 8) { tx_n[index_reg] = 0; tx_ready[index_reg] = false; }
        epreg[index_reg][i] = value & 1;
        if (value & 1) tx_ready[index_reg] = true;
    } else if (i == 25) {
        if (!(value & 1)) { rx_n[index_reg] = rx_i[index_reg] = 0; }
        epreg[index_reg][i] = value & 1;
    } else epreg[index_reg][i] = value;
}
static uint32_t usb_read32(uintptr_t address)
{
    return address == 0x4002103c ? rcc_en : address == 0x40021040 ? rcc_apb2 : rcc_reset;
}
static void usb_modify32(uintptr_t address, uint32_t clear, uint32_t set)
{
    uint32_t *reg = address == 0x4002103c ? &rcc_en : address == 0x40021040 ? &rcc_apb2 : &rcc_reset;
    *reg = (*reg & ~clear) | set;
    if (address == 0x4002102c && set) {
        memset(global, 0, sizeof global);
        memset(epreg, 0, sizeof epreg);
        memset(tx_n, 0, sizeof tx_n);
        memset(rx_n, 0, sizeof rx_n);
        memset(tx_ready, 0, sizeof tx_ready);
    }
}

#define K10_MMIO_H
#define mmio_read8 usb_read8
#define mmio_read16 usb_read16
#define mmio_read32 usb_read32
#define mmio_modify32 usb_modify32
#define mmio_write8 usb_write8
#include "../board/cps_usb.c"

static _Alignas(struct usb_state) uint8_t workspace[512];
bool model_open(void) { return cps_usb_open(workspace); }
unsigned model_address(void) { return ep_address; }
void model_reset(void) { global[4] |= 4; cps_usb_poll(); }
void model_push(unsigned ep, const uint8_t *p, unsigned n)
{
    assert((ep == 0 || ep == 2) && n <= 64 && rx_n[ep] == 0);
    memcpy(rx_fifo[ep], p, n);
    rx_i[ep] = 0; rx_n[ep] = n;
    if (ep == 0) { epreg[0][16] |= 1; global[6] |= 1; }
    else { epreg[ep][25] |= 1; global[5] |= 1u << ep; }
    cps_usb_poll();
}
void model_status(void) { global[6] |= 1; cps_usb_poll(); }
int model_pop(unsigned ep, uint8_t *p)
{
    if (!tx_ready[ep]) return -1;
    unsigned n = tx_n[ep];
    memcpy(p, tx_fifo[ep], n);
    tx_n[ep] = 0; tx_ready[ep] = false;
    epreg[ep][ep ? 21 : 16] &= ep ? ~1u : ~2u;
    global[6] |= 1u << ep;
    cps_usb_poll();
    return (int)n;
}
