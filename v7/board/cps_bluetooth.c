#include "cps_bluetooth.h"
#include "serial_gpio.h"
#include "cps_protocol.h"
#include "k10/hal.h"
#include "k10/mmio.h"
#include "k10/spi_nor.h"
#include <string.h>

enum {
    UART = 0x40004800u, RCC = 0x40021000u, PB = 0x50000400u, DMA = 0x40020000u,
    MAP = 0x4001000cu, CH = DMA + 0x6cu, UART_CLOCK = 1u << 18, RING = 200,
    WRAPPED = 1u << 21, DMA_ERROR = 1u << 23, DMA_FLAGS = 15u << 20
};
struct bluetooth {
    struct cps_stream stream;
    volatile uint8_t incoming[RING];
    uint16_t tail, sent;
    uint8_t gpio_saved[5];
    uint32_t request, dma[4], uart[4];
    bool clock_was_on;
};
_Static_assert(sizeof(struct bluetooth) <= CPS_TRANSPORT_BYTES, "蓝牙必须复用现有写频页工作区");

static struct bluetooth observer;
static bool powered, suspended, observing;

bool cps_bt_observer(const struct cps_stream *stream)
{
    return stream == &observer.stream;
}

static bool uart_free(void)
{
    if (!hal_clock_known())
        return false;
    /* 保留已在工作的串口或 DMA 第六通道。只有已开时钟时才读取其寄存器。 */
    if ((mmio_read32(RCC + 0x38u) & 1u) && (mmio_read32(CH) & 1u))
        return false;
    return !(mmio_read32(RCC + 0x3cu) & UART_CLOCK) || !(mmio_read32(UART + 12) & (1u << 13));
}

bool cps_bt_available(void)
{
    uint8_t enabled;
    return spi_nor_read(0x1301cu, &enabled, 1) && enabled == 1u && uart_free();
}

static void start_ring(struct bluetooth *bt)
{
    mmio_write32(CH, 0);
    mmio_write32(DMA + 4u, DMA_FLAGS);
    mmio_write32(CH + 4, RING);
    mmio_write32(CH + 8, UART + 4);
    mmio_write32(CH + 12, (uint32_t)(uintptr_t)bt->incoming);
    bt->tail = 0;
    mmio_write32(CH, 0xa1u); /* 8 位外设/内存，内存地址递增，循环接收。 */
}

void cps_bt_start(void *workspace)
{
    struct bluetooth *bt = workspace;
    memset(bt, 0, sizeof *bt);
    bt->stream.bluetooth_stage = CPS_BT_WAIT;
    bt->clock_was_on = (mmio_read32(RCC + 0x3cu) & UART_CLOCK) != 0;
    mmio_modify32(RCC + 0x34u, 0, 2u);
    mmio_modify32(RCC + 0x38u, 0, 1u);
    mmio_modify32(RCC + 0x40u, 0, 1u);
    mmio_modify32(RCC + 0x3cu, 0, UART_CLOCK);
    (void)mmio_read32(RCC + 0x3cu);
    /* PB10 由系统蓝牙供电动作配置，后台和写频页都在持有串口期间借用 PB11。 */
    serial_gpio_set(BLUETOOTH_RX_PB11, bt->gpio_saved, true);
    bt->request = mmio_read32(MAP) & (63u << 8);
    for (unsigned i = 0; i < 4; ++i) {
        bt->dma[i] = mmio_read32(CH + 4u*i);
        bt->uart[i] = mmio_read32(UART + 8u + 4u*i);
    }
    mmio_modify32(MAP, 63u << 8, 11u << 8);
    unsigned ppre = (mmio_read32(RCC + 8u) >> 12) & 7u;
    uint32_t clock = hal_clock_hz() >> (ppre >= 4u ? ppre - 3u : 0);
    mmio_write32(UART + 12, 0);
    mmio_write32(UART + 8, (clock + 57600u) / 115200u);
    mmio_write32(UART + 16, 0);
    mmio_write32(UART + 20, 1u << 6);
    (void)mmio_read32(UART);
    (void)mmio_read32(UART + 4);
    start_ring(bt);
    mmio_write32(UART + 12, (1u << 13) | 12u);
}

void cps_bt_stop(void *workspace)
{
    struct bluetooth *bt = workspace;
    mmio_write32(UART + 12, 0);
    mmio_write32(UART + 20, 0);
    mmio_write32(CH, 0);
    mmio_write32(DMA + 4u, DMA_FLAGS);
    for (unsigned i = 0; i < 4; ++i) {
        mmio_write32(CH + 4u*i, bt->dma[i]);
        mmio_write32(UART + 8u + 4u*i, bt->uart[i]);
    }
    mmio_modify32(MAP, 63u << 8, bt->request);
    serial_gpio_set(BLUETOOTH_RX_PB11, bt->gpio_saved, false);
    if (!bt->clock_was_on)
        mmio_modify32(RCC + 0x3cu, UART_CLOCK, 0);
}

enum cps_bluetooth_state cps_bt_state(void *workspace)
{
    return ((struct bluetooth *)workspace)->stream.bluetooth_stage;
}

void cps_bt_poll(void *workspace)
{
    struct bluetooth *bt = workspace;
    struct cps_stream *s = &bt->stream;
    uint32_t sr = mmio_read32(UART);
    unsigned flags = mmio_read32(DMA) & DMA_FLAGS;
    unsigned left = mmio_read32(CH + 4);
    /* CNDTR 与 TC 标志可能恰在采样之间回卷，留待下一拍读取相互一致的快照。 */
    if ((flags ^ mmio_read32(DMA)) & (WRAPPED | DMA_ERROR))
        return;
    if ((sr & 15u) || (flags & DMA_ERROR) || left > RING) {
        /* 帧错/溢出时丢弃未完成的命令，再次握手才可写。 */
        (void)mmio_read32(UART + 4);
        s->connected = false;
        s->received = s->reply_length = bt->sent = 0;
        start_ring(bt);
        return;
    }
    if (s->reply_length) {
        /* 原厂 TX 等 TC 再写 DR。改成非阻塞，PTT/按键可继续调度。 */
        if (sr & (1u << 6)) {
            mmio_write32(UART + 4, s->frame[bt->sent++]);
            if (bt->sent == s->reply_length)
                s->reply_length = bt->sent = 0;
        }
        return;
    }
    unsigned head = (RING-left) % RING;
    if (flags) {
        mmio_write32(DMA + 4u, flags);
        if ((flags & WRAPPED) && head >= bt->tail) {
            bt->tail = head;
            s->received = 0;
            s->connected = false;
            return;
        }
    }
    while (bt->tail != head && !s->reply_length) {
        uint8_t byte = bt->incoming[bt->tail];
        if (++bt->tail == RING)
            bt->tail = 0;
        cps_stream_byte(s, byte);
    }
}

static void update_observer(void)
{
    if (observing && (!powered || suspended)) {
        cps_bt_stop(&observer);
        observing = false;
    } else if (!observing && powered && !suspended && uart_free()) {
        cps_bt_start(&observer);
        observing = true;
    }
}

void cps_bt_background_power(bool on)
{
    powered = on;
    update_observer();
}

void cps_bt_background_suspend(bool state)
{
    suspended = state;
    update_observer();
}

void cps_bt_background_poll(void)
{
    if (observing)
        cps_bt_poll(&observer);
}
