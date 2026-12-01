#ifndef V7_NAME_EDITOR_H
#define V7_NAME_EDITOR_H

#include "channels.h"

#define NAME_EDITOR_BYTES (K10_FEATURE_APRS ? 48u : CHANNEL_NAME_BYTES)
struct name_editor {
    uint32_t key_at;
    uint16_t code;
    uint8_t text[NAME_EDITOR_BYTES + 1], length, limit, mode, key, taps, code_digits;
    bool changed;
};

/* 输入保持原厂 16 B 名称格式。区位码在第四位验证后追加完整双字节。 */
void name_editor_open(struct name_editor *edit, const uint8_t *raw, unsigned bytes, unsigned limit);
bool name_editor_key(struct name_editor *edit, uint8_t key, uint32_t now, bool callsign);
void name_editor_hint(const struct name_editor *edit, char text[17]);

#endif
