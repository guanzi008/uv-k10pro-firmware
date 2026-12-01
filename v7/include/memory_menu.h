#ifndef V7_MEMORY_MENU_H
#define V7_MEMORY_MENU_H
#include <stdbool.h>
#include <stdint.h>
struct channel;
enum memory_action { MEMORY_CHOOSE, MEMORY_SAVE, MEMORY_DELETE };
void memory_menu_open(enum memory_action action);
void memory_menu_close(void);
bool memory_menu_active(void);
/* 返回实际改动的目标索引，其他按键及取消返回 UINT16_MAX。 */
uint16_t memory_menu_key(uint8_t key, unsigned side, uint16_t index, const struct channel *channel);
void memory_menu_draw(uint8_t *fb);
void memory_menu_draw_action(uint8_t *fb, bool english);
#endif
