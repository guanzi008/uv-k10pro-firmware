#ifndef K10_BROADCAST_H
#define K10_BROADCAST_H

#include <stdbool.h>
#include <stdint.h>

/* 收音机页面内的数字键 2–6 选择 LW/MW/SW/LSB/USB。 */
void broadcast_select(uint8_t key);
bool broadcast_editing(void);
void broadcast_key(uint8_t key);
void broadcast_poll(void);
void broadcast_draw(uint8_t *framebuffer);
void broadcast_fm_failed(void);
uint16_t broadcast_reference_clock(void);
bool broadcast_close(void);

#endif
