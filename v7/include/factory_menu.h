#ifndef V7_FACTORY_MENU_H
#define V7_FACTORY_MENU_H

#include <stdbool.h>
#include <stdint.h>

void factory_menu_open(unsigned side, uint16_t channel, uint32_t nominal_hz, uint8_t bands);
void factory_menu_set_channel(unsigned side, uint16_t channel, uint32_t nominal_hz, uint8_t bands);
bool factory_menu_active(void);
unsigned factory_menu_side(void);
enum factory_menu_action { FACTORY_HANDLED, FACTORY_SAVED, FACTORY_WRITE_SMS, FACTORY_CALL, FACTORY_REBOOT };
enum factory_menu_action factory_menu_key(uint8_t key, const char **draft);
void factory_menu_close(void);
void factory_menu_draw(uint8_t *framebuffer, uint32_t now);

#endif
