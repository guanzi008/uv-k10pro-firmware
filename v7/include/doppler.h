#ifndef K10_DOPPLER_H
#define K10_DOPPLER_H

#include "gnss.h"

struct doppler_satellite {
    double epoch_utc_s;
    double drag;
    double inclination_deg;
    double ascending_node_deg;
    double eccentricity;
    double perigee_deg;
    double mean_anomaly_deg;
    double rev_per_day;
};

struct doppler_look {
    double azimuth_deg;
    double elevation_deg;
    double range_km;
    double range_rate_km_s; /* 视线方向的距离变化率，远离观测点为正。 */
    double element_age_days;
    uint32_t receive_hz;
    int32_t shift_hz;
};

/* 两行 TLE 各含 69 个字符（含校验位）。解析到 CR、LF 或字符串结尾为止。 */
bool doppler_read_tle(const char *line1, const char *line2, struct doppler_satellite *satellite);
bool doppler_calculate(const struct doppler_satellite *satellite, const struct gnss_fix *fix,
                       uint32_t nominal_rx_hz, struct doppler_look *look);

#endif
