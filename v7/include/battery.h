#ifndef V7_BATTERY_H
#define V7_BATTERY_H
#include <stdbool.h>
#include <stdint.h>

void battery_poll(void);
bool battery_centivolts(uint16_t *value);
void battery_draw(uint8_t *framebuffer);
#endif
