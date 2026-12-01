#include "cps_usb.h"
#include "cps_bluetooth.h"
#include "cps_protocol.h"
#include "settings.h"
#include "k10/hal.h"
#include "k10/mmio.h"

#include <stddef.h>
#include <string.h>

enum {
    USB = 0x40005c00, RCC_RESET = 0x4002102c, RCC_ENABLE = 0x4002103c, RCC_APB2_ENABLE = 0x40021040,
    USB_BIT = 1u << 23, ADDRESS = 0, POWER = 1, BUS_EVENT = 4, OUT_EVENT = 5, IN_EVENT = 6,
    BUS_MASK = 8, OUT_MASK = 9, IN_MASK = 10, INDEX = 14, CSR0 = 16, COUNT0 = 17,
    IN_CFG = 20, IN_CSR = 21, IN_MAX = 22, OUT_CFG = 24, OUT_CSR = 25, OUT_MAX = 26,
    OUT_COUNT = 28, FIFO = 32, PACKET = 64
};
static const uint8_t device[] = {18,1,0,2,0xef,2,1,64,0xb7,0x36,1,0,0,1,1,2,3,1};
static const uint8_t config[] = {
    9,2,75,0,2,1,0,0x80,50, 8,11,0,2,2,2,1,0, 9,4,0,0,1,2,2,1,2,
    5,0x24,0,0x10,1, 5,0x24,1,0,1, 4,0x24,2,2, 5,0x24,6,0,1,
    7,5,0x83,3,8,0,10, 9,4,1,0,2,10,0,0,0, 7,5,2,2,64,0,0, 7,5,0x81,2,64,0,0
};
static const char *const labels[] = {"", "QUANSHENG", "K8 CPS", "2025080801"};
static const uint8_t lang[] = {4,3,9,4}, zero[2] = {0}, default_line[] = {0,0x96,0,0,0,0,8};
struct usb_state {
    struct cps_stream stream;
    const uint8_t *control;
    unsigned remaining;
    uint8_t control_buffer[32], line[7], packet[PACKET];
    uint8_t rx_pos, rx_end, tx_pos, address_after_status, configured, line_pending, control_zlp, halted;
};
_Static_assert(sizeof(struct usb_state) <= CPS_TRANSPORT_BYTES, "超出接收工具共用区");
struct cps_page {
    uint32_t transport[CPS_TRANSPORT_BYTES / 4];
    uint32_t opening_generation, opening_general;
    bool using_bluetooth;
};
_Static_assert(sizeof(struct cps_page) == 512, "共用区须保持512字节");
static struct usb_state *u;
static struct cps_page *page(void) { return (struct cps_page *)(void *)u; }

static uint8_t reg(unsigned offset) { return mmio_read8(USB + offset); }
static void wr(unsigned offset, uint8_t v) { mmio_write8(USB + offset, v); }

static void fifo_in(unsigned ep, const uint8_t *bytes, unsigned count)
{
    while (count--)
        wr(FIFO + ep * 4, *bytes++);
}

static void fifo_out(unsigned ep, uint8_t *bytes, unsigned count)
{
    while (count--)
        *bytes++ = reg(FIFO + ep * 4);
}

static void reset_link(void)
{
    memset(u, 0, sizeof *u);
    memcpy(u->line, default_line, sizeof u->line);
    wr(INDEX, 0);
    wr(ADDRESS, 0);
    wr(POWER, reg(POWER) | 1u);
    wr(IN_MASK, 1);
    wr(OUT_MASK, 0);
}

static void start_usb(void)
{
    /* 原厂 0x0801B268 依次开启共用 SYSCFG 和 USB APB 时钟。 */
    mmio_modify32(RCC_APB2_ENABLE, 0, 1u);
    (void)mmio_read32(RCC_APB2_ENABLE);
    mmio_modify32(RCC_ENABLE, 0, USB_BIT);
    (void)mmio_read32(RCC_ENABLE);
    mmio_modify32(RCC_RESET, 0, USB_BIT);
    mmio_modify32(RCC_RESET, USB_BIT, 0);
    wr(BUS_MASK, 7);
    reset_link();
}

/* 全部中断状态由前台统一消费。保留原本的系统时钟和 NVIC 设置。 */
bool cps_usb_open(uint8_t workspace[512])
{
    if (u || !workspace || (uintptr_t)workspace % _Alignof(struct usb_state) ||
        !hal_clock_known() || hal_clock_hz() != 48000000u || !cps_access_allowed())
        return false;
    cps_bt_background_suspend(true);
    u = (struct usb_state *)(void *)workspace;
    page()->opening_generation = settings_write_generation();
    page()->opening_general = settings_general_generation();
    page()->using_bluetooth = false;
    start_usb();
    return true;
}

static void stop_usb(void)
{
    wr(BUS_MASK, 0);
    wr(IN_MASK, 0);
    wr(OUT_MASK, 0);
    mmio_modify32(RCC_RESET, 0, USB_BIT);
    mmio_modify32(RCC_RESET, USB_BIT, 0);
    mmio_modify32(RCC_ENABLE, USB_BIT, 0);
}

bool cps_usb_select_bluetooth(bool bluetooth)
{
    if (!u)
        return false;
    if (page()->using_bluetooth == bluetooth)
        return true;
    if (bluetooth) {
        if (!cps_bt_available() || !cps_access_allowed())
            return false;
        stop_usb();
        cps_bt_start(u);
    } else {
        cps_bt_stop(u);
        start_usb();
    }
    page()->using_bluetooth = bluetooth;
    return true;
}

void cps_usb_close(void)
{
    if (!u)
        return;
    if (page()->using_bluetooth)
        cps_bt_stop(u);
    else
        stop_usb();
    memset(u, 0, 512);
    u = NULL;
    cps_bt_background_suspend(false);
}

enum cps_bluetooth_state cps_usb_bluetooth_state(void)
{
    return u && page()->using_bluetooth ? cps_bt_state(u) : CPS_BT_OFF;
}
bool cps_usb_configured(void) { return u && !page()->using_bluetooth && u->configured; }
bool cps_usb_settings_modified(void) { return u && settings_general_generation() != page()->opening_general; }
bool cps_usb_modified(void) { return u && settings_write_generation() != page()->opening_generation; }

static void configure(bool active)
{
    cps_stream_reset(&u->stream);
    u->rx_pos = u->rx_end = u->tx_pos = 0;
    u->configured = active;
    u->halted = 0;
    if (active) {
        for (unsigned ep = 1; ep <= 3; ep += 2) {
            wr(INDEX, ep);
            wr(IN_CFG, 0x20);
            wr(IN_CSR, 0x48);
            wr(IN_MAX, ep == 1 ? 8 : 1); /* FIFO 大小单位为 8 字节。 */
        }
        wr(INDEX, 2);
        wr(OUT_CFG, 0);
        wr(OUT_CSR, 0x90);
        wr(OUT_MAX, 8);
    }
    wr(INDEX, 0);
    wr(IN_MASK, active ? 0x0b : 1);
    wr(OUT_MASK, active ? 4 : 0);
}

static void control_in(void)
{
    unsigned n = u->remaining < PACKET ? u->remaining : PACKET;
    fifo_in(0, u->control, n);
    u->control += n;
    u->remaining -= n;
    bool done = !u->remaining && (!n || !u->control_zlp);
    wr(CSR0, done ? 0x0a : 2);
    if (done)
        u->control = NULL;
}

static void reply(const uint8_t *bytes, unsigned n, unsigned asked)
{
    u->control = bytes;
    u->remaining = n < asked ? n : asked;
    u->control_zlp = n < asked && n % PACKET == 0;
    wr(CSR0, 0x40);
    control_in();
}

static void setup(void)
{
    uint8_t q[8];
    fifo_out(0, q, 8);
    unsigned type = q[0], request = q[1], value = q[2] | q[3] << 8;
    unsigned index = q[4] | q[5] << 8, size = q[6] | q[7] << 8;
    u->control = NULL;
    u->line_pending = 0;
    if (type == 0x80 && request == 6 && size) {
        if (value == 0x0100 && !index) { reply(device, sizeof device, size); return; }
        if (value == 0x0200 && !index) { reply(config, sizeof config, size); return; }
        if (value == 0x0300) { reply(lang, sizeof lang, size); return; }
        if (value >= 0x0301 && value <= 0x0303 && index == 0x0409) {
            const char *label = labels[value & 255u];
            unsigned n = 2u + strlen(label) * 2u;
            memset(u->control_buffer, 0, n);
            u->control_buffer[0] = n;
            u->control_buffer[1] = 3;
            for (unsigned i = 0; label[i]; ++i)
                u->control_buffer[2+i*2] = label[i];
            reply(u->control_buffer, n, size);
            return;
        }
    } else if (!type && request == 5 && !index && !size && value <= 127) {
        u->address_after_status = 0x80 | value;
        wr(CSR0, 0x48);
        return;
    } else if (!type && request == 9 && !index && !size && value <= 1) {
        configure(value);
        wr(CSR0, 0x48);
        return;
    } else if (type == 0x80 && request == 8 && !value && !index && size == 1) {
        reply(&u->configured, 1, size);
        return;
    } else if (u->configured && type == 2 && (request == 1 || request == 3) && value == 0 &&
               !size && (index == 0x81 || index == 2 || index == 0x83)) {
        unsigned ep = index & 15u;
        bool halt = request == 3;
        if (halt)
            u->halted |= 1u << ep;
        else
            u->halted &= ~(1u << ep);
        wr(INDEX, ep);
        if (index & 0x80)
            wr(IN_CSR, halt ? 0x10 : 0x48);
        else
            wr(OUT_CSR, halt ? 0x20 : 0x90);
        wr(INDEX, 0);
        wr(CSR0, 0x48);
        return;
    } else if (request == 0 && !value && size == 2 &&
               ((type == 0x80 && !index) || (type == 0x81 && index < 2) ||
                (type == 0x82 && (index == 0 || index == 0x81 || index == 2 || index == 0x83)))) {
        u->control_buffer[0] = type == 0x82 && (u->halted & (1u << (index & 15u)));
        u->control_buffer[1] = 0;
        reply(u->control_buffer, 2, size);
        return;
    } else if (u->configured && type == 0x81 && request == 10 && !value && index < 2 && size == 1) {
        reply(zero, 1, size);
        return;
    } else if (u->configured && type == 1 && request == 11 && !value && index < 2 && !size) {
        wr(CSR0, 0x48);
        return;
    } else if (u->configured && type == 0xa1 && request == 0x21 && !index && !value && size == 7) {
        reply(u->line, 7, size);
        return;
    } else if (u->configured && type == 0x21 && request == 0x20 && !index && !value && size == 7) {
        u->line_pending = 1;
        wr(CSR0, 0x40);
        return;
    } else if (u->configured && type == 0x21 && request == 0x22 && !index && size == 0 && value < 4) {
        wr(CSR0, 0x48);
        return;
    }
    wr(CSR0, 0x60); /* 不支持的 setup 通过 EP0 STALL 结束。 */
}

static void control_event(void)
{
    wr(INDEX, 0);
    unsigned csr = reg(CSR0);
    if (csr & 0x10u) {
        wr(CSR0, 0x80);
        u->control = NULL;
        u->line_pending = u->address_after_status = 0;
        csr = reg(CSR0);
    }
    if (csr & 4u) {
        wr(CSR0, 0);
        csr = reg(CSR0);
    }
    if (u->address_after_status) {
        wr(ADDRESS, u->address_after_status & 0x7f);
        u->address_after_status = 0;
    }
    if (csr & 1u) {
        unsigned count = reg(COUNT0);
        if (count == 8)
            setup();
        else if (u->line_pending && count == 7) {
            fifo_out(0, u->line, 7);
            u->line_pending = 0;
            wr(CSR0, 0x48);
        } else
            wr(CSR0, count ? 0x60 : 0x40);
    } else if (u->control && !(csr & 2u))
        control_in();
}

static void bulk(void)
{
    if (u->stream.reply_length) {
        wr(INDEX, 1);
        if ((u->halted & 2u) || (reg(IN_CSR) & 1u))
            return;
        unsigned left = u->stream.reply_length - u->tx_pos;
        unsigned n = left < PACKET ? left : PACKET;
        fifo_in(1, u->stream.frame + u->tx_pos, n);
        wr(IN_CSR, 1);
        u->tx_pos += n;
        if (n < PACKET)
            u->tx_pos = u->stream.reply_length = 0;
        return;
    }
    if (u->rx_pos == u->rx_end) {
        wr(INDEX, 2);
        if ((u->halted & 4u) || !(reg(OUT_CSR) & 1u))
            return;
        unsigned count = mmio_read16(USB + OUT_COUNT);
        if (count > PACKET) {
            wr(OUT_CSR, 0x10);
            cps_stream_reset(&u->stream);
            return;
        }
        fifo_out(2, u->packet, count);
        wr(OUT_CSR, 0);
        u->rx_pos = 0;
        u->rx_end = count;
    }
    while (u->rx_pos != u->rx_end && !u->stream.reply_length)
        cps_stream_byte(&u->stream, u->packet[u->rx_pos++]);
}

void cps_usb_poll(void)
{
    if (!u)
        return;
    if (page()->using_bluetooth) {
        cps_bt_poll(u);
        return;
    }
    unsigned bus = reg(BUS_EVENT), in = reg(IN_EVENT);
    (void)reg(OUT_EVENT);
    if (bus & 4u) {
        reset_link();
        return;
    }
    if (in & 1u)
        control_event();
    if (u->configured)
        bulk();
}
