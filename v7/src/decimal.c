#include "decimal.h"

unsigned decimal_bytes(uint8_t *out, unsigned value, unsigned width)
{
    unsigned used = 0;
    do {
        out[used++] = (uint8_t)('0' + value % 10u);
        value /= 10u;
    } while (value || used < width);
    for (unsigned i = 0; i < used / 2u; ++i) {
        uint8_t saved = out[i];
        out[i] = out[used - 1u - i];
        out[used - 1u - i] = saved;
    }
    return used;
}

char *format_number(char *out, unsigned value, unsigned width)
{
    out += decimal_bytes((uint8_t *)out, value, width);
    *out = 0;
    return out;
}

char *format_decimal(char *out, unsigned value)
{
    return format_number(out, value, 1);
}
