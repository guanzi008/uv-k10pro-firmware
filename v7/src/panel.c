#include "panel.h"
#include "battery.h"
#include "cps_usb.h"
#include "cps_bluetooth.h"
#include "factory_menu.h"
#include "channels.h"
#include "channel_scan.h"
#include "key_lock.h"
#include "memory_menu.h"
#include "channel_display.h"
#include "receive_board.h"
#include "receiver.h"
#include "settings.h"
#include "side_keys.h"
#include "signaling.h"
#include "voice_tx.h"
#if K10_FEATURE_APRS
#include "aprs.h"
#endif
#include "k10/keypad.h"
#if K10_FEATURE_DOPPLER
#include "satellite_config.h"
#endif
#include "k10/display.h"
#include "k10/frontpanel.h"
#include "k10/hal.h"
#include "k10/spi_nor.h"

#include <string.h>

enum { KEY_AB = 10, KEY_UP = 12, KEY_DOWN = 13, KEY_MENU = 17, KEY_EXIT = 18 };

struct side {
    /* 换到信道后仍保留该侧 VFO，菜单 7 可恢复上次手调频率。 */
    struct channel active, vfo;
    uint16_t index;
#if K10_FEATURE_WX
    uint16_t weather, before_weather;
#endif
    uint32_t changed_at;
};

static struct side sides[2];
static unsigned selected;
/* 主侧供按键编辑，接收侧随双守候轮询。轮询不修改用户书签。 */
static uint8_t listen_side, watch_hold_s, enabled_bands;
static bool had_carrier, was_receiving, signal_meter;
static uint8_t meter_band, meter_zero;
static uint16_t call_channel, call_previous[2];
static bool call_active[2];
static struct scan_cursor scan_cursor;
enum alarm_phase { ALARM_SWEEP, ALARM_TAIL, ALARM_LISTEN, ALARM_LOCAL_START, ALARM_LOCAL_GATE };
/* VFO 扫描与手动告警互斥，在同一小块 SRAM 中保留当前业务的进度。 */
static union {
    struct vfo_window window;
#if K10_FEATURE_APRS
    struct { uint32_t packet_at; bool eot; } ptt;
#endif
    struct {
        uint32_t due;
        uint16_t ticks, tail;
        uint8_t step;
        enum alarm_phase phase;
        bool cycle, digital;
    } alarm;
} panel_task;
enum scan_state { SCAN_IDLE, SCAN_DWELL, SCAN_CARRIER, SCAN_AUDIO };
static enum scan_state scan_state;
static uint8_t scan_resume, channel_display_mode;
static bool scan_hit, scan_carrier_seen;
static uint32_t watch_since;
static uint16_t watch_delay;
enum saver_phase { SAVER_IDLE, SAVER_SLEEP, SAVER_FIRST, SAVER_SECOND };
static enum saver_phase saver_phase;
static uint32_t saver_due;
static uint8_t saver_ratio;
static bool saver_busy;

void panel_wake_rx(uint32_t now)
{
    if (saver_phase == SAVER_SLEEP)
        bk4829_rx_sleep(false);
    saver_phase = SAVER_IDLE;
    saver_due = now + 10000u;
}

#if K10_FEATURE_WX
static bool weather_scan;
static uint16_t scan_weather = VFO_INDEX;
enum weather_reception { WX_LISTEN, WX_CARRIER, WX_ALERT };
static enum weather_reception weather_state;
static uint32_t weather_received_at;
#endif
static uint16_t cw_offset_hz;
#if K10_FEATURE_WX
static uint8_t weather_squelch;
#endif
static bool menu, dirty, monitor;
static uint8_t screen_reload, screen_remaining;
static bool display_change, key_beep_enabled;
static bool ptt_released, ptt_raw, ptt_candidate;
static enum tx_source transmitting;
static uint8_t consumed_tone_key = 255;
static uint32_t tx_started;
/* VOX 末次有声或自动选呼应答的结束时刻，两者互斥。 */
static uint32_t voice_phase_at;
static uint16_t tx_timeout;
static unsigned digits;
static char entry[8];
static uint32_t last_draw;
#if K10_FEATURE_DOPPLER
static uint32_t satellite_hz;
#endif
static const char *notice;
static char pending_call[sizeof "PTT CALL " + 3] = "PTT CALL ";
#define CALL_NUMBER (pending_call + sizeof "PTT CALL " - 1)

static void cancel_call(void)
{
    if (notice == pending_call) {
        notice = NULL;
        dirty = true;
    }
    CALL_NUMBER[0] = 0;
}

static bool tune(const struct channel *channel)
{
    if (!bk4829_probe())
        return false;
    enum bk4829_audio audio = channel->audio == CHANNEL_AM ? BK4829_AUDIO_AM :
                              channel->audio >= CHANNEL_USB ? BK4829_AUDIO_USB : BK4829_AUDIO_FM;
    /* 换解调和频率时先静音，调谐成功才按监听开关接通扬声器。 */
    bk4829_squelch_stop();
    bk4829_set_channel_audio(audio, channel->narrow);
    /* 原厂 0x080067A4 在调谐字上累加整 10 Hz 偏移，主屏保留标称频率。 */
    uint32_t rf_hz = channel->hz;
    if (channel->audio == CHANNEL_CW)
        rf_hz += cw_offset_hz / 10u * 10u;
    bool ok = bk4829_tune_rx_hz(rf_hz);
    if (ok) {
        /* 频段校准按信道的标称频率查表，CW 偏移只用于调谐字。 */
        uint32_t tone = channel->audio == CHANNEL_FM ? channel->rx_tone : 0u;
#if K10_FEATURE_WX
        if (weather_scan && tone == ((uint32_t)BK_TONE_WEATHER << 24))
            tone = (uint32_t)BK_TONE_WEATHER_SCAN << 24;
#endif
        bk4829_squelch_start(channel->hz, channel->squelch, tone, channel->signaling);
        if (channel->scrambler && channel->audio == CHANNEL_FM)
            voice_scrambler(channel->scrambler);
        bk4829_squelch_monitor(monitor);
    }
    return ok;
}

static void watch_wait(uint32_t now, uint16_t ms)
{
    watch_since = now;
    watch_delay = ms;
}

static void watch_reset(uint32_t now)
{
    listen_side = selected;
    had_carrier = was_receiving = false;
    watch_wait(now, 100);
#if K10_FEATURE_WX
    weather_state = WX_LISTEN;
    scan_weather = VFO_INDEX;
    if (weather_scan) {
        /* 原厂有两个天气书签时从 A 侧开始，共用一个正在搜索的编号。 */
        unsigned first = watch_hold_s && channel_is_weather(sides[0].index) ? 0 :
                         watch_hold_s ? 1 : selected;
        if (channel_is_weather(sides[first].index))
            scan_weather = sides[first].index;
        if (!watch_hold_s)
            watch_wait(now, 500);
    }
#endif
}

#if K10_FEATURE_WX
static void end_weather_alert(uint32_t now)
{
    weather_state = WX_LISTEN;
    bk4829_weather_audio(false);
    /* 原厂结束后重新装载已确认的天气台，等待五秒，双守候用其配置的回复时间。 */
    if (!tune(&sides[listen_side].active))
        notice = "RX TUNE FAILED";
    had_carrier = false;
    dirty = true;
    watch_wait(now, watch_hold_s ? 1000u * watch_hold_s : 5000u);
}

static bool weather_receiving(uint32_t now, bool carrier)
{
    if (weather_state == WX_ALERT) {
        if (now - weather_received_at >= 190000u)
            end_weather_alert(now);
        return true;
    }
    if (carrier && !had_carrier) {
        weather_state = WX_CARRIER;
        weather_received_at = now;
        watch_wait(now, watch_hold_s ? 1000 : 300);
    } else if (!carrier) {
        weather_state = WX_LISTEN;
    }
    had_carrier = carrier;
    if (weather_state != WX_CARRIER)
        return false;
    if (now - weather_received_at >= 300u) {
        /* 原厂在 +30 个节拍后确认当前 WX 台，保持 PA6，直到 190 秒或键盘确认。 */
        struct side *side = &sides[listen_side];
        channels_weather(scan_weather, weather_squelch, &side->active);
        side->index = scan_weather;
        weather_state = WX_ALERT;
        weather_received_at = now;
        bk4829_weather_audio(true);
        dirty = true;
    }
    return true;
}
#endif

static void activate(struct side *side, const struct channel *channel, uint16_t index, uint32_t now)
{
    if (!tune(channel)) {
        /* 射频切换失败可能已改动寄存器，重新调回原频率再保留屏上状态。 */
        (void)tune(&side->active);
        notice = "RX TUNE FAILED";
        return;
    }
#if K10_FEATURE_WX
    if (channel_is_weather(index)) {
        if (!channel_is_weather(side->index))
            side->before_weather = side->index;
        side->weather = index;
    }
#endif
    call_active[selected] = false;
    side->active = *channel;
    if (index == VFO_INDEX)
        side->vfo = *channel;
    side->index = index;
    side->changed_at = now;
    settings_choose(selected, index, channel_base_frequency(channel));
    watch_reset(now);
}

static void sync_factory_channel(void)
{
    /* 菜单锁定进入时的 A/B 侧。重载双守候设置可能改变当前接收侧。 */
    unsigned i = factory_menu_side();
    const struct side *side = &sides[i];
    factory_menu_set_channel(i, side->index, channel_base_frequency(&side->active), enabled_bands);
}

/* 保存其他槽时保留当前调谐及尚未写入的书签；只有正在使用目标槽的一侧要重选。 */
static void refresh_memory(uint16_t target, uint32_t now)
{
    for (unsigned i = 0; i < 2; ++i) {
        struct side *side = &sides[i];
        if (side->index != target)
            continue;
        if (!channels_restore_memory(enabled_bands, &side->index, &side->active)) {
            side->index = VFO_INDEX;
            side->active = side->vfo;
        }
        if (side->index != target)
            settings_choose(i, side->index, channel_base_frequency(&side->active));
        side->changed_at = now;
        if (i == selected && !tune(&side->active))
            notice = "RX TUNE FAILED";
        if (factory_menu_active() && i == factory_menu_side())
            sync_factory_channel();
    }
}

static void reload_channels(void)
{
    cancel_call();
#if K10_FEATURE_APRS
    aprs_schedule_reload(hal_millis());
#endif
    channels_invalidate_attributes();
    signaling_reload();
    cw_offset_hz = channels_cw_offset_hz();
    struct channel_startup startup;
    channels_startup(&startup);
    uint8_t setting;
    key_beep_enabled = spi_nor_read(0x13010u, &setting, 1) && setting != 0;
    panel_wake_rx(hal_millis());
    /* 通用设置 +11 仅 0–4 有效，中文原厂的越界缺省值是 4。 */
    saver_ratio = spi_nor_read(0x1300bu, &setting, 1) && setting <= 4 ? setting : 4;
    signal_meter = spi_nor_read(0x13028u,&setting,1) && setting != 0;
    if (!spi_nor_read(0x13029u,&setting,1)) setting = 8u;
    /* 0x08008420：两个半秒节拍加一。原厂计时字节在 128 秒处回绕。 */
    screen_reload = (uint8_t)(2u * settings_screen_seconds(setting) + 1u);
    meter_band = UINT8_MAX;
    if (!spi_nor_read(0x1300eu,&call_channel,sizeof call_channel) || call_channel >= CHANNEL_COUNT)
        call_channel = 0;
    call_active[0] = call_active[1] = false;
    selected = startup.active_side;
    watch_hold_s = startup.watch_hold_s;
    enabled_bands = startup.bands;
    scan_resume = startup.scan_resume;
    channel_display_mode = startup.display_mode;
#if K10_FEATURE_WX
    weather_scan = startup.weather_scan;
    weather_squelch = startup.weather_squelch;

#endif
    for (unsigned i = 0; i < 2; ++i) {
        struct side *side = &sides[i];
        side->index = channels_restore_side(&startup, i, &side->vfo, &side->active);
#if K10_FEATURE_WX
        side->weather = startup.weather[i];
        side->before_weather = startup.memory[i];
#endif
    }
    if (!tune(&sides[selected].active))
        notice = "BK4829 UNAVAILABLE";
    watch_reset(hal_millis());
    /* 开机数据中原厂双守候首次调度标志已经置位。 */
    if (watch_hold_s)
        watch_delay = 10;
    dirty = true;
}

void panel_init(void)
{
    (void)settings_recover();
    reload_channels();
#if K10_FEATURE_DOPPLER
    /* 优先采用编译时配置；缺少有效轨道时尝试外置 NOR 中的 v6 星历。 */
    if (V7_SATELLITE_HZ && bk4829_frequency_supported(V7_SATELLITE_HZ) &&
        receiver_set_tle(V7_SATELLITE_LINE1, V7_SATELLITE_LINE2)) {
        satellite_hz = V7_SATELLITE_HZ;
    } else {
        char lines[2][70];
        uint32_t frequency = channels_satellite_profile(lines);
        if (frequency && receiver_set_tle(lines[0], lines[1]))
            satellite_hz = frequency;
    }
#endif
    dirty = true;
}

static void browse(struct side *side, bool forward, uint32_t now)
{
    struct channel memory;
    uint16_t index;
    if (channels_next(side->index, forward, enabled_bands, &index, &memory))
        activate(side, &memory, index, now);
    else
        notice = "NO CHANNEL";
}

#if K10_FEATURE_WX
static void set_weather(struct side *side, uint16_t index, uint32_t now)
{
    struct channel channel;
    if (channels_weather(index, weather_squelch, &channel))
        activate(side, &channel, index, now);
}

static void toggle_weather(struct side *side, uint32_t now)
{
    if (!channel_is_weather(side->index)) {
        set_weather(side, side->weather, now);
        return;
    }
    struct channel channel;
    uint16_t index = side->before_weather;
    if (channels_restore_memory(enabled_bands, &index, &channel))
        activate(side, &channel, index, now);
    else
        activate(side, &side->vfo, VFO_INDEX, now);
}
#endif

static void confirm_entry(struct side *side, uint32_t now)
{
    uint32_t value = 0;
    for (unsigned i = 0; i < digits; ++i)
        value = value * 10u + (unsigned)(entry[i] - '0');
    digits = 0;
#if K10_FEATURE_WX
    if (channel_is_weather(side->index)) {
        if (value >= 1 && value <= WEATHER_COUNT)
            set_weather(side, (uint16_t)(WEATHER_FIRST + value - 1), now);
        else
            notice = "WX 01-10";
        return;
    }
#endif
    if (side->index != VFO_INDEX) {
        struct channel channel;
        if (value > 0 && value <= CHANNEL_COUNT && channels_read((uint16_t)(value - 1u), &channel))
            activate(side, &channel, (uint16_t)(value - 1u), now);
        else
            notice = "CHANNEL EMPTY";
    } else if (value <= UINT32_MAX / 1000u && bk4829_frequency_supported(value * 1000u)) {
        struct channel channel = side->vfo;
        channel.hz = value * 1000u;
        activate(side, &channel, VFO_INDEX, now);
    } else {
        notice = "INVALID FREQUENCY";
    }
}

static void exit_feature(void)
{
    /* close 会清会话标志。只在真正改过 NOR 后重装，仅读取时保留当前 RAM 选择。 */
    bool changed = receiver_current() == RECEIVE_CPS && cps_usb_modified();
    bool general = changed && cps_usb_settings_modified();
    if (changed && (!settings_recover_committed() || !settings_flush())) {
        notice = "RECOVER FAILED: EXIT";
        dirty = true;
        return;
    }
    bool restored = receiver_stop();
    panel_wake_rx(hal_millis());
    if (changed) {
        reload_channels();
        if (general) {
            key_lock_init();
            side_keys_reload();
            display_change = true;
        }
        return;
    }
    if (!tune(&sides[selected].active))
        notice = "RX TUNE FAILED";
    else if (!restored)
        notice = "SWEEP STOPPED";
    watch_reset(hal_millis());
    dirty = true;
}

/* 菜单数字与 receive_mode 编号相同，裁剪其他功能后仍沿用原快捷键。 */
static bool choose_feature(uint8_t key, struct side *side, uint32_t now)
{
    uint32_t frequency = side->active.hz, option = 0;
    switch (key) {
#if K10_FEATURE_BK_SPECTRUM
    case RECEIVE_SPECTRUM:
        /* 128 个采样点以活动频率为中心，靠近频段边界时移动整段扫描窗。 */
        option = 12500u;
        frequency -= 64u * option;
        if (!bk4829_frequency_supported(frequency))
            frequency = side->active.hz;
        else if (!bk4829_frequency_supported(frequency + 127u * option))
            frequency = side->active.hz - 127u * option;
        break;
#endif
#if K10_FEATURE_DOPPLER
    case RECEIVE_DOPPLER:
        frequency = satellite_hz ? satellite_hz : frequency;
        option = side->active.audio >= CHANNEL_USB;
        break;
#endif
#if K10_FEATURE_CW
    case RECEIVE_CW:
        option = (20u << 16) | 650u;  /* 高半字是每分钟字数，低半字是音调 Hz。 */
        break;
#endif
#if K10_FEATURE_FT8
    case RECEIVE_FT8:
        option = 192u;  /* FT8 频格间隔为 6.25 Hz，第 192 格从 1200 Hz 起。 */
        break;
#endif
#if K10_FEATURE_SI4732
    case RECEIVE_FM:
        frequency = 87500000u;
        option = 200000u;
        break;
#elif K10_FEATURE_BK1080
    case RECEIVE_FM:
        key = RECEIVE_FM_RADIO;
        break;
#endif
    default: return false;
    }
    enum receiver_result result = receiver_start((enum receive_mode)key, frequency, option, now);
    if (result != RECEIVER_OK) {
        (void)tune(&side->active);
        notice = "RECEIVER START FAILED";
#if K10_FEATURE_SI4732
        if (result == RECEIVER_NO_SI4732)
            notice = "SI4732 UNAVAILABLE";
#endif
    }
    return true;
}

static void scan_stop(uint32_t now)
{
    struct side *side = &sides[selected];
    scan_state = SCAN_IDLE;
    bk4829_scan_audio(BK_SCAN_OFF);
    if (scan_hit) {
        if (side->index == VFO_INDEX)
            side->vfo = side->active;
        /* 原厂已开门才保留扫描停靠的信道，扫描中的换台只改变 RAM。 */
        settings_choose(selected, side->index, channel_base_frequency(&side->active));
    } else if (side->index == VFO_INDEX) {
        if (tune(&side->vfo))
            side->active = side->vfo;
        else
            notice = "RX TUNE FAILED";
    } else if (side->index != scan_cursor.home) {
        struct channel home;
        if (channels_read(scan_cursor.home, &home) && tune(&home)) {
            side->active = home;
            side->index = scan_cursor.home;
        } else {
            notice = "RX TUNE FAILED";
        }
    }
    watch_reset(now);
    dirty = true;
}

static void scan_step(uint32_t now, uint16_t delay)
{
    struct side *side = &sides[selected];
    struct channel next;
    uint16_t index;
    bool ok = true;
    if (side->index == VFO_INDEX) {
        index = VFO_INDEX;
        next = side->active;
        uint32_t base = channels_vfo_step(&panel_task.window, channel_base_frequency(&next), next.step_hz, scan_cursor.forward);
        next.hz = base + next.rx_shift_hz;
    } else {
        ok = channel_scan_next(&scan_cursor, side->index, side->active.scan_list, enabled_bands, &index, &next);
    }
    if (!ok || ((index != side->index || index == VFO_INDEX) && !tune(&next))) {
        scan_hit = false;
        scan_stop(now);
        if (ok)
            (void)tune(&side->active);
        notice = ok ? "RX TUNE FAILED" : "SCAN READ FAILED";
        return;
    }
    side->index = index;
    side->active = next;
    side->changed_at = now;
    scan_state = SCAN_DWELL;
    scan_hit = scan_carrier_seen = false;
    bk4829_scan_audio(BK_SCAN_MUTED);
    watch_wait(now, delay);
    dirty = true;
}

static void scan_start(uint32_t now)
{
    struct side *side = &sides[selected];
    if (side->index == VFO_INDEX) {
        if (!channels_vfo_window(selected, &side->active, &panel_task.window) || panel_task.window.low == panel_task.window.high) {
            notice = "NO SCAN RANGE";
            dirty = true;
            return;
        }
        scan_cursor = (struct scan_cursor){.home = VFO_INDEX, .forward = true};
    } else if (!channel_scan_begin(&scan_cursor, side->index, side->active.scan_list, enabled_bands)) {
        notice = side->index < CHANNEL_COUNT ? "NO SCAN LIST" : "SELECT MEMORY";
        dirty = true;
        return;
    }
    if (listen_side != selected && !tune(&side->active)) {
        notice = "RX TUNE FAILED";
        dirty = true;
        return;
    }
    listen_side = selected;
    scan_step(now, 500);
}

static bool side_action_available(void)
{
    if (transmitting || menu || digits || receiver_active() || memory_menu_active() || factory_menu_active())
        return false;
#if K10_FEATURE_WX
    if (weather_state == WX_ALERT)
        return false;
#endif
    return true;
}

void panel_side_scan(uint32_t now)
{
    if (!side_action_available() || monitor)
        return;
    notice = NULL;
    if (scan_state == SCAN_IDLE)
        scan_start(now);
    else
        scan_stop(now);
}

void panel_side_monitor(uint32_t now)
{
    if (!side_action_available() || scan_state != SCAN_IDLE)
        return;
    if (listen_side != selected && !tune(&sides[selected].active)) {
        notice = "RX TUNE FAILED";
    } else {
        notice = NULL;
        watch_reset(now);
        monitor = !monitor;
        bk4829_squelch_monitor(monitor && bk4829_rx_hz() != 0);
    }
    dirty = true;
}

void panel_side_power(uint32_t now)
{
    if (!side_action_available() || scan_state != SCAN_IDLE)
        return;
    struct side *side = &sides[selected];
    if (channel_is_weather(side->index))
        return;
    side_keys_cycle_power(selected, side->index, &side->active);
    if (side->index == VFO_INDEX)
        side->vfo.tx_power = side->active.tx_power;
    side->changed_at = now;
    dirty = true;
}

#if K10_HAS_FM_RADIO
bool panel_broadcast_rx_tune(void)
{
    listen_side = selected;
    return tune(&sides[selected].active);
}
#endif

void panel_side_broadcast(uint32_t now)
{
    if (receiver_current() == RECEIVE_FM_RADIO) {
        exit_feature();
        return;
    }
    if (!side_action_available() || scan_state != SCAN_IDLE || monitor)
        return;
    notice = NULL;
    enum receiver_result result = receiver_start(RECEIVE_FM_RADIO, 0, 0, now);
    if (result != RECEIVER_OK) {
        (void)tune(&sides[selected].active);
        watch_reset(now);
        notice = result == RECEIVER_NO_SI4732 ? "SI4732 UNAVAILABLE" : "RADIO UNAVAILABLE";
    }
    dirty = true;
}

#if K10_FEATURE_APRS
uint16_t panel_aprs_channel(bool receiving, uint32_t *hz)
{
    unsigned i = receiving && !receiver_active() ? listen_side : selected;
    *hz = sides[i].active.hz;
    /* 同频的两侧 VFO 仍可能有独立的发射预设。 */
    uint16_t index = sides[i].index == VFO_INDEX ? 0x7fffu : sides[i].index;
    return index | (i << 15);
}

bool panel_aprs_rx_tune(void)
{
    const struct channel *channel = &sides[selected].active;
    if (!tune(channel))
        return false;
    if (channel->scrambler)
        voice_scrambler(0);
    return true;
}

void panel_side_aprs(bool beacon, uint32_t now)
{
    if (!side_action_available() || scan_state != SCAN_IDLE || monitor || ptt_raw)
        return;
    struct side *side = &sides[selected];
    cancel_call();
    notice = NULL;
    if (side->active.audio != CHANNEL_FM || channel_is_weather(side->index)) {
        notice = "APRS REQUIRES FM";
    } else if (receiver_start(RECEIVE_APRS, side->active.hz, beacon ? 1u : 2u, now) != RECEIVER_OK) {
        (void)tune(&side->active);
        notice = "APRS UNAVAILABLE";
    }
    watch_reset(now);
    dirty = true;
}
#endif

/* 原厂 0x0800A6AA 按 A/B 分别保留即呼前的信道。v7 用长按 9，
 * 短按数字仍可直接输入信道号及频率。 */
static void recall_call_channel(uint32_t now)
{
    struct side *side = &sides[selected];
    bool returning = call_active[selected];
    uint16_t current = side->index;
    uint16_t target = returning ? call_previous[selected] : call_channel;
    struct channel next;
    if (target == VFO_INDEX)
        next = side->vfo;
#if K10_FEATURE_WX
    else if (channel_is_weather(target)) {
        if (!channels_weather(target,weather_squelch,&next)) return;
    }
#endif
    else if (!channels_valid(target,enabled_bands) || !channels_read(target,&next)) {
        notice = "EMPTY CALL CHANNEL";
        call_active[selected] = false;
        return;
    }
    activate(side,&next,target,now);
    if (!returning && side->index == target && !notice) {
        call_previous[selected] = current;
        call_active[selected] = true;
    }
}

void panel_key_long(uint8_t key, uint32_t now)
{
    if (menu && key == KEY_MENU) {
        menu = false;
        factory_menu_open(selected, sides[selected].index, channel_base_frequency(&sides[selected].active), enabled_bands);
        dirty = true;
        return;
    }
    if (key == 9 && digits == 1 && entry[0] == '9' && !ptt_raw && !monitor && scan_state == SCAN_IDLE) {
        digits = 0;
        if (!side_action_available()) {
            digits = 1;
            return;
        }
        notice = NULL;
        recall_call_channel(now);
        dirty = true;
        return;
    }
    /* 中文版主按键分派 0x0800A04C 将长按键码 14 传给 0x0800AA64。 */
    if (key == 14)
        panel_side_scan(now);
}

static void scan_poll(uint32_t now)
{
    bool carrier = bk4829_carrier_present();
    if (carrier && !scan_carrier_seen && scan_state != SCAN_AUDIO) {
        scan_state = SCAN_CARRIER;
        scan_carrier_seen = true;
        bk4829_scan_audio(BK_SCAN_MUTED);
        watch_wait(now, 300);
    }
    bool due = now - watch_since >= watch_delay;
    if (scan_state == SCAN_AUDIO) {
        if (!bk4829_scan_rx_qualified()) {
            scan_state = SCAN_DWELL;
            scan_carrier_seen = carrier;
            bk4829_scan_audio(BK_SCAN_MUTED);
            if (scan_resume == 2) {
                scan_stop(now);
                return;
            }
            if (scan_resume == 1)
                watch_wait(now, 3600);
        } else if (scan_resume != 0 || !due) {
            return;
        }
    }
    if (now - watch_since < watch_delay)
        return;
    if (scan_state == SCAN_CARRIER && carrier && bk4829_scan_rx_qualified()) {
        /* BK 携带合格亚音或信令，原厂在三十个 10 ms 节拍后才打开音频。 */
        scan_state = SCAN_AUDIO;
        scan_hit = true;
        bk4829_scan_audio(BK_SCAN_AUDIO);
        watch_wait(now, 5000);
        return;
    }
    scan_step(now, scan_cursor.home == VFO_INDEX ? 100 : 200);
}

void panel_key(uint8_t key, uint32_t now)
{
    panel_wake_rx(now);
#if K10_FEATURE_APRS
    if (tx_packet(transmitting)) {
        if (key == KEY_EXIT) {
            (void)receiver_aprs_cancel_reply();
            panel_aprs_tx_stop();
            if (receiver_current() == RECEIVE_APRS)
                exit_feature();
        }
        return;
    }
#endif
    if (transmitting)
        return;
    struct side *side = &sides[selected];
    notice = NULL;
    dirty = true;
    if (memory_menu_active()) {
        unsigned origin = factory_menu_active() ? factory_menu_side() : selected;
        uint16_t target = memory_menu_key(key, origin, sides[origin].index, &sides[origin].active);
        if (target < CHANNEL_COUNT)
            refresh_memory(target, now);
        watch_reset(now);
        return;
    }
    if (factory_menu_active()) {
        const char *draft = NULL;
        enum factory_menu_action action = factory_menu_key(key,&draft);
        if (action == FACTORY_CALL) {
            if (channel_is_weather(side->index) || side->active.audio != CHANNEL_FM)
                notice = "CALL UNAVAILABLE";
            else {
                strcpy(CALL_NUMBER, draft);
                notice = pending_call;
            }
        }
#if K10_FEATURE_APRS
        if (action == FACTORY_WRITE_SMS) {
            /* 与短信侧键共用 FM、忙状态及 PTT 检查，直接进入收件人输入。 */
            panel_side_aprs(false,now);
            receiver_aprs_compose(draft,now);
        }
#endif
        if (action == FACTORY_REBOOT) {
            /* 原厂 0x08010254 在写入结束后发出系统复位请求。 */
            __asm volatile("dsb" ::: "memory");
            *(volatile uint32_t *)0xe000ed0cu=0x05fa0004u;
            __asm volatile("dsb" ::: "memory");
            for (;;) {}
        }
        if (action == FACTORY_SAVED) {
            reload_channels();
            sync_factory_channel();
            key_lock_init();
            side_keys_reload();
            display_change = true;
        }
        watch_reset(now);
        return;
    }
    if (scan_state != SCAN_IDLE) {
        if (key == KEY_UP || key == KEY_DOWN) {
            scan_cursor.position = scan_cursor.phase = 0;
            scan_cursor.forward = key == KEY_DOWN;
            scan_step(now, 500);
        } else if (key == KEY_EXIT) {
            scan_stop(now);
        }
        return;
    }
    if (receiver_active()) {
#if K10_HAS_FM_RADIO
        if (key == KEY_EXIT && receiver_cancel_fm_scan())
            return;
#endif
        if (key == KEY_EXIT)
            exit_feature();
        else
            receiver_key(key);
        return;
    }

#if K10_FEATURE_WX
    if (weather_state == WX_ALERT && key != 5 && key != KEY_AB) {
        end_weather_alert(now);
        return;
    }
    if (weather_state == WX_ALERT) {
        /* A/B 和 5 保留面板原有功能，继续按键处理前收回后台音频。 */
        bk4829_weather_audio(false);
    }
#endif
    /* 编辑、手动监听和接收工具均操作主侧。后台搜索后的第一键先恢复主侧。 */
    bool background = listen_side != selected;
#if K10_FEATURE_WX
    if (channel_is_weather(side->index) && channel_is_weather(scan_weather))
        background |= scan_weather != side->index;
#endif
    if (background && !tune(&side->active)) {
        notice = "RX TUNE FAILED";
        return;
    }
    watch_reset(now);
    if (menu) {
        menu = false;
#if K10_FEATURE_WX
        if (key == 0) {
            toggle_weather(side, now);
            return;
        }
#endif
        if (key == KEY_UP) {
            if (!monitor)
                scan_start(now);
        } else if (key == KEY_DOWN) {
            if (receiver_start(RECEIVE_CPS, 0, 0, now) != RECEIVER_OK) {
                (void)tune(&side->active);
                notice = "CPS UNAVAILABLE";
            }
        } else if (key == KEY_MENU) {
            memory_menu_open(MEMORY_CHOOSE);
        } else if (key >= 1 && key <= 5) {
            menu = !choose_feature(key, side, now);
        } else if (key == 6) {
            browse(side, true, now);
        } else if (key == 7) {
            activate(side, &side->vfo, VFO_INDEX, now);
        } else if (key == 8) {
            monitor = !monitor;
            bk4829_squelch_monitor(monitor && bk4829_rx_hz() != 0);
        } else if (key == 9) {
            if (channel_is_weather(side->index)) {
                notice = "WX FIXED FM";
            } else {
                struct channel channel = side->active;
                channel.audio = (channel.audio + 1u) % (CHANNEL_CW + 1u);
                activate(side, &channel, side->index, now);
            }
        } else {
            menu = key != KEY_EXIT && key != KEY_MENU;
        }
        return;
    }

    if (key <= 9) {
        unsigned limit = side->index == VFO_INDEX ? sizeof entry - 1u : 3u;
        if (digits < limit) {
            entry[digits++] = (char)('0' + key);
            entry[digits] = '\0';
            /* 原厂天气预置按两位数字直接选台，10 选最后一项。 */
            if (channel_is_weather(side->index) && digits == 2)
                confirm_entry(side, now);
        }
    } else if (key == KEY_MENU) {
        if (!digits)
            menu = true;
        else if (!channel_is_weather(side->index))
            confirm_entry(side, now);
    } else if (key == KEY_EXIT) {
        digits = 0;
    } else if (key == KEY_AB) {
        if (tune(&sides[selected ^ 1u].active)) {
            selected ^= 1u;
            settings_main_side(selected);
            watch_reset(now);
            digits = 0;
        } else {
            (void)tune(&side->active);
            notice = "RX TUNE FAILED";
        }
    } else if (!digits && (key == KEY_UP || key == KEY_DOWN)) {
        /* 原厂键码 12 选上一项/减频，13 选下一项/加频，三种信道模式共用方向。 */
        bool forward = key == KEY_DOWN;
#if K10_FEATURE_WX
        if (channel_is_weather(side->index)) {
            /* 原厂键码 12 对编号减一，13 加一，组内首尾循环。 */
            unsigned preset = (side->index - WEATHER_FIRST + (forward ? 1u : WEATHER_COUNT - 1u)) % WEATHER_COUNT;
            set_weather(side, (uint16_t)(WEATHER_FIRST + preset), now);
            return;
        }
#endif
        if (side->index != VFO_INDEX) {
            browse(side, forward, now);
        } else {
            struct channel channel = side->vfo;
            channel.hz = channels_vfo_arrow(&channel, forward);
            if (bk4829_frequency_supported(channel.hz))
                activate(side, &channel, VFO_INDEX, now);
        }
    }
}

bool panel_battery_available(void)
{
    return !transmitting && !receiver_active() && !receiver_background_audio_active();
}

bool panel_take_display_change(void)
{
    bool changed = display_change;
    display_change = false;
    return changed;
}

bool panel_side_blocked(void)
{
    return transmitting || receiver_current() == RECEIVE_CPS || factory_menu_active();
}

bool panel_idle_for_lock(void)
{
    if (transmitting || menu || digits || monitor || scan_state != SCAN_IDLE ||
        memory_menu_active() || factory_menu_active() || receiver_active() ||
        bk4829_carrier_present() || bk4829_receiving())
        return false;
#if K10_FEATURE_WX
    if (weather_state == WX_ALERT)
        return false;
#endif
    return true;
}

static bool key_beep_available(void)
{
    return key_beep_enabled && !ptt_raw && !transmitting && !monitor &&
           scan_state == SCAN_IDLE && !receiver_active() && !receiver_background_audio_active() &&
           !bk4829_carrier_present() && !bk4829_receiving();
}

void panel_matrix_key(uint8_t key, uint8_t events, uint32_t now)
{
    /* 这里只接矩阵按下、长按和方向键连发，独立 PTT 及松键都没有按键音。 */
    if (signaling_dismiss_ring()) {
        consumed_tone_key = key;
        if (key_beep_available()) bk4829_beep(BK_BEEP_KEY, now);
        return;
    }
    bool first = (events & KEYPAD_PRESS) != 0;
    bool held = (events & KEYPAD_HELD) != 0;
    bool feedback = key_beep_available();
    bool accepted = key_lock_accept(key, events);
    bool lock_key = held && key == 15u;
    bool rejected = !accepted && !lock_key;
    if (accepted && !side_key_event(key, true, !first, now)) {
        if (held && key != KEY_UP && key != KEY_DOWN)
            panel_key_long(key, now);
        else
            panel_key(key, now);
    }
    if (feedback && (first || (held && (lock_key || (accepted && key <= 9u)))) &&
        key_beep_available())
        bk4829_beep(rejected || (key == 16u && !factory_menu_active()) ? BK_BEEP_REJECT : BK_BEEP_KEY, now);
}

void panel_screen_key(void)
{
    if (!transmitting) cancel_call();
    screen_remaining = screen_reload;
}

void panel_screen_half_second(void)
{
    if (!transmitting && !receiver_active() && !ptt_raw && scan_state == SCAN_IDLE)
        signaling_ring_half_second(hal_millis());
    if (!screen_remaining || transmitting || receiver_active() || --screen_remaining)
        return;
    if (!menu && !digits && !memory_menu_active() && !factory_menu_active() && !CALL_NUMBER[0])
        return;
    /* 仅撤销未确认的输入。设置保存、射频调谐和 PTT 各有自己的入口。 */
    memory_menu_close();
    factory_menu_close();
    menu = false;
    digits = 0;
    cancel_call();
    notice = NULL;
    watch_reset(hal_millis());
    dirty = true;
}

void panel_save_failed(void)
{
    notice = "SETTINGS NOT SAVED";
    dirty = true;
}

void panel_ptt(void)
{
#if K10_HAS_FM_RADIO
    /* 原厂 0x0800A862：单收音模式不以 PTT 离开广播。 */
    if (receiver_fm_ignores_ptt())
        return;
#endif
    /* 编程线可能拉低 PTT。CPS 只由用户明确退出，同一次插线不离开编程页。 */
    if (receiver_current() == RECEIVE_CPS)
        return;
    if (factory_menu_active()) {
        memory_menu_close();
        factory_menu_close();
        watch_reset(hal_millis());
        dirty = true;
        return;
    }
    if (scan_state != SCAN_IDLE) {
        scan_stop(hal_millis());
        return;
    }
    if (memory_menu_active()) {
        memory_menu_close();
        dirty = true;
        watch_reset(hal_millis());
        return;
    }
    if (receiver_active())
        exit_feature();
}

static bool stop_voice(uint32_t now)
{
    if (transmitting == TX_VOX)
        bk4829_vox_block();
    tx_board_stop();
    tx_dial_cancel();
    if (transmitting == TX_END || transmitting == TX_1750 || transmitting == TX_ALARM_RF ||
        transmitting == TX_ALARM_LOCAL || tx_id_active())
        tx_signal_cancel();
    transmitting = TX_OFF;
    panel_wake_rx(now);
    watch_reset(now);
    bool tuned = tune(&sides[selected].active);
    if (!tuned)
        notice = "RX TUNE FAILED";
    signaling_hold_call(false);
    dirty = true;
    return tuned;
}

#if K10_FEATURE_APRS
static bool packet_channel_busy(void)
{
    /* 刚退语音尾消时还不到 10 ms 的静噪轮询间隔。有挂起中断、当前载波，
     * 或状态寄存器读回全一，都不能将启用遇忙禁发的信道判为空闲。 */
    return bk4829_receiving() || bk4829_carrier_present() || (bk4829_read_register(0x0c) & 3u);
}
#endif

static bool start_transmission(enum tx_source source, uint32_t now)
{
    panel_wake_rx(now);
    dirty = true;
    struct side *side = &sides[selected];
    bool resume = source == TX_PTT_RESUME;
    if (resume)
        source = TX_PTT;
    bool busy = bk4829_receiving() || (tx_packet(source) && bk4829_carrier_present());
#if K10_FEATURE_APRS
    if (source == TX_APRS_EOT || resume)
        busy = packet_channel_busy();
#endif
    if (listen_side != selected && busy) {
        notice = "OTHER SIDE BUSY";
        return false;
    }
    struct voice_tx tx;
    uint16_t battery;
    receiver_background_audio_stop();
    if (!tx_board_battery(&battery)) {
        notice = "BATTERY UNAVAILABLE";
        return false;
    }
    notice = voice_tx_prepare(selected, side->index, &side->active, busy, battery, &tx, source);
    if (notice)
        return false;
    const char *contact = source == TX_PTT && !tx.cw && CALL_NUMBER[0] ? CALL_NUMBER : NULL;
    if ((source == TX_PTT || source == TX_VOX || source == TX_CALL_REPLY) &&
        !tx_id_configure(&tx, (side->active.signaling & BK_SIGNAL_FIVE) != 0, contact, source == TX_CALL_REPLY)) {
        notice = "TX ID UNAVAILABLE";
        return false;
    }
#if K10_FEATURE_APRS
    /* 0x08011B46：语音本身先通过所有门控，才会在按住 PTT 期间准备最多一帧。
     * 没有定位或处在信标间隔时，原厂直接继续语音。二次准备独立校验预置频点。 */
    if (source == TX_PTT && !resume && tx.aprs_ptt == 1 && receiver_aprs_prepare_beacon(now)) {
        source = TX_APRS_BOT;
        bk4829_squelch_poll(now);
        busy |= packet_channel_busy();
        if (listen_side != selected && busy) {
            notice = "OTHER SIDE BUSY";
            return false;
        }
        notice = voice_tx_prepare(selected, side->index, &side->active, busy, battery, &tx, source);
        if (notice)
            return false;
    }
#endif
    /* 回复期间还要保留当前来电名称，待同一主侧重新接收后继续计时。 */
    if (source == TX_CALL_REPLY) signaling_hold_call(true);
    if (!tx_board_start(&tx, source)) {
        notice = "TX NOT STARTED";
        (void)tune(&side->active);
        signaling_hold_call(false);
        watch_reset(now);
        return false;
    }
    transmitting = source;
    if (source == TX_ALARM_RF) {
        panel_task.alarm.digital = (tx.tone >> 24) >= BK_TONE_DCS;
        panel_task.alarm.tail = tx.tail_ms;
    }
#if K10_FEATURE_APRS
    if (source == TX_APRS_BOT || source == TX_APRS_EOT) {
        panel_task.ptt.packet_at = now;
        receiver_aprs_begin_prepared(now);
    }
    if (source == TX_PTT || source == TX_VOX || source == TX_CALL_REPLY)
        panel_task.ptt.eot = source == TX_PTT && tx.aprs_ptt == 2;
#endif
    if (source == TX_PTT || source == TX_VOX || source == TX_CALL_REPLY) {
        tx_end_prepare(&tx);
        /* 板级发射已同步等过 10 + 5 + 10 ms，BOT 延时从就绪时算起。 */
        tx_id_begin(now + 25u);
        cancel_call();
    }
    if (source == TX_VOX) {
        bk4829_vox_tx_begin();
        voice_phase_at = now;
    }
    listen_side = selected;
    tx_timeout = tx.timeout_half_seconds;
    /* 最长 9 个字符，每字符和间隔均至多 1 s，加预延时、200 ms 和尾消后小于 20 s。 */
    if (source == TX_CALL_REPLY && (!tx_timeout || tx_timeout > 42u))
        tx_timeout = 42u;
    tx_started = now - now % 500u;
    return true;
}

void panel_side_1750(uint32_t now)
{
    if (!ptt_released || ptt_raw || !side_action_available() || scan_state != SCAN_IDLE || monitor)
        return;
    if (start_transmission(TX_1750, now))
        tx_1750_begin();
}

void panel_side_alarm(uint32_t now)
{
    if (!ptt_released || ptt_raw || !side_action_available() || scan_state != SCAN_IDLE || monitor)
        return;
    uint8_t policy;
    if (!spi_nor_read(0x13018u, &policy, 1))
        return;
    memset(&panel_task.alarm, 0, sizeof panel_task.alarm);
    panel_task.alarm.cycle = policy == 1;
    if (panel_task.alarm.cycle) {
        if (!start_transmission(TX_ALARM_RF, now))
            return;
        tx_alarm_burst();
        panel_task.alarm.due = now + 87u;
    } else {
        /* 本地告警只开喇叭及 BK 音频输出，始终不准备发射或接通 PA。 */
        if (!bk4829_probe())
            return;
        bk4829_squelch_stop();
        transmitting = TX_ALARM_LOCAL;
        tx_timeout = 0;
        panel_task.alarm.phase = ALARM_LOCAL_START;
        panel_task.alarm.due = now + 20u;
        notice = NULL;
        dirty = true;
    }
}

static void alarm_poll(uint32_t now)
{
    if ((int32_t)(now - panel_task.alarm.due) < 0)
        return;
    if (panel_task.alarm.phase == ALARM_LOCAL_START) {
        tx_alarm_local(true);
        bk4829_set_audio_gate(true);
        panel_task.alarm.phase = ALARM_LOCAL_GATE;
        panel_task.alarm.due = now + 62u;
        return;
    }
    if (panel_task.alarm.phase == ALARM_LOCAL_GATE) {
        bk4829_write_register(0x50, 0x3b18);
        panel_task.alarm.phase = ALARM_SWEEP;
        panel_task.alarm.due = now + 10u;
        return;
    }
    if (panel_task.alarm.phase == ALARM_TAIL) {
        tx_board_stop();
        tx_alarm_local(false);
        bk4829_set_audio_gate(true);
        transmitting = TX_ALARM_LOCAL;
        panel_task.alarm.phase = ALARM_SWEEP;
        panel_task.alarm.due = now + 30u;
        return;
    }
    if (panel_task.alarm.phase == ALARM_LISTEN) {
        bk4829_squelch_poll(now);
        uint32_t started = tx_started;
        uint16_t timeout = tx_timeout;
        if (!start_transmission(TX_ALARM_RF, now)) {
            stop_voice(now);
            return;
        }
        tx_started = started;
        tx_timeout = timeout;
        tx_alarm_burst();
        panel_task.alarm.step = 0;
        panel_task.alarm.phase = ALARM_SWEEP;
        panel_task.alarm.due = now + 87u;
        return;
    }
    panel_task.alarm.step = (panel_task.alarm.step + 1u) % 41u;
    tx_alarm_pitch(panel_task.alarm.step);
    panel_task.alarm.due = now + 10u;
    if (!panel_task.alarm.cycle || ++panel_task.alarm.ticks != 512u)
        return;
    panel_task.alarm.ticks = 0;
    if (transmitting == TX_ALARM_RF) {
        bk4829_set_audio_gate(false);
        if (panel_task.alarm.tail) {
            bk4829_write_register(panel_task.alarm.digital ? 0x52 : 0x07,
                                  panel_task.alarm.digital ? 0x828f : 0x046f);
            bk4829_write_register(0x51, panel_task.alarm.digital ? 0x8040 : 0x9040);
        }
        panel_task.alarm.phase = ALARM_TAIL;
        panel_task.alarm.due = now + panel_task.alarm.tail;
    } else {
        /* 间歇末先恢复接收并允许静噪取样，再次开 PA 前重验频段、电池、校准和忙锁。 */
        if (!tune(&sides[selected].active)) {
            stop_voice(now);
            return;
        }
        listen_side = selected;
        panel_task.alarm.phase = ALARM_LISTEN;
        panel_task.alarm.due = now + 20u;
    }
}

void panel_ptt_digit(uint8_t key, bool pressed, uint32_t now)
{
    if (transmitting == TX_PTT && ptt_raw && !tx_id_active())
        tx_dial_key(key, pressed, &sides[selected].active, now);
}

bool panel_cancel_tone_key(uint8_t key, bool pressed)
{
    if (consumed_tone_key != 255 && key == consumed_tone_key) {
        if (!pressed)
            consumed_tone_key = 255;
        return true;
    }
    if (pressed && (transmitting == TX_1750 || transmitting == TX_END || transmitting == TX_VOX ||
                    transmitting == TX_CALL_REPLY || transmitting == TX_CALL_WAIT ||
                    transmitting == TX_ALARM_RF || transmitting == TX_ALARM_LOCAL)) {
        consumed_tone_key = key;
        stop_voice(hal_millis());
        return true;
    }
    return false;
}

#if K10_FEATURE_APRS
static bool begin_aprs(uint32_t now)
{
    if (transmitting || ptt_raw || !ptt_released)
        return false;
    bk4829_squelch_poll(now);
    rx_adc_stop();
    if (start_transmission(TX_APRS, now)) {
        /* 独立的最长帧限时也约束无 TOT 配置时的定时器异常。 */
        tx_started = now;
        tx_timeout = 16;
        return true;
    }
    return false;
}

bool panel_aprs_tx_start(void)
{
    return receiver_current() == RECEIVE_APRS && begin_aprs(hal_millis());
}

void panel_aprs_schedule_poll(uint32_t now)
{
    bool reply = receiver_aprs_reply_due(now);
    if ((!reply && !aprs_schedule_due(now)) || !ptt_released || ptt_raw || !panel_idle_for_lock())
        return;
    const struct side *side = &sides[selected];
    if (reply) {
        if (side->active.audio == CHANNEL_FM && !channel_is_weather(side->index) &&
            receiver_aprs_prepare_reply(now) && begin_aprs(now))
            receiver_aprs_begin_prepared(now);
        else
            receiver_aprs_finished(now, false);
        return;
    }
    aprs_schedule_attempt(now);
    if (side->active.audio == CHANNEL_FM && !channel_is_weather(side->index) &&
        receiver_aprs_prepare_beacon(now) && begin_aprs(now))
        receiver_aprs_begin_prepared(now);
}

static bool stop_packet(void)
{
    bool tuned = true;
    if (tx_packet(transmitting)) {
        receiver_aprs_finished(hal_millis(), aprs_modem_completed());
        aprs_tx_abort();
        tx_board_stop();
        transmitting = TX_OFF;
        if (receiver_current() == RECEIVE_IDLE) {
            tuned = tune(&sides[selected].active);
            if (!tuned)
                notice = "RX TUNE FAILED";
            watch_reset(hal_millis());
        }
        dirty = true;
    }
    return tuned;
}

void panel_aprs_tx_stop(void)
{
    if (transmitting == TX_APRS_BOT) cancel_call();
    (void)stop_packet();
}
#endif

static bool tx_expired(uint32_t now)
{
    return tx_timeout && now - tx_started >= 500u * tx_timeout;
}

static void finish_voice(uint32_t now)
{
#if K10_FEATURE_APRS
    bool beacon = panel_task.ptt.eot && ptt_released && !ptt_raw &&
                  !tx_expired(now) && tx_end_completed(now);
    uint32_t started = tx_started;
#endif
    if (!stop_voice(now))
        return;
#if K10_FEATURE_APRS
    /* 0x08012164：先结束语音及尾消，返回接收；需要时才在松开电平重新申请发信标。 */
    if (beacon && receiver_aprs_prepare_beacon(now)) {
        bk4829_squelch_poll(now);
        if (start_transmission(TX_APRS_EOT, now))
            tx_started = started;
    }
#endif
}

void panel_ptt_input(bool raw_pressed, uint8_t events, uint32_t now)
{
    if (raw_pressed) {
        (void)signaling_dismiss_ring();
        (void)signaling_take_reply();
        bk4829_key_beep_stop();
    }
    if (raw_pressed != ptt_raw)
        panel_wake_rx(now);
#if K10_FEATURE_APRS
    if (transmitting == TX_APRS_BOT) {
        if (!raw_pressed) {
            panel_aprs_tx_stop();
            ptt_raw = ptt_candidate = false;
            ptt_released = true;
        }
        return;
    }
    if (tx_packet(transmitting)) {
        if (raw_pressed) {
            (void)receiver_aprs_cancel_reply();
            panel_aprs_tx_stop();
            ptt_raw = true;
            ptt_candidate = ptt_released = false;
        }
        return;
    }
    if (raw_pressed && receiver_aprs_cancel_reply()) {
        /* 和正在发包时一致，抢占应答的同一次闭合必须完整松开才接收下一次 PTT。 */
        ptt_raw = true;
        ptt_candidate = ptt_released = false;
        if (receiver_current() == RECEIVE_APRS)
            exit_feature();
        return;
    }
#endif
    if (transmitting == TX_END || transmitting == TX_1750 || transmitting == TX_VOX ||
        transmitting == TX_CALL_REPLY || transmitting == TX_CALL_WAIT || transmitting == TX_ALARM_RF || transmitting == TX_ALARM_LOCAL) {
        if (raw_pressed) {
            stop_voice(now);
            ptt_raw = true;
            ptt_candidate = ptt_released = false;
        }
        return;
    }
    if (!raw_pressed) {
        ptt_released = true;
        ptt_raw = ptt_candidate = false;
        if (transmitting == TX_PTT) {
            /* 0x0801214C：CW 松手沿先撤功放，再复位手拨音与接收通路。 */
            if (sides[selected].active.audio == CHANNEL_CW) {
                stop_voice(now);
                return;
            }
            tx_dial_cancel();
            if (tx_id_active())
                stop_voice(now);
            else if (tx_end_begin(now))
                transmitting = TX_END;
            else
                finish_voice(now);
        }
        return;
    }
    if (!ptt_raw) {
        ptt_raw = true;
        /* 先在独占工具退出前记录本次来源。同一按压只做一件事，松手后才接受新一轮。 */
        ptt_candidate = ptt_released && side_action_available() && scan_state == SCAN_IDLE && !monitor;
        ptt_released = false;
        panel_ptt();
    }
    if (ptt_candidate && (events & KEYPAD_PTT_PRESS)) {
        ptt_candidate = false;
        if (!start_transmission(TX_PTT, now))
            cancel_call();
    }
}

static void watch_step(uint32_t now)
{
    unsigned next = watch_hold_s ? listen_side ^ 1u : selected;
    const struct channel *channel = &sides[next].active;
#if K10_FEATURE_WX
    struct channel preset;
    uint16_t weather = scan_weather;
    if (channel_is_weather(weather)) {
        if (channel_is_weather(sides[0].index) && channel_is_weather(sides[1].index) && watch_hold_s)
            next = 0;
        channel = &sides[next].active;
        if (channel_is_weather(sides[next].index)) {
            weather = WEATHER_FIRST + (weather - WEATHER_FIRST + 1u) % WEATHER_COUNT;
            channels_weather(weather, weather_squelch, &preset);
            channel = &preset;
        }
    }
#endif
    if (tune(channel)) {
        listen_side = next;
#if K10_FEATURE_WX
        scan_weather = weather;
#endif
    } else {
        /* 调谐读回失败后回到主侧；原有 A/B 选择、用户书签不变。 */
        (void)tune(&sides[selected].active);
        watch_reset(now);
        notice = "RX TUNE FAILED";
        dirty = true;
    }
    had_carrier = false;
    watch_wait(now, 100);
}

static void watch_poll(uint32_t now)
{
    if (menu || digits || monitor || memory_menu_active() || factory_menu_active())
        return;
    bool scanning = watch_hold_s != 0;
#if K10_FEATURE_WX
    scanning |= channel_is_weather(scan_weather);
#endif
    if (!scanning)
        return;
    bool carrier = bk4829_carrier_present();
#if K10_FEATURE_WX
    if (channel_is_weather(scan_weather) && channel_is_weather(sides[listen_side].index)) {
        if (weather_receiving(now, carrier))
            return;
    } else
#endif
    {
        /* 原厂收到载波先给亚音判断一秒。开门持续占用当前侧，闭门后再计回复时长。 */
        if (carrier && !had_carrier)
            watch_wait(now, 1000);
        had_carrier = carrier;
        if (bk4829_receiving()) {
            was_receiving = true;
            return;
        }
        if (was_receiving) {
            watch_wait(now, watch_hold_s * 1000u);
            was_receiving = false;
        }
    }
    if (now - watch_since < watch_delay)
        return;

    watch_step(now);
}

/* 普通主循环每 10 ms 收取静噪事件。睡眠期间仍轮询键盘、显示和后台定位。 */
static bool saver_poll(uint32_t now)
{
    if (!saver_ratio)
        return false;
    bool busy = bk4829_carrier_present() || bk4829_receiving();
    if (busy || saver_busy) {
        /* 有载波立即退出省电，包括等待亚音的阶段；最后闭门后重新计十秒。 */
        panel_wake_rx(now);
        saver_busy = busy;
        return false;
    }
    if ((int32_t)(now - saver_due) < 0)
        return saver_phase != SAVER_IDLE;
    if (saver_phase == SAVER_IDLE) {
        if (ptt_raw || !panel_idle_for_lock() || !bk4829_rx_hz()
#if K10_FEATURE_WX
            || channel_is_weather(scan_weather)
#endif
        ) {
            panel_wake_rx(now);
            return false;
        }
        /* 同拍调度的正常换侧先执行，原厂 0x0800D596 位于省电入口之前。 */
        watch_poll(now);
    } else if (saver_phase == SAVER_SLEEP ||
               (saver_phase == SAVER_FIRST && watch_hold_s)) {
        if (saver_phase == SAVER_SLEEP) {
            bk4829_rx_sleep(false);
            saver_phase = SAVER_FIRST;
        } else {
            saver_phase = SAVER_SECOND;
        }
        if (watch_hold_s)
            watch_step(now);
        saver_due = now + 100u;
        return true;
    }
    bk4829_rx_sleep(true);
    saver_phase = SAVER_SLEEP;
    saver_due = now + 100u * saver_ratio;
    return true;
}

void panel_poll(uint32_t now)
{
    cps_bt_background_poll();
#if K10_FEATURE_APRS
    if (tx_packet(transmitting)) {
        bool expired = tx_expired(now) || (transmitting != TX_APRS && now - panel_task.ptt.packet_at >= 8000u);
        if (expired || (receiver_current() == RECEIVE_IDLE && !aprs_modem_busy())) {
            bool voice = transmitting == TX_APRS_BOT && !expired && aprs_modem_completed() && ptt_raw;
            uint32_t started = tx_started;
            if (stop_packet() && voice && start_transmission(TX_PTT_RESUME, now))
                tx_started = started;
            else
                cancel_call();
        }
        receiver_poll(now);
        return;
    }
#endif
    if (transmitting) {
        if (tx_expired(now)) {
            stop_voice(now);
            notice = "TX TIMEOUT";
        } else if (transmitting == TX_ALARM_RF || transmitting == TX_ALARM_LOCAL) {
            alarm_poll(now);
        } else if (transmitting == TX_CALL_REPLY) {
            if (!tx_id_poll(now)) {
                if (tx_id_failed()) stop_voice(now);
                else {
                    transmitting = TX_CALL_WAIT;
                    voice_phase_at = now;
                }
            }
        } else if (transmitting == TX_CALL_WAIT && now - voice_phase_at >= 200u) {
            transmitting = TX_END;
            if (!tx_end_begin(now)) stop_voice(now);
        } else if (transmitting == TX_VOX) {
            if (!bk4829_vox_tx_poll(now)) {
                stop_voice(now);
                notice = "VOX RADIO ERROR";
            } else if (tx_id_poll(now)) {
                voice_phase_at = now;
            } else if (tx_id_failed()) {
                stop_voice(now);
                notice = "TX ID UNAVAILABLE";
            } else if (bk4829_vox_active()) {
                /* 再次讲话也须通过 20 拍；短噪声不会重装一秒的保持计时。 */
                if (bk4829_vox_ready(now))
                    voice_phase_at = now;
            }
            else if (now - voice_phase_at >= 1000u) {
                /* 最后一次有声后等 100 个 10 ms 节拍，正常松口走与 PTT 相同的尾消。 */
                transmitting = TX_END;
                if (!tx_end_begin(now))
                    stop_voice(now);
            }
        } else if (transmitting == TX_END && !tx_end_poll(now))
            finish_voice(now);
        else if (transmitting == TX_PTT && !tx_id_poll(now)) {
            if (tx_id_failed()) {
                stop_voice(now);
                notice = "TX ID UNAVAILABLE";
            } else
                tx_dial_poll(now);
        }
        return;
    }
    if (receiver_active()) {
        receiver_poll(now);
    } else {
        bk4829_squelch_poll(now);
        receiver_background_poll(now);
        if (saver_phase >= SAVER_FIRST && bk4829_vox_rising(now))
            saver_due = now + 400u;
        if (!bk4829_carrier_present() && signaling_take_reply() &&
            !CALL_NUMBER[0] && !bk4829_vox_active() && !receiver_background_audio_active() &&
            ptt_released && !ptt_raw && selected == listen_side && panel_idle_for_lock() &&
            !(bk4829_read_register(0x0c) & 1u) && start_transmission(TX_CALL_REPLY, now))
            return;
        if (side_keys_vox_enabled() && bk4829_vox_active()) {
            if (CALL_NUMBER[0] || !side_action_available() || monitor || scan_state != SCAN_IDLE ||
                !ptt_released || ptt_raw || bk4829_carrier_present() || bk4829_receiving())
                bk4829_vox_block();
            else {
                /* 声音上升沿期间暂缓双守候换台，仍从用户选择的主侧准备发射。 */
                if (bk4829_vox_ready(now) && !start_transmission(TX_VOX, now))
                    bk4829_vox_block();
                return;
            }
        }
        if (receiver_background_audio_active()) bk4829_key_beep_stop();
        if (bk4829_key_beep_poll(now)) return;
        if (saver_poll(now))
            return;
        if (scan_state != SCAN_IDLE)
            scan_poll(now);
        else
            watch_poll(now);
    }
}

enum panel_activity panel_radio_activity(void)
{
    if (transmitting)
        return transmitting == TX_ALARM_LOCAL ? PANEL_IDLE : PANEL_TX;
    if (!receiver_active() && bk4829_receiving()) return PANEL_RX;
#if K10_FEATURE_APRS
    if (bk4829_aprs_carrier()) return PANEL_RX;
#endif
    return PANEL_IDLE;
}

bool panel_redraw(uint32_t now)
{
    if (dirty)
        return true;
    if (receiver_active())
        return now - last_draw >= receiver_refresh_period() && receiver_refresh_needed();
    return !menu && !digits && now - last_draw >= 250u;
}

/* 单独显示频率或编号时将内置数字等比放大。由右向左展开，底页可兼作输入。 */
static void large_channel_text(uint8_t *fb, unsigned page, const char *text)
{
    frontpanel_draw_text(fb, page, text, false);
    uint8_t *bottom = fb + 128u * page;
    uint8_t *top = bottom - 128u;
    for (unsigned x = 6u * strlen(text); x > 0; --x) {
        unsigned bits = bottom[x - 1u], expanded = 0;
        for (unsigned bit = 0; bit < 8; ++bit)
            if (bits & (1u << bit))
                expanded |= 3u << (2u * bit);
        top[2u*x-2u] = top[2u*x-1u] = (uint8_t)expanded;
        bottom[2u*x-2u] = bottom[2u*x-1u] = (uint8_t)(expanded >> 8);
    }
}

/* 原厂 0x08005918 先将 REG67 的低九位除以二，再减本频段 NOR 校准零点。 */
static bool current_dbm(int *dbm)
{
    uint32_t hz = bk4829_rx_hz();
    unsigned band = bk4829_stock_band(hz);
    if (!hz || band >= BK4829_STOCK_BANDS) return false;
    if (meter_band != band) {
        uint16_t zero;
        if (!spi_nor_read(0x20010u + 24u*band,&zero,sizeof zero) || zero < 128 || zero > 224)
            return false;
        meter_zero = (uint8_t)zero;
        meter_band = band;
    }
    uint8_t strength;
    if (!bk4829_read_strength(&strength)) return false;
    *dbm = (int)strength - meter_zero;
    return true;
}

static void draw_meter(uint8_t *fb, unsigned page, int dbm)
{
    char number[6];
    unsigned magnitude = dbm < 0 ? (unsigned)-dbm : (unsigned)dbm;
    number[0] = '-';
    format_decimal(number + (dbm < 0), magnitude);
    memset(fb + page * 128u + 72u,0,56);
    display_small_ascii(fb,page,72,number,false);
    /* 八档严格大于 -120、-117……-99 dBm，后三档沿用原厂第六档的高度。 */
    uint8_t *bars = fb + page * 128u + 96u;
    for (unsigned i = 0; i < 8 && dbm > -120 + 3*(int)i; ++i) {
        unsigned shift = i < 5 ? i : 5;
        bars[4*i] = bars[4*i+1] = (uint8_t)(128u - (32u >> shift));
    }
}

static void draw_side(uint8_t *fb, unsigned i, uint32_t now)
{
    const struct side *side = &sides[i];
    /* 每侧 4 页，每页 8 像素。名称滚动占中间两页，频率固定在末页。 */
    unsigned page = i * 4;
    char heading[] = "A VFO     FM";
    const char *const mode[] = {"FM", "AM", "USB", "CW"};
    heading[0] = (char)('A' + i);
    uint32_t display_hz = side->active.hz;
    unsigned view = side->index < CHANNEL_COUNT ? channel_display_mode : SHOW_FREQUENCY_NAME;
    if (channel_is_weather(side->index)) {
        unsigned number = side->index - WEATHER_FIRST + 1u;
#if K10_FEATURE_WX
        if (i == listen_side && channel_is_weather(scan_weather) && !menu && !digits && !monitor) {
            /* 搜索游标与书签分离；显示已实际调谐的预置频率。 */
            uint32_t hz = bk4829_rx_hz();
            if (hz != 0 && hz != side->active.hz) {
                number = scan_weather - WEATHER_FIRST + 1u;
                display_hz = hz;
            }
        }
#endif
        heading[2] = 'W';
        heading[3] = 'X';
        heading[4] = '-';
        decimal_bytes((uint8_t *)heading + 5, number, 2);
    } else if (side->index != VFO_INDEX) {
        unsigned number = side->index + 1u;
        heading[2] = 'C';
        heading[3] = 'H';
        heading[4] = '-';
        decimal_bytes((uint8_t *)heading + 5, number, 3);
    }
    heading[10] = '\0';
    frontpanel_draw_text(fb, page, view == SHOW_CHANNEL_ID ? (i ? "B MR" : "A MR") : heading, i == selected);
    int dbm;
    bool show_meter = signal_meter && i == listen_side && !transmitting && !digits &&
                      scan_state == SCAN_IDLE && current_dbm(&dbm);
    if (side->index == call_channel)
        frontpanel_draw_text_at(fb,page,48,"*",i == selected);
    frontpanel_draw_text_at(fb, page, show_meter ? 54 : 60, mode[side->active.audio], i == selected);
#if K10_FEATURE_WX
    if (i == listen_side && weather_state == WX_ALERT)
        frontpanel_draw_text_at(fb, page, 92, "ALERT", true);
    else
#endif
    if (i == selected && transmitting)
        frontpanel_draw_text_at(fb, page, 100, transmitting == TX_1750 ? "1750" :
                                transmitting == TX_ALARM_LOCAL ? "ALM" : "TX", true);
    else if (show_meter)
        draw_meter(fb,page,dbm);
    else if (i == listen_side && bk4829_receiving())
        frontpanel_draw_text_at(fb, page, 100, monitor ? "MON" : "RX", true);
    else if (i == selected)
        frontpanel_draw_text_at(fb, page, 100, scan_state != SCAN_IDLE ? "SCAN" : watch_hold_s ? "DW" : "RX", true);

    char frequency[16], clock[9];
    format_frequency(frequency, display_hz);
    if (i == selected && notice) {
        frontpanel_draw_text(fb, page + 1u, notice, false);
    } else if (i == selected && digits) {
        const char *prompt = channel_is_weather(side->index) ? "WX 01-10" :
                             side->index == VFO_INDEX ? "FREQ KHZ  MENU=SET" : "CHANNEL  MENU=SET";
        frontpanel_draw_text(fb, page + 1u, prompt, false);
        frontpanel_draw_text(fb, page + 2u, entry, false);
    } else if (i != selected && !digits && side_keys_clock(clock)) {
        frontpanel_draw_text(fb, page + 1u, clock, false);
    } else if (i == listen_side && bk4829_received_digits()[0]) {
        display_channel_name(fb, page + 1u, (const uint8_t *)bk4829_received_digits(), 0);
    } else if (view == SHOW_CHANNEL_ID || view == SHOW_FREQUENCY) {
        heading[8] = '\0';
        large_channel_text(fb, page + 3u, view == SHOW_CHANNEL_ID ? heading + 2 : frequency);
        if (view == SHOW_FREQUENCY)
            frontpanel_draw_text_at(fb, page + 3u, 110, "MHZ", false);
        return;
    } else {
        const uint8_t *name = side->active.name;
        if (!name[0] && side->index < CHANNEL_COUNT) {
            /* 原厂 0x08015C98 用 CH.001 区分空名与显式编号 CH-001。 */
            heading[4] = '.';
            heading[8] = '\0';
            name = (const uint8_t *)heading + 2;
        }
        display_channel_name(fb, page + 1u, name, now - side->changed_at);
    }

    if (view == SHOW_FREQUENCY || view == SHOW_FREQUENCY_NAME) {
        frontpanel_draw_text(fb, page + 3u, frequency, false);
        frontpanel_draw_text_at(fb, page + 3u, 66, "MHZ", false);
    }
}

void panel_draw(uint8_t *framebuffer, uint32_t now)
{
    dirty = false;
    last_draw = now;
    if (receiver_draw(framebuffer, now)) {
        if (receiver_current() == RECEIVE_CPS && notice)
            frontpanel_draw_text(framebuffer, 6, notice, false);
        return;
    }
    memset(framebuffer, 0, DISPLAY_FRAMEBUFFER_SIZE);
    if (factory_menu_active()) {
        factory_menu_draw(framebuffer, now);
        return;
    }
    if (memory_menu_active()) {
        memory_menu_draw(framebuffer);
        return;
    }
    if (menu) {
        /* 按启用项紧凑排列。CW 与 FT8 同时启用时共用一行，使全开时也能显示退出键。 */
        static const char *const rows[] = {
#if K10_FEATURE_BK_SPECTRUM
            "1 RF SPECTRUM",
#endif
#if K10_FEATURE_DOPPLER
            "2 SATELLITE / GPS",
#endif
#if K10_FEATURE_CW && K10_FEATURE_FT8
            "3 CW       4 FT8",
#elif K10_FEATURE_CW
            "3 CW",
#elif K10_FEATURE_FT8
            "4 FT8",
#endif
#if K10_FEATURE_SI4732
            "5 FM SPECTRUM",
#elif K10_FEATURE_BK1080
            "5 FM RADIO",
#endif
            "6 MEMORY 7 VFO DN CPS", "8 MONITOR  9 MODE",
#if K10_FEATURE_WX
            "0 WX   UP SCAN   EXIT"
#else
            "UP SCAN    EXIT"
#endif
        };
        frontpanel_draw_text(framebuffer, 0, "K10 PRO V7   MENU MEM", true);
        for (unsigned row = 0; row < sizeof rows / sizeof rows[0]; ++row)
            frontpanel_draw_text(framebuffer, row + 1u, rows[row], false);
    } else {
        draw_side(framebuffer, 0, now);
        draw_side(framebuffer, 1, now);
        battery_draw(framebuffer);
        if (saver_phase != SAVER_IDLE) {
            /* 0x0801741E 在两段接收窗口也保留 S 标，原图来自 0x0801F0F8。
             * 将 A 移入它之后的空格，保留原机左上角位置和整行信道、场强。 */
            static const uint8_t symbol[] = {0x26,0x49,0x49,0x49,0x49,0x32};
            memcpy(framebuffer + 6, framebuffer, 6);
            memcpy(framebuffer, symbol, sizeof symbol);
        }
        if (key_lock_active())
            frontpanel_draw_text_at(framebuffer, 7, 102, "LOCK", true);
    }
}
