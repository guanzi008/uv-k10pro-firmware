#ifndef K10_DECIMAL_H
#define K10_DECIMAL_H

#include <stdint.h>

/* ASCII 数字。帧字段只写数字，字符串接口另补结束符。调用方提供至少 max(10, width) 的空间或已知数值上界。 */
unsigned decimal_bytes(uint8_t *out, unsigned value, unsigned width);
char *format_number(char *out, unsigned value, unsigned width);
char *format_decimal(char *out, unsigned value);

#endif
