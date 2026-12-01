#include "gnss.h"
#include "fields.h"

#include <string.h>

static int hex_digit(char c)
{
    if (digit(c)) {
        return c - '0';
    }
    c &= 0x5f;
    return c >= 'A' && c <= 'F' ? c - 'A' + 10 : -1;
}

static bool utc_second(const char *field, double *second)
{
    unsigned hour, minute;
    double sec;
    size_t length = strlen(field);
    if (length < 6 || !unsigned_field(field, 2, &hour) ||
        !unsigned_field(field + 2, 2, &minute) || !digit(field[4]) || !digit(field[5]) ||
        (length > 6 && field[6] != '.') || !decimal_field(field + 4, length - 4, &sec) ||
        hour > 23 || minute > 59 || sec >= 60) {
        return false;
    }
    *second = (double)(3600 * hour + 60 * minute) + sec;
    return true;
}

static bool coordinate(const char *field, const char *hemisphere, size_t degree_digits, double *result)
{
    unsigned degrees;
    double minutes;
    size_t length = strlen(field);
    if (length < degree_digits + 2 || !unsigned_field(field, degree_digits, &degrees) ||
        !digit(field[degree_digits]) || !digit(field[degree_digits + 1]) ||
        (length > degree_digits + 2 && field[degree_digits + 2] != '.') ||
        !decimal_field(field + degree_digits, length - degree_digits, &minutes) ||
        minutes >= 60 || strlen(hemisphere) != 1) {
        return false;
    }
    bool latitude = degree_digits == 2;
    bool negative = *hemisphere == (latitude ? 'S' : 'W');
    double value = degrees + minutes / 60;
    if ((!negative && *hemisphere != (latitude ? 'N' : 'E')) || value > (latitude ? 90 : 180)) {
        return false;
    }
    *result = negative ? -value : value;
    return true;
}

static bool rmc(struct gnss_receiver *rx, char *field[], uint32_t now_ms)
{
    if (strcmp(field[2], "V") == 0) {
        rx->valid = false;
        rx->gga_valid = false;
        return true;
    }
    struct gnss_fix fix = {0};
    unsigned day, month, year;
    double second;
    if (strcmp(field[2], "A") != 0 || !utc_second(field[1], &second) ||
        !coordinate(field[3], field[4], 2, &fix.latitude_deg) ||
        !coordinate(field[5], field[6], 3, &fix.longitude_deg) ||
        strlen(field[9]) != 6 || !unsigned_field(field[9], 2, &day) ||
        !unsigned_field(field[9] + 2, 2, &month) || !unsigned_field(field[9] + 4, 2, &year)) {
        return false;
    }
    year += year >= 80 ? 1900 : 2000;
    int elapsed_days = days_since_1970(year, month, day);
    if (elapsed_days < 0) {
        return false;
    }
    fix.utc_s = elapsed_days * 86400.0 + second;
    /* 原厂在 0x08019778/7C 保存 RMC 的第 7、8 字段，精度分别为整节、整度。 */
    double value;
    if (decimal_field(field[7], strlen(field[7]), &value) && value >= 0 && value < 65536) {
        fix.speed_knots = (uint16_t)value;
        fix.has_speed = true;
    }
    if (decimal_field(field[8], strlen(field[8]), &value) && value >= 0 && value < 360) {
        fix.course_deg = (uint16_t)value;
        fix.has_course = true;
    }
    /* 已收到 GSA 时沿用原厂的定位状态门控。只输出 RMC 的模块仍可提供 UTC。 */
    if (rx->gsa_dimension && rx->dimension < 2)
        return true;
    rx->fix = fix;
    rx->fix_ms = now_ms;
    rx->rmc_second_of_day = (uint32_t)second;
    rx->valid = true;
    return true;
}

static bool gsa(struct gnss_receiver *rx, const char *field)
{
    if (field[0] < '1' || field[0] > '3' || field[1] != '\0')
        return false;
    rx->gsa_dimension = (uint8_t)(field[0] - '0');
    if (rx->gsa_dimension == 1)
        rx->dimension = 1;
    if (rx->dimension < 2) {
        rx->valid = false;
        rx->gga_valid = false;
    }
    return true;
}

#if K10_FEATURE_APRS
static uint32_t degree_minutes(const char *field)
{
    uint32_t word = 0;
    while (digit(*field))
        word = word * 10u + (unsigned)(*field++ - '0');
    if (*field == '.')
        ++field;
    for (unsigned i = 0; i < 4; ++i) {
        word *= 10u;
        if (digit(*field))
            word += (unsigned)(*field++ - '0');
    }
    return word;
}
#endif

static bool gga(struct gnss_receiver *rx, char *field[], uint32_t now_ms)
{
    unsigned quality;
    if (!unsigned_field(field[6], strlen(field[6]), &quality)) {
        return false;
    }
    if (quality == 0) {
        rx->valid = false;
        rx->gga_valid = false;
        return true;
    }
    if (rx->gsa_dimension == 1)
        return true;
    double second, altitude, geoid;
    if (!utc_second(field[1], &second) || strcmp(field[10], "M") != 0 ||
        strcmp(field[12], "M") != 0 || !decimal_field(field[9], strlen(field[9]), &altitude) ||
        !decimal_field(field[11], strlen(field[11]), &geoid) ||
        altitude < -1200 || altitude > 20000 || geoid < -200 || geoid > 200) {
        return false;
    }
    /* GSA 从 2D 变为 3D 时，在下一句有效 GGA 才发布新维数。 */
    rx->dimension = rx->gsa_dimension;
    /* GGA 的海拔加大地水准面差距得到椭球高，供 WGS84 站点坐标计算。 */
    rx->gga_altitude_m = altitude + geoid;
#if K10_FEATURE_APRS
    double degrees;
    rx->gga_ns = 0;
    if (coordinate(field[2], field[3], 2, &degrees) && coordinate(field[4], field[5], 3, &degrees)) {
        rx->gga_latitude = degree_minutes(field[2]);
        rx->gga_longitude = degree_minutes(field[4]);
        rx->gga_msl_m = (int16_t)altitude;
        rx->gga_ns = *field[3];
        rx->gga_ew = *field[5];
    }
#endif
    rx->gga_ms = now_ms;
    rx->gga_second_of_day = (uint32_t)second;
    rx->gga_valid = true;
    return true;
}

static bool parse_line(struct gnss_receiver *rx, uint32_t now_ms)
{
    char *line = rx->line;
    if (rx->length < 9) {
        return false;
    }
    char *star = line + rx->length - 3;
    int high = hex_digit(star[1]);
    int low = hex_digit(star[2]);
    if (*star != '*' || high < 0 || low < 0) {
        return false;
    }
    unsigned checksum = 0;
    for (const char *p = line + 1; p < star; ++p) {
        checksum ^= (unsigned char)*p;
    }
    if (checksum != (unsigned)(16 * high + low) || line[6] != ',') {
        return false;
    }
    if (memcmp(line + 3, "GSV", 3) == 0) {
        rx->gsv_seen = true;
        return true;
    }
    bool is_rmc = memcmp(line + 3, "RMC", 3) == 0;
    bool is_gga = memcmp(line + 3, "GGA", 3) == 0;
    bool is_gsa = memcmp(line + 3, "GSA", 3) == 0;
    if (!is_rmc && !is_gga && !is_gsa) {
        return false;
    }
    char *field[13] = {line};
    unsigned count = 1;
    *star = '\0';
    for (char *p = line + 6; p < star && count < 13; ++p) {
        if (*p == ',') {
            *p = '\0';
            field[count++] = p + 1;
        }
    }
    /* 部分接收机会在末尾追加字段，截断最后一个所需字段以便按字符串独立解析。 */
    if (count == 13) {
        char *comma = strchr(field[12], ',');
        if (comma) {
            *comma = '\0';
        }
    }
    if (is_rmc && count >= 10) {
        return rmc(rx, field, now_ms);
    }
    if (is_gsa && count >= 3)
        return gsa(rx, field[2]);
    return is_gga && count == 13 && gga(rx, field, now_ms);
}

bool gnss_feed(struct gnss_receiver *rx, char byte, uint32_t now_ms)
{
    if (byte == '$') {
        rx->line[0] = byte;
        rx->length = 1;
    } else if (rx->length) {
        if (byte == '\r' || byte == '\n') {
            bool accepted = parse_line(rx, now_ms);
            rx->length = 0;
            return accepted;
        }
        if (rx->length < sizeof(rx->line) && byte >= ' ' && byte <= '~') {
            rx->line[rx->length++] = byte;
        } else {
            rx->length = 0;
        }
    }
    return false;
}

bool gnss_snapshot(const struct gnss_receiver *rx, uint32_t now_ms, struct gnss_fix *fix)
{
    uint32_t age = now_ms - rx->fix_ms;
    if (!rx->valid || age > GNSS_FIX_MAX_AGE_MS) {
        return false;
    }
    *fix = rx->fix;
    /* 只合并同一 UTC 整秒且三秒内的 RMC/GGA，防止跨轮定位借用旧高度。 */
    if (rx->gga_valid && now_ms - rx->gga_ms <= GNSS_FIX_MAX_AGE_MS &&
        rx->rmc_second_of_day == rx->gga_second_of_day) {
        fix->altitude_m = rx->gga_altitude_m;
        fix->has_altitude = true;
    }
    fix->utc_s += age * 0.001;
    return true;
}
