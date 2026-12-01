#include "fields.h"

bool unsigned_field(const char *s, size_t length, unsigned *value)
{
    /* 定长 NMEA/TLE 字段可能没有尾零。最多九位可保证十进制累乘不溢出 uint32_t。 */
    if (!length || length > 9) {
        return false;
    }
    unsigned n = 0;
    for (size_t i = 0; i < length; ++i) {
        if (!digit(s[i])) {
            return false;
        }
        n = 10 * n + (unsigned)(s[i] - '0');
    }
    *value = n;
    return true;
}

bool decimal_field(const char *s, size_t length, double *value)
{
    while (length && *s == ' ') {
        ++s;
        --length;
    }
    bool negative = length && *s == '-';
    if (length && (negative || *s == '+')) {
        ++s;
        --length;
    }
    bool fraction = false;
    unsigned digits = 0;
    double result = 0;
    double scale = 1;
    for (size_t i = 0; i < length; ++i) {
        if (s[i] == '.' && !fraction) {
            fraction = true;
        } else if (digit(s[i]) && digits < 16) {
            ++digits;
            result = 10 * result + s[i] - '0';
            if (fraction) {
                scale *= 10;
            }
        } else {
            return false;
        }
    }
    if (!digits) {
        return false;
    }
    *value = (negative ? -result : result) / scale;
    return true;
}

unsigned days_in_year(unsigned year)
{
    return 365 + (year % 4 == 0 && (year % 100 != 0 || year % 400 == 0));
}

int days_since_1970(unsigned year, unsigned month, unsigned day)
{
    static const unsigned start[] = {0, 31, 59, 90, 120, 151, 181, 212, 243, 273, 304, 334, 365};
    if (year < 1957 || year > 2099 || month < 1 || month > 12) {
        return -32768;
    }
    unsigned leap = days_in_year(year) - 365;
    unsigned days_in_month = start[month] - start[month - 1] + (month == 2 ? leap : 0);
    if (day == 0 || day > days_in_month) {
        return -32768;
    }
    int elapsed = 0;
    for (unsigned y = 1970; y < year; ++y) {
        elapsed += (int)days_in_year(y);
    }
    for (unsigned y = year; y < 1970; ++y) {
        elapsed -= (int)days_in_year(y);
    }
    return elapsed + (int)(start[month - 1] + (month > 2 ? leap : 0) + day - 1);
}
