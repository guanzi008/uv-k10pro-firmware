#include "side_keys.h"
#include "cps_bluetooth.h"
#include "channels.h"
#include "panel.h"
#include "receive_board.h"
#include "receiver.h"
#include "settings.h"
#include "k10/board.h"
#include "k10/hal.h"
#include "k10/mmio.h"
#include "k10/spi_nor.h"

#include <string.h>

enum side_action {
    SIDE_NONE, SIDE_POWER, SIDE_MONITOR, SIDE_SCAN, SIDE_VOX, SIDE_ALARM, SIDE_FM,
    SIDE_1750, SIDE_APRS_POSITION, SIDE_APRS_MESSAGE, SIDE_POSITION, SIDE_BLUETOOTH, SIDE_CLOCK
};
static uint8_t mappings[6], zone, vox_level;
static bool vox, bluetooth, position, clock_visible;

/* 原厂 0x08019080/9C：蓝牙电源为 BK GPIO5；PB10 接口在使用时切换到 AF4。 */
static bool bluetooth_power(bool on)
{
    if (!bk4829_probe())
        return false;
    if (!on)
        cps_bt_background_power(false);
    mmio_modify32(K10_RCC_BASE + 0x34u, 0, 2u);
    (void)mmio_read32(K10_RCC_BASE + 0x34u);
    mmio_modify32(K10_GPIOB_BASE, 3u << 20, on ? 2u << 20 : 0);
    if (on)
        mmio_modify32(K10_GPIOB_BASE + 8u, 3u << 20, 3u << 20);
    mmio_modify32(K10_GPIOB_BASE + 0x0cu, 3u << 20, on ? 1u << 20 : 0);
    if (on) {
        mmio_modify32(K10_GPIOB_BASE + 0x24u, 15u << 8, 4u << 8);
        /* 模块通电会主动上报版本。先让 DMA 接管 PB11，再给模块上电。 */
        cps_bt_background_power(true);
    }
    bk4829_set_output(5, on);
    return true;
}

static void read_settings(bool boot)
{
    static const uint8_t defaults[] = {2, 10, 6, 11, 8, 5};
    static const uint8_t offsets[] = {0x11, 0x12, 0x13, 0x14, 0x2e, 0x2f};
    uint8_t settings[0x30];
    bool read = spi_nor_read(0x13000u, settings, sizeof settings);
    for (unsigned i = 0; i < sizeof mappings; ++i)
        mappings[i] = read && settings[offsets[i]] <= SIDE_CLOCK ? settings[offsets[i]] : defaults[i];
    /* 原厂把时区编码分为 48 个半小时间隔，39 对应 UTC+8。 */
    unsigned saved_zone = read ? settings[0x1e] | ((unsigned)settings[0x1f] << 8) : 48u;
    zone = saved_zone < 48u ? saved_zone : 39u;
    uint8_t level = read && settings[6] <= 9 ? settings[6] : 5u;
    bool enable = read && settings[0x05] == 1;
    if ((enable != vox || (enable && level != vox_level)) && bk4829_vox_configure(enable, level))
        vox = enable;
    vox_level = level;
    enable = read && settings[0x27] == 1;
    if (enable != position && receiver_background_position(enable, hal_millis()))
        position = enable;
    enable = read && settings[0x1c] == 1;
    if (enable != bluetooth && bluetooth_power(enable))
        bluetooth = enable;
    if (boot)
        clock_visible = false;
}

void side_keys_init(void)
{
    read_settings(true);
}

void side_keys_reload(void)
{
    read_settings(false);
}

void side_keys_cycle_power(unsigned side, uint16_t index, struct channel *ch)
{
    if (channel_is_weather(index))
        return;
    if (index == VFO_INDEX) {
        unsigned band = bk4829_stock_band(channel_base_frequency(ch));
        if (band >= BK4829_STOCK_BANDS)
            return;
        index = CHANNEL_COUNT + band;
    }
    uint8_t next = ch->tx_power >= channels_tx_power_max() ? 0u : ch->tx_power + 1u;
    if (settings_channel_power(side, index, next))
        ch->tx_power = next;
    else
        panel_save_failed();
}

bool side_keys_vox_enabled(void)
{
    return vox;
}

/* RTC 独立供电。已有时钟时只开 APB 访问；首次启动 LSE 和装载分频器分步进行，
 * 晶体未就绪时把时间标成等待，主循环仍能处理按键。 */
#define RTC_BASE 0x40002800u
#define BACKUP_CTRL (K10_RCC_BASE + 0x5cu)
#define PWR_CTRL 0x40007000u
enum clock_setup { CLOCK_OFF, CLOCK_OSCILLATOR, CLOCK_SYNC, CLOCK_READY };
static enum clock_setup clock_setup;
static bool restore_backup_lock;

static void end_clock_setup(void)
{
    if (restore_backup_lock)
        mmio_modify32(PWR_CTRL, 1u << 8, 0);
    restore_backup_lock = false;
}

static bool clock_ready(void)
{
    if (clock_setup == CLOCK_READY)
        return true;
    if (clock_setup == CLOCK_OFF) {
        mmio_modify32(K10_RCC_BASE + 0x3cu, 0, (1u << 28) | (1u << 10));
        (void)mmio_read32(K10_RCC_BASE + 0x3cu);
        uint32_t backup = mmio_read32(BACKUP_CTRL);
        if ((backup & (1u << 15)) && (backup & (3u << 8))) {
            clock_setup = CLOCK_READY;
            return true;
        }
        restore_backup_lock = !(mmio_read32(PWR_CTRL) & (1u << 8));
        mmio_modify32(PWR_CTRL, 0, 1u << 8);
        mmio_modify32(BACKUP_CTRL, 0, 1u);
        clock_setup = CLOCK_OSCILLATOR;
    }
    if (clock_setup == CLOCK_OSCILLATOR) {
        if (!(mmio_read32(BACKUP_CTRL) & 2u))
            return false;
        /* 首次使用时选择 32768 Hz 晶体。保留其他方式配置的备份域。 */
        uint32_t source = mmio_read32(BACKUP_CTRL) & (3u << 8);
        if (source && source != (1u << 8)) {
            end_clock_setup();
            clock_setup = CLOCK_OFF;
            return false;
        }
        mmio_modify32(BACKUP_CTRL, 0, (1u << 8) | (1u << 15));
        mmio_modify32(RTC_BASE + 4u, 8u, 0);
        clock_setup = CLOCK_SYNC;
        return false;
    }
    if ((mmio_read32(RTC_BASE + 4u) & 0x28u) != 0x28u)
        return false;
    mmio_modify32(RTC_BASE + 4u, 0, 0x10u);
    mmio_modify32(RTC_BASE + 8u, 15u, 0);
    mmio_modify32(RTC_BASE + 12u, 0xffffu, 32767u);
    mmio_modify32(RTC_BASE + 4u, 0x10u, 0);
    end_clock_setup();
    clock_setup = CLOCK_READY;
    return true;
}

uint32_t side_keys_rtc_seconds(void)
{
    if (!clock_ready())
        return 0;
    /* 0x0801A124 读取 RTC 计数高低字；跨低字回绕时重新采样。 */
    uint32_t high, low;
    do {
        high = mmio_read32(RTC_BASE + 0x18u) & 0xffffu;
        low = mmio_read32(RTC_BASE + 0x1cu) & 0xffffu;
    } while (high != (mmio_read32(RTC_BASE + 0x18u) & 0xffffu));
    return (high << 16) | low;
}

/* 原厂 0x0801A068 的备份计数从 1970 年开始，以四年为一周期。
 * 对 RTC 可表示的年限沿用相同历法，包括 2100 年。 */
static unsigned month_days(unsigned year, unsigned month)
{
    static const uint8_t days[] = {31,28,31,30,31,30,31,31,30,31,30,31};
    return days[month - 1u] + (month == 2u && year % 4u == 0);
}

bool side_keys_valid_date(uint32_t date)
{
    unsigned year = date / 10000u, month = date / 100u % 100u, day = date % 100u;
    return year >= 1970u && year <= 2106u && month >= 1u && month <= 12u &&
           day >= 1u && day <= month_days(year,month);
}

static uint32_t local_seconds(void)
{
    return side_keys_rtc_seconds() + (zone - 23u) * 1800u;
}

bool side_keys_datetime(uint32_t *date, uint32_t *time)
{
    if (!clock_ready()) return false;
    uint32_t seconds = local_seconds();
    unsigned days = seconds / 86400u, year = 1970u, month = 1u;
    while (days >= 365u + (year % 4u == 0)) {
        days -= 365u + (year % 4u == 0);
        ++year;
    }
    while (days >= month_days(year,month)) {
        days -= month_days(year,month);
        ++month;
    }
    *date = year * 10000u + month * 100u + days + 1u;
    *time = seconds / 3600u % 24u * 10000u + seconds / 60u % 60u * 100u + seconds % 60u;
    return true;
}

bool side_keys_set_datetime(uint32_t date, uint32_t time)
{
    unsigned hour = time / 10000u, minute = time / 100u % 100u, second = time % 100u;
    if (!side_keys_valid_date(date) || hour >= 24 || minute >= 60 || second >= 60 || !clock_ready())
        return false;
    unsigned year = date / 10000u, month = date / 100u % 100u;
    unsigned days = (year - 1970u)*365u + (year - 1969u)/4u + date % 100u - 1u;
    for (unsigned m = 1; m < month; ++m)
        days += month_days(year,m);
    int64_t utc = (int64_t)days*86400 + hour*3600u + minute*60u + second - ((int)zone - 23)*1800;
    if (utc < 0 || utc > UINT32_MAX || !(mmio_read32(RTC_BASE + 4u) & 0x20u))
        return false;
    /* 0x0801A1B4：备份域解锁、进入配置、依次写高低半字、退出配置。 */
    bool locked = !(mmio_read32(PWR_CTRL) & (1u << 8));
    mmio_modify32(PWR_CTRL,0,1u << 8);
    mmio_modify32(RTC_BASE + 4u,0,0x10u);
    mmio_write32(RTC_BASE + 0x18u,(uint32_t)utc >> 16);
    mmio_write32(RTC_BASE + 0x1cu,(uint16_t)utc);
    mmio_modify32(RTC_BASE + 4u,0x10u,0);
    /* 正常为数个 32 kHz 节拍；晶体停振时也能返回机身界面。 */
    unsigned budget = 50000u;
    while (!(mmio_read32(RTC_BASE + 4u) & 0x20u) && budget) --budget;
    if (locked) mmio_modify32(PWR_CTRL,1u << 8,0);
    return budget != 0;
}

bool side_keys_clock(char out[9])
{
    if (!clock_visible)
        return false;
    if (!clock_ready()) {
        memcpy(out, "--:--:--", 9);
        return true;
    }
    uint32_t seconds = local_seconds();
    uint8_t hms[] = {(uint8_t)(seconds / 3600u % 24u), (uint8_t)(seconds / 60u % 60u),
                     (uint8_t)(seconds % 60u)};
    for (unsigned i = 0; i < 3; ++i) {
        out[3 * i] = (char)('0' + hms[i] / 10);
        out[3 * i + 1] = (char)('0' + hms[i] % 10);
        out[3 * i + 2] = i < 2 ? ':' : '\0';
    }
    return true;
}

static void save_switch(uint8_t offset, bool on)
{
    if (!settings_general_switch(offset, on))
        panel_save_failed();
}

bool side_key_event(uint8_t key, bool pressed, bool held, uint32_t now)
{
    if (panel_cancel_tone_key(key, pressed))
        return true;
    if (key < 23 || key > 25)
        return false;
    /* 短按在松手沿提交；达到长按阈值时只触发一次，随后松手直接消费。 */
    if (panel_side_blocked() || pressed != held)
        return true;
    unsigned pair = key == 24 ? 0 : key == 23 ? 2 : 4;
    switch (mappings[pair + held]) {
    case SIDE_POWER:     panel_side_power(now); break;
    case SIDE_MONITOR:   panel_side_monitor(now); break;
    case SIDE_SCAN:      panel_side_scan(now); break;
    case SIDE_FM:        panel_side_broadcast(now); break;
    case SIDE_ALARM:     panel_side_alarm(now); break;
    case SIDE_1750:      panel_side_1750(now); break;
#if K10_FEATURE_APRS
    case SIDE_APRS_POSITION:
    case SIDE_APRS_MESSAGE:
        panel_side_aprs(mappings[pair + held] == SIDE_APRS_POSITION, now);
        break;
#endif
    case SIDE_VOX:
        if (bk4829_vox_configure(!vox, vox_level)) {
            vox = !vox;
            save_switch(0x05, vox);
        }
        break;
    case SIDE_POSITION:
        if (receiver_background_position(!position, now)) {
            position = !position;
            save_switch(0x27, position);
        }
        break;
    case SIDE_BLUETOOTH:
        if (bluetooth_power(!bluetooth)) {
            bluetooth = !bluetooth;
            save_switch(0x1c, bluetooth);
        }
        break;
    case SIDE_CLOCK:
        clock_visible = !clock_visible;
        if (!clock_visible && clock_setup != CLOCK_READY) {
            end_clock_setup();
            clock_setup = CLOCK_OFF;
        }
        break;
    default:
        break;
    }
    return true;
}
