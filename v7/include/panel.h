#ifndef V7_PANEL_H
#define V7_PANEL_H

#include <stdbool.h>
#include <stdint.h>

struct keypad_state;

void panel_init(void);
/* FT8 译码期间只采样键盘并暂存输入，退出当前译码后再由主循环分发。 */
bool panel_keypad_sample_deferred(void);
/* input 指向调用方可写的键盘状态。 */
bool panel_take_deferred_key(struct keypad_state *input);
#if K10_FEATURE_SI4732 || K10_FEATURE_BK1080
bool panel_broadcast_rx_tune(void);
#endif
void panel_ptt_digit(uint8_t key, bool pressed, uint32_t now);
void panel_side_alarm(uint32_t now);
bool panel_battery_available(void);
bool panel_take_display_change(void);
enum panel_activity { PANEL_IDLE, PANEL_RX, PANEL_TX };
enum panel_activity panel_radio_activity(void);
bool panel_side_blocked(void);
bool panel_cancel_tone_key(uint8_t key, bool pressed);
bool panel_idle_for_lock(void);
void panel_save_failed(void);
void panel_wake_rx(uint32_t now);
void panel_screen_key(void);
void panel_screen_half_second(void);
void panel_side_power(uint32_t now);
void panel_side_monitor(uint32_t now);
void panel_side_scan(uint32_t now);
void panel_side_broadcast(uint32_t now);
void panel_side_1750(uint32_t now);
#if K10_FEATURE_APRS
void panel_side_aprs(bool beacon, uint32_t now);
bool panel_aprs_rx_tune(void);
bool panel_aprs_tx_start(void);
void panel_aprs_tx_stop(void);
void panel_aprs_schedule_poll(uint32_t now);
uint16_t panel_aprs_channel(bool receiving, uint32_t *hz);
#endif
void panel_matrix_key(uint8_t key, uint8_t events, uint32_t now);
void panel_key_long(uint8_t key, uint32_t now);
void panel_key(uint8_t key, uint32_t now);
void panel_ptt(void);
void panel_ptt_input(bool raw_pressed, uint8_t events, uint32_t now);
void panel_poll(uint32_t now);
bool panel_redraw(uint32_t now);
void panel_draw(uint8_t *framebuffer, uint32_t now);

#endif
