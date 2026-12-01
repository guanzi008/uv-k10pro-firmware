#ifndef V7_SETTINGS_PICTURE_H
#define V7_SETTINGS_PICTURE_H
#include <stdbool.h>
#include <stdint.h>
#include "k10/nor_settings.h"

#define K10_PICTURE_BASE     0x45000u
#define K10_PICTURE_BYTES    1032u
#define K10_PICTURE_JOB      UINT32_C(0x51c4e29a)
#define K10_PICTURE_INCOMING (K10_SETTINGS_MEMORY + 0x100u)
#define K10_PICTURE_ORIGINAL (K10_SETTINGS_MEMORY + 0x800u)
bool settings_picture_block(unsigned offset,const uint8_t *data,unsigned count);
bool settings_picture_resume(void);
bool settings_picture_sources(uint32_t before,uint32_t after);

/* 由原有三扇区事务服务提供的图片专用入口，固定目标和工作地址。 */
bool settings_picture_workspace(bool claim);
void settings_picture_will_publish(void);
bool settings_picture_publish(uint32_t before,uint32_t after);
#endif
