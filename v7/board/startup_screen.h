#ifndef V7_STARTUP_SCREEN_H
#define V7_STARTUP_SCREEN_H
#include <stdbool.h>
#include <stdint.h>
/* 返回是否需要显示开机帧。缓冲区沿用主界面 128×64/每页8行的格式。 */
bool startup_screen_draw(uint8_t framebuffer[1024]);
#endif
