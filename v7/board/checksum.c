#include "crc32.h"
#include "k10/spi_nor.h"

uint32_t crc32_update(uint32_t state, const uint8_t *data, unsigned size)
{
    while (size--) {
        state ^= *data++;
        for (unsigned bit = 0; bit < 8; ++bit)
            state = (state >> 1) ^ ((0u - (state & 1u)) & UINT32_C(0xedb88320));
    }
    return state;
}

/* 内存块和 NOR 镜像采用同一 CRC32，流式计算则显式传递当前状态。 */
uint32_t crc32_bytes(const void *bytes, unsigned length)
{
    return ~crc32_update(UINT32_MAX, bytes, length);
}

uint16_t crc16_x25(const uint8_t *data, unsigned length)
{
    uint16_t crc = 0xffff;
    while (length--) {
        crc ^= *data++;
        for (unsigned bit = 0; bit < 8; ++bit)
            crc = (crc >> 1) ^ ((crc & 1u) ? 0x8408u : 0);
    }
    return (uint16_t)~crc;
}

bool nor_crc32(uint32_t address, unsigned length, uint8_t *scratch, unsigned chunk, uint32_t *out)
{
    uint32_t state = UINT32_MAX;
    while (length) {
        unsigned n = length < chunk ? length : chunk;
        if (!spi_nor_read(address, scratch, n))
            return false;
        state = crc32_update(state, scratch, n);
        address += n;
        length -= n;
    }
    *out = ~state;
    return true;
}
