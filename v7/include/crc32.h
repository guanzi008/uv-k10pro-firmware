#ifndef V7_CRC32_H
#define V7_CRC32_H

#include <stdint.h>
#include <stdbool.h>

/* NOR 补丁与保存日志均采用 IEEE 反射多项式，初值和末次取反由调用方处理。 */
uint32_t crc32_update(uint32_t state, const uint8_t *data, unsigned size);
uint32_t crc32_bytes(const void *bytes,unsigned length);
uint16_t crc16_x25(const uint8_t *data, unsigned size);
bool nor_crc32(uint32_t address, unsigned size, uint8_t *scratch, unsigned chunk, uint32_t *out);

#endif
