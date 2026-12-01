#include "panel.h"
#include "firmware_version.h"
#include "settings.h"
#include "key_lock.h"
#include "side_keys.h"
#include "battery.h"
#include "startup_screen.h"
#include "voice_tx.h"
#include "receive_board.h"
#include "k10/display.h"
#include "k10/hal.h"
#include "k10/keypad.h"
#include "k10/spi_nor.h"

const char k10_firmware_version[] __attribute__((used, section(".firmware_info"))) = K10_VERSION;

static uint8_t backlight_rgb[3];
static uint8_t backlight_reload, backlight_remaining;
static bool activity_colors;
static enum panel_activity last_activity;
static uint32_t half_second_at;
static uint32_t keypad_at;
static bool keypad_ready, deferred_keypad_valid;
static struct keypad_state deferred_keypad;

bool panel_keypad_sample_deferred(void)
{
    /* 接收器回调运行在主循环内，只采样并暂存；按键分派留给本轮返回后的主循环。 */
    uint32_t now = hal_millis();
    if (!keypad_ready || now - keypad_at < KEYPAD_PERIOD_MS)
        return false;
    keypad_at = now;
    struct keypad_state input;
    if (!keypad_poll(now, &input))
        return false;
    if (!input.raw_ptt && !input.events)
        return false;
    deferred_keypad = input;
    deferred_keypad_valid = true;
    return true;
}

bool panel_take_deferred_key(struct keypad_state *input)
{
    if (!deferred_keypad_valid)
        return false;
    *input = deferred_keypad;
    deferred_keypad_valid = false;
    return true;
}

static void normal_backlight(bool on)
{
    if (activity_colors && last_activity != PANEL_IDLE)
        return;
    if (on) (void)display_set_backlight(backlight_rgb[0],backlight_rgb[1],backlight_rgb[2]);
    else (void)display_set_backlight(0,0,0);
}

static void backlight_wake(void)
{
    if (!backlight_reload)
        return;
    if (!backlight_remaining)
        normal_backlight(true);
    backlight_remaining = backlight_reload;
}

static void backlight_init(void)
{
    bool was_on = backlight_remaining || (activity_colors && last_activity != PANEL_IDLE);
    last_activity = PANEL_IDLE;
    backlight_remaining = 0;
    backlight_reload = 0;
    uint8_t mode;
    uint8_t show;
    activity_colors = spi_nor_read(0x13021u,&show,1) && show != 0;
    if (!spi_nor_read(0x1300du, &mode, sizeof mode) || mode > 11u)
        mode = 5u;
    /* 0 常灭，11 常亮，中间档为 1–5、10、15、20、25、30 秒。
     * 原厂装入 2×秒数+1 个半秒节拍，以便任意时刻按键后至少亮足指定时间。 */
    if (mode == 11u) {
        backlight_reload = UINT8_MAX;
    } else if (mode) {
        uint8_t seconds = mode <= 5u ? mode : 5u * (mode - 4u);
        backlight_reload = 2u * seconds + 1u;
    }
    bool have_colors = spi_nor_read(0x13024u, backlight_rgb, sizeof backlight_rgb);
    for (unsigned i = 0; i < sizeof backlight_rgb; ++i) {
        if (!have_colors)
            backlight_rgb[i] = 25u;
        else if (backlight_rgb[i] > 100u)
            backlight_rgb[i] = 50u;
    }
    if (!backlight_reload && was_on)
        (void)display_set_backlight(0, 0, 0);
    else
        backlight_wake();
}

static void backlight_radio(void)
{
    enum panel_activity next = panel_radio_activity();
    if (next == last_activity) return;
    last_activity = next;
    /* 原厂收信入口还会唤醒正常背光。指示启用时，收/发色优先于按键与超时。 */
    if (next == PANEL_RX) backlight_wake();
    if (!activity_colors) return;
    if (next != PANEL_IDLE)
        (void)display_set_backlight(next == PANEL_TX ? 100 : 0,next == PANEL_RX ? 100 : 0,0);
    else {
        if (backlight_remaining) backlight_remaining = backlight_reload;
        normal_backlight(backlight_remaining != 0);
    }
}

static void half_second_poll(uint32_t now, bool lcd, bool ptt)
{
    uint32_t elapsed = now - half_second_at;
    if (elapsed < 500u)
        return;
    /* 半秒时基独立于按键，时间差使用无符号减法处理计数器回绕。
     * 原厂中断只置一个标志，主循环阻塞期间积累的多个节拍合并为一次。 */
    half_second_at = now - elapsed % 500u;
    if (!ptt) panel_screen_half_second();
    key_lock_half_second(!ptt && panel_idle_for_lock());
    if (!ptt && panel_battery_available())
        battery_poll();
    if (lcd && backlight_remaining && backlight_remaining != UINT8_MAX && --backlight_remaining == 0u)
        normal_backlight(false);
}

/* LCD 传输是同步的，返回时已经读完最后一页。限制缓冲区的生存期，
 * 让 FT8 的译码调用栈、NOR 事务与绘屏各自在不同时刻使用 SRAM。 */
static __attribute__((noinline)) bool present_panel(uint32_t now)
{
    uint8_t fb[DISPLAY_FRAMEBUFFER_SIZE];
    panel_draw(fb,now);
    return display_present(fb,sizeof fb);
}

static __attribute__((noinline)) bool present_startup(bool *lcd)
{
    uint8_t fb[DISPLAY_FRAMEBUFFER_SIZE];
    if (!startup_screen_draw(fb))
        return false;
    *lcd = display_present(fb,sizeof fb);
    return *lcd;
}

int main(void)
{
    (void)bk4829_probe();
    uint8_t jedec[3];
    if (spi_nor_init())
        (void)spi_nor_read_jedec(jedec);
    bool lcd = display_init();
    if (lcd)
        backlight_init();
    keypad_ready = keypad_init();
    panel_init();
    side_keys_init();
    key_lock_init();

    bool splash = lcd && settings_recover_committed() && present_startup(&lcd);
    uint32_t splash_at = hal_millis();
    keypad_at = splash_at;
    bool ptt = false, shown_lock = false;
    bool dismiss_ptt = false;
    for (;;) {
        if (hal_power_off_pending()) {
            if (panel_radio_activity() == PANEL_TX)
                tx_board_stop();
            hal_system_reset();
        }
        uint32_t now = hal_millis();
        struct keypad_state input;
        bool have_input = panel_take_deferred_key(&input);
        if (!have_input && keypad_ready && now - keypad_at >= KEYPAD_PERIOD_MS) {
            keypad_at = now;
            have_input = keypad_poll(now, &input);
        }
        if (have_input) {
                /* 开机画面最长保持 2500 ms。用 PTT 唤出主屏时，同一次按住不触发发射。 */
                if (splash && (input.raw_ptt || input.events)) {
                    dismiss_ptt = input.raw_ptt;
                    splash = false;
                }
                if (!input.raw_ptt)
                    dismiss_ptt = false;
                /* PTT 取独立引脚的原始电平。按下沿退出接收工具，按住时屏蔽矩阵按键，
                 * 避免 K 口或组合键产生的同一拍按键又打开面板功能。 */
                panel_ptt_input(input.raw_ptt, dismiss_ptt ? 0u : input.events, now);
                ptt = input.raw_ptt;
                if (ptt && !dismiss_ptt && !(input.events & KEYPAD_PTT_PRESS)) {
                    /* 常规语音已经建立后才转发独立按下/松开动作，启发射同一拍不拨号。 */
                    if (input.events & KEYPAD_RELEASE)
                        panel_ptt_digit(input.previous_key, false, now);
                    if (input.events & KEYPAD_PRESS)
                        panel_ptt_digit(input.key, true, now);
                }
                if (input.events) {
                    key_lock_activity();
                    panel_wake_rx(now);
                }
                bool matrix_action = !ptt && (input.events & (KEYPAD_PRESS | KEYPAD_HELD | KEYPAD_REPEAT));
                if (matrix_action)
                    panel_screen_key();
                if (lcd && (matrix_action || (input.events & KEYPAD_PTT_PRESS)))
                    backlight_wake();
                /* 原厂在矩阵键松开后提交选择，若同一拍有新按键，先保存上一次。 */
                if (input.events & KEYPAD_RELEASE) {
                    if (!ptt)
                        (void)side_key_event(input.previous_key, false,
                                             (input.events & KEYPAD_RELEASE_HELD) != 0, now);
                    if (!settings_flush())
                        panel_save_failed();
                }
                if (matrix_action)
                    panel_matrix_key(input.key, input.events, now);
        }
        if (lcd && panel_take_display_change())
            backlight_init();
        half_second_poll(now, lcd, ptt);
        /* 采样和串口按主循环节奏轮询。刷新 LCD 只在面板需要重绘时占用 SPI。 */
        panel_poll(now);
        if (lcd) backlight_radio();
        if (splash && now - splash_at >= 2500u)
            splash = false;
#if K10_FEATURE_APRS
        if (!splash)
            panel_aprs_schedule_poll(now);
#endif
        if (lcd && !splash && (panel_redraw(now) || shown_lock != key_lock_active())) {
            shown_lock = key_lock_active();
            lcd = present_panel(now);
        }
        hal_idle();
    }
}
