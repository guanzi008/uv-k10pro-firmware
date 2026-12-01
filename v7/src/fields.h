#ifndef K10_FIELDS_H
#define K10_FIELDS_H

#include <stdbool.h>
#include <stddef.h>

static inline bool digit(char c)
{
    return c >= '0' && c <= '9';
}

bool decimal_field(const char *s, size_t length, double *value);
bool unsigned_field(const char *s, size_t length, unsigned *value);
unsigned days_in_year(unsigned year);
/* 支持公历 1957–2099 年，日期无效返回 −32768，1970 年以前的有效值也允许为负。 */
int days_since_1970(unsigned year, unsigned month, unsigned day);

#endif
