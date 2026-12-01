#include "voice_tx.h"
#include "receive_board.h"
#include "k10/board.h"
#include "k10/hal.h"
#include "k10/mmio.h"

/* 0x08017C48 将空闲 ADC 切到 PB0 / IN8。音频采样使用另一根 PB1 / IN9。 */
bool tx_board_battery_samples(uint16_t *samples, unsigned count)
{
    if (!count || count > 4)
        return false;
    const uintptr_t adc = 0x40012400u;
    mmio_modify32(K10_RCC_BASE + 0x34, 0, 1u << 1);
    mmio_modify32(K10_RCC_BASE + 0x40, 0, 1u << 9);
    (void)mmio_read32(K10_RCC_BASE + 0x40);
    mmio_modify32(K10_GPIOB_BASE, 3, 3);
    mmio_modify32(K10_GPIOB_BASE + 0x0c, 3, 0);
    mmio_modify32(K10_RCC_BASE, 3u << 21, 1u << 21);
    mmio_write32(adc + 4, 0);
    mmio_write32(adc + 8, 0);
    mmio_write32(adc + 0x30, 0);
    mmio_write32(adc + 0x38, 8);
    mmio_modify32(adc + 0x10, 7u << 24, 5u << 24);
    mmio_write32(adc + 8, 1u << 2);
    unsigned left = 1000;
    while ((mmio_read32(adc + 8) & (1u << 2)) && left--)
        hal_delay_us(2);
    if (mmio_read32(adc + 8) & (1u << 2)) {
        mmio_write32(adc + 8, 0);
        return false;
    }
    /* 软件触发使用 EXTSEL=7。读 ADC_DR 前检查 EOC，采不到电压即拒绝发射。 */
    mmio_write32(adc + 8, (7u << 17) | 1u);
    hal_delay_us(10);
    for (unsigned i = 0; i < count; ++i) {
        mmio_write32(adc, 0);
        mmio_modify32(adc + 8, 0, (1u << 22) | (1u << 20));
        left = 1000;
        while (!(mmio_read32(adc) & 2u) && left--)
            hal_delay_us(2);
        if (!(mmio_read32(adc) & 2u)) {
            mmio_write32(adc + 8, 0);
            return false;
        }
        samples[i] = mmio_read32(adc + 0x50) & 0xfffu;
    }
    mmio_write32(adc + 8, 0);
    return true;
}

bool tx_board_battery(uint16_t *average)
{
    uint16_t samples[4];
    if (!tx_board_battery_samples(samples, 4))
        return false;
    *average = ((uint32_t)samples[0] + samples[1] + samples[2] + samples[3]) / 4u;
    return true;
}

static bool input_matches(bool require_released)
{
    bool released = (mmio_read32(K10_GPIOC_BASE + 0x10u) & (1u << K10_KEY_PTT_PIN)) != 0;
    return released == require_released;
}

void voice_scrambler(uint8_t level)
{
    uint16_t config = bk4829_read_register(0x31);
    if (level) {
        /* 0x08018468 对十档倒频依次使用 0x68DC + 1032 * (档号 - 1)。 */
        bk4829_write_register(0x31, config | 2u);
        bk4829_write_register(0x71, 0x68dcu + 1032u * (level - 1u));
        bk4829_write_register(0x2b, bk4829_read_register(0x2b) | 1u);
    } else {
        bk4829_write_register(0x31, config & ~2u);
        bk4829_write_register(0x2b, 0);
    }
}

static void transmit_tone(uint32_t setting)
{
    unsigned type = setting >> 24;
    uint32_t value = setting & 0xffffffu;
    if (!type) {
        bk4829_write_register(0x51, 0);
        return;
    }
    if (type == BK_TONE_CTCSS) {
        bk4829_write_register(0x51, 0x9040);
        bk4829_write_register(0x07, 2065u * value / 1000u);
        return;
    }
    if (type == BK_TONE_DCS || type == BK_TONE_DCS_INVERTED)
        value = bk4829_dcs_word(value);
    if (type != BK_TONE_DCS_INVERTED)
        value ^= type == BK_TONE_RAW24 ? 0xffffffu : 0x7fffffu;
    bk4829_write_register(0x51, type == BK_TONE_RAW24 ? 0x8820 : 0x8020);
    bk4829_write_register(0x07, 0x0ad7);
    bk4829_write_register(0x08, value & 0xfffu);
    bk4829_write_register(0x08, 0x8000u | (value >> 12));
}

void tx_board_stop(void)
{
    /* 先撤 PA 驱动，再切换回外部接收通路，防止收到其他按键时仍停在发射。 */
    bk4829_write_register(0x36, 0);
    bk4829_set_output(1, false);
    static const struct bk_register disable_tx[] = {
        {0x30,0}, {0x50,0xbb18}, {0x36,0x0022},
    };
    BK4829_WRITE_TABLE(disable_tx);
    bk4829_set_output(0, true);
}

bool tx_board_start(const struct voice_tx *tx, enum tx_source source)
{
    bool released = source != TX_PTT && source != TX_APRS_BOT;
    if (!input_matches(released) || !bk4829_probe())
        return false;
    bk4829_rx_off();
    bk4829_set_output(0, false);
    bk4829_write_register(0x43, tx->narrow ? 0x4048 : 0x3028);
    bk4829_write_register(0x24, 0);
    bk4829_write_register(0x7d, 0xe940u | tx->mic_gain);
    uint32_t word = tx->hz / 10u;
    bk4829_write_register(0x38, word & 0xffffu);
    bk4829_write_register(0x39, word >> 16);
    if (bk4829_read_register(0x38) != (word & 0xffffu) || bk4829_read_register(0x39) != word >> 16)
        goto released;
    static const struct bk_register prepare_tx[] = {
        {0x47,0x6042}, {0x7e,0x303e}, {0x36,0}, {0x52,0x028f}, {0x37,0x9d1f}, {0x30,0},
    };
    bk4829_write_table(prepare_tx, 2);
    /* 0x08018FD0 为 CW 保留 REG50 的话筒静音位。 */
    bk4829_write_register(0x50, tx->cw ? 0xbb18 : 0x3b18);
    bk4829_write_table(prepare_tx + 2, sizeof prepare_tx / sizeof *prepare_tx - 2);
    if (!input_matches(released))
        goto released;
    bk4829_write_register(0x30, 0xc1fe);
    hal_delay_ms(10);
    bk4829_set_output(4, tx->hz < 280000000u);
    bk4829_set_output(3, tx->hz >= 280000000u);
    if (!input_matches(released))
        goto released;
    bk4829_set_output(1, true);
    hal_delay_ms(5);
    if (!input_matches(released))
        goto released;
    bk4829_write_register(0x36, tx->pa);
    hal_delay_ms(10);
    transmit_tone(tx->tone);
    if ((source == TX_PTT || source == TX_VOX) && !(tx->ptt_id & 1u) && !tx->call_tone)
        voice_scrambler(tx->scrambler);
    if (input_matches(released))
        return true;
released:
    tx_board_stop();
    return false;
}
