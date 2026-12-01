#ifndef V7_CPS_SETTINGS_H
#define V7_CPS_SETTINGS_H
#include <stdbool.h>
#include <stdint.h>

/* PC 的公开结构窗口。两个空隙仍由正式结构占位，写入时逐字节要求保留。
 * 0x14000 的第二组设置同时含有非公开控制字段，没有加入窗口。 */
enum cps_group { CPS_VFO, CPS_RADIO, CPS_GENERAL, CPS_BOOKMARKS, CPS_SCAN, CPS_CONTACTS, CPS_APRS, CPS_MESSAGES, CPS_NO_GROUP };
enum cps_group cps_phone_group(uint32_t address, unsigned count);
enum cps_group cps_config_group(uint32_t address, unsigned count);

bool cps_fields_valid(enum cps_group group, uint32_t address, const uint8_t *data,
                      const uint8_t *old, unsigned count);
bool cps_fields_readable(enum cps_group group, uint32_t address, const uint8_t *data, unsigned count);
bool settings_read_public(uint32_t address, uint8_t *data, unsigned count);
bool settings_import_public(uint32_t address, const uint8_t *data, unsigned count);
#endif
