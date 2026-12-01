#ifndef V7_CHANNEL_DISPLAY_H
#define V7_CHANNEL_DISPLAY_H

#include "channels.h"
#include "decimal.h"

#define DISPLAY_NAME_END UINT32_MAX  /* 输入长文本时固定显示包含光标的末尾。 */
void display_channel_name(uint8_t *framebuffer, unsigned page,
                          const uint8_t *name, uint32_t elapsed);
void display_small_ascii(uint8_t *framebuffer, unsigned page, unsigned x, const char *text, bool inverted);
char *format_frequency(char *text, uint32_t hz);

#endif
