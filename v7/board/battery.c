#include "decimal.h"
#include "battery.h"
#include "voice_tx.h"
#include "k10/frontpanel.h"
#include "k10/spi_nor.h"

static uint16_t levels[6], samples[4], centivolts;
static uint8_t cursor, bars;
static bool calibrated, visible;

static bool load_calibration(void)
{
    if (!spi_nor_read(0x20118u, levels, sizeof levels))
        return false;
    /* 擦除态或倒置刻度缺少可用的电压基准。在主屏留空，下次半秒服务重读。 */
    if (!levels[0] || levels[5] > 4095u)
        return false;
    for (unsigned i = 1; i < 6; ++i)
        if (levels[i] <= levels[i - 1u])
            return false;
    return true;
}

void battery_poll(void)
{
    if (!calibrated)
        calibrated = load_calibration();
    if (!calibrated)
        return;
    if (!visible) {
        if (!tx_board_battery_samples(samples, 4u))
            return;
        cursor = 0;
    } else {
        if (!tx_board_battery_samples(&samples[cursor], 1u)) {
            visible = false;
            return;
        }
        cursor = (cursor + 1u) % 4u;
    }
    uint16_t mean = (samples[0] + samples[1] + samples[2] + samples[3]) / 4u;
    bars = 0;
    while (bars < 6u && mean > levels[bars])
        ++bars;
    unsigned value = (760u * mean) / levels[3];
    /* 原厂 0x080056B0 仅在差值达到 10 个百分之一伏才改写显示电压。 */
    if (!visible || value >= centivolts + 10u || value + 10u <= centivolts)
        centivolts = value;
    visible = true;
}

bool battery_centivolts(uint16_t *value)
{
    if (!value || !visible)
        return false;
    *value = centivolts;
    return true;
}

void battery_draw(uint8_t *fb)
{
    if (!visible)
        return;
    const char *label;
    char text[] = "00.00V";
    unsigned x = 96;
    if (bars == 0)
        label = "LOW";
    else if (bars == 6)
        label = "HIGH";
    else {
        decimal_bytes((uint8_t *)text, centivolts / 100u % 100u, 2);
        decimal_bytes((uint8_t *)text + 3, centivolts % 100u, 2);
        label = centivolts < 1000u ? text + 1 : text;
        if (centivolts >= 1000u)
            x = 90;
    }
    frontpanel_draw_text_at(fb, 3, x, label, bars == 0 || bars == 6);
}
