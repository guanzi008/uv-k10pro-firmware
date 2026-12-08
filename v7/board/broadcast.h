#ifndef K10_BROADCAST_H
#define K10_BROADCAST_H

#include <stdbool.h>
#include <stdint.h>

/* 2–4 选原厂 LW/MW/SW 台组，5–6 是 FM 频谱保留的 SSB 快捷入口。 */
void broadcast_select(uint8_t key);
bool broadcast_editing(void);
void broadcast_key(uint8_t key, bool radio_page);
void broadcast_poll(void);
void broadcast_draw(uint8_t *framebuffer, bool radio_page, const char *notice);
void broadcast_fm_failed(void);
uint16_t broadcast_reference_clock(void);
bool broadcast_save_selection(void);
bool broadcast_pause(void);
void broadcast_resume(void);
bool broadcast_close(void);

#endif
