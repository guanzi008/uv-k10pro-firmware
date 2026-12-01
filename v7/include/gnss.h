#ifndef K10_GNSS_H
#define K10_GNSS_H

#include <stdbool.h>
#include <stdint.h>

#define GNSS_FIX_MAX_AGE_MS 3000u

struct gnss_fix {
    double latitude_deg;
    double longitude_deg;
    double altitude_m; /* 匹配到 GGA 时有效，椭球高为海拔加大地水准面差距，单位米。 */
    double utc_s;      /* UTC，单位为自 Unix 纪元起的秒。 */
    bool has_altitude;
    bool has_speed, has_course;
    uint16_t speed_knots, course_deg;  /* RMC 的对地航速和真航向，保留原厂整数精度。 */
};

struct gnss_receiver {
    struct gnss_fix fix;
    double gga_altitude_m;
    uint32_t fix_ms;
    uint32_t gga_ms;
    uint32_t rmc_second_of_day;
    uint32_t gga_second_of_day;
#if K10_FEATURE_APRS
    uint32_t gga_latitude, gga_longitude; /* 原厂 APRS 所需的 NMEA 度分字。 */
    int16_t gga_msl_m; /* GGA 第9项整米海拔；多普勒单独使用上方椭球高。 */
    char gga_ns, gga_ew;
#endif
    bool valid;
    bool gga_valid;
    uint8_t gsa_dimension, dimension;  /* GSA 通告，GGA 后生效；1 表示失锁。 */
    bool gsv_seen; /* 校验通过后才允许向本次上电的定位模块设置输出语句。 */
    uint8_t length;
    char line[96];
};

/* 将接收器清零后由主循环逐字节送入 UART 数据；now_ms 来自可回绕的单调毫秒计数器。
 * UART 中断只收字节，解析和读取快照在同一任务中进行。 */
bool gnss_feed(struct gnss_receiver *rx, char byte, uint32_t now_ms);
bool gnss_snapshot(const struct gnss_receiver *rx, uint32_t now_ms, struct gnss_fix *fix);

#endif
