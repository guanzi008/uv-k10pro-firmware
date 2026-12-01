#include "doppler-orbit.h"
#include "fields.h"
#include "util.h"

#include <math.h>
#include <string.h>
#ifdef K10_COMPACT_ORBIT
#include "orbit_math.h"
#endif

static bool tle_checksum(const char *line, char id)
{
    size_t length = strcspn(line, "\r\n");
    if (length != 69 || *line != id || line[1] != ' ' || !digit(line[68])) {
        return false;
    }
    unsigned sum = 0;
    for (size_t i = 0; i < 68; ++i) {
        sum += digit(line[i]) ? (unsigned)(line[i] - '0') : (unsigned)(line[i] == '-');
    }
    return sum % 10 == (unsigned)(line[68] - '0');
}

/* 三个轨道角使用同一闭区间，负零同样有效，NaN 由有序比较拒绝。 */
static __attribute__((noinline)) bool angle_within(double angle, double maximum)
{
    return angle >= 0 && angle <= maximum;
}

static bool valid_orbit(const struct doppler_satellite *s)
{
    /* 仅适用近地 SGP4。平均运动的下限对应 225 分钟周期，上限为每天 18 圈。 */
    return angle_within(s->inclination_deg, 180) &&
           angle_within(s->ascending_node_deg, 360) &&
           angle_within(s->perigee_deg, 360) &&
           angle_within(s->mean_anomaly_deg, 360) &&
           s->eccentricity >= 0 && s->eccentricity < 1 &&
           isfinite(s->epoch_utc_s) && isfinite(s->drag) &&
           s->rev_per_day >= 1440.0 / 225.0 && s->rev_per_day <= 18;
}

bool doppler_read_tle(const char *line1, const char *line2, struct doppler_satellite *satellite)
{
    struct doppler_satellite s;
    double day;
    unsigned yy, fraction, mantissa;
    if (!tle_checksum(line1, '1') || !tle_checksum(line2, '2') || memcmp(line1 + 2, line2 + 2, 5) ||
        !unsigned_field(line1 + 18, 2, &yy) || !decimal_field(line1 + 20, 12, &day) ||
        (line1[53] != ' ' && line1[53] != '-' && line1[53] != '+') ||
        !unsigned_field(line1 + 54, 5, &mantissa) ||
        (line1[59] != '-' && line1[59] != '+') || !digit(line1[60]) ||
        !decimal_field(line2 + 8, 8, &s.inclination_deg) ||
        !decimal_field(line2 + 17, 8, &s.ascending_node_deg) ||
        !unsigned_field(line2 + 26, 7, &fraction) ||
        !decimal_field(line2 + 34, 8, &s.perigee_deg) ||
        !decimal_field(line2 + 43, 8, &s.mean_anomaly_deg) ||
        !decimal_field(line2 + 52, 11, &s.rev_per_day)) {
        return false;
    }
    unsigned year = yy + (yy >= 57 ? 1900 : 2000);
    if (day < 1 || day >= days_in_year(year) + 1.0) {
        return false;
    }
    s.epoch_utc_s = (days_since_1970(year, 1, 1) + day - 1) * 86400.0;
    s.eccentricity = fraction * 1.0e-7;
    /* 第一行的 BSTAR 尾数使用隐含小数点，指数和尾数各有自己的符号。 */
    s.drag = (line1[53] == '-' ? -(double)mantissa : (double)mantissa) * 1.0e-5;
    for (int i = '0'; i < line1[60]; ++i) {
        s.drag *= line1[59] == '-' ? 0.1 : 10;
    }
    if (!valid_orbit(&s)) {
        return false;
    }
    *satellite = s;
    return true;
}

static vec teme_to_fixed(vec p, double cosine, double sine)
{
    return (vec){.x = cosine * p.x + sine * p.y, .y = cosine * p.y - sine * p.x, .z = p.z};
}

bool doppler_prepare_orbit(const struct doppler_satellite *satellite, struct doppler_orbit *orbit)
{
    if (!valid_orbit(satellite))
        return false;
    const tle_data tle = {
        .drag = satellite->drag, .inclination = satellite->inclination_deg,
        .r_node_ascension = satellite->ascending_node_deg, .eccentricity = satellite->eccentricity,
        .perigee_arg = satellite->perigee_deg, .mean_anomaly = satellite->mean_anomaly_deg,
        .rev_per_day = satellite->rev_per_day
    };
    if (!sgp4_prepare(&tle, &orbit->model))
        return false;
    orbit->epoch_utc_s = satellite->epoch_utc_s;
    return true;
}

bool doppler_propagate(const struct doppler_orbit *orbit, const struct gnss_fix *fix, struct doppler_state *state)
{
    double utc_s = fix->utc_s;
    if (!isfinite(utc_s))
        return false;
    double age_s = utc_s - orbit->epoch_utc_s;
    sgp_result teme = sgp4_propagate(&orbit->model, age_s / 60.0);
    double radius2 = square(teme.r.x) + square(teme.r.y) + square(teme.r.z);
    if (!(radius2 > 6356.75 * 6356.75 && radius2 < 50000.0 * 50000.0))
        return false;
    *state = (struct doppler_state){.position = teme.r, .velocity = teme.r_dot, .age_s = age_s};
    return true;
}

bool doppler_observe(const struct doppler_state *state, const struct gnss_fix *fix,
                     uint32_t nominal_rx_hz, struct doppler_look *look)
{
    if (!nominal_rx_hz || !isfinite(fix->utc_s) ||
        !(fabs(fix->latitude_deg) <= 90) || !(fabs(fix->longitude_deg) <= 180) ||
        (fix->has_altitude && !(fabs(fix->altitude_m) <= 100000)))
        return false;

    /* 用 Vallado 的格林尼治平恒星时把 TEME 转到地固系，以 GNSS 的 UTC 近似 UT1。
     * J2000 正午的 Unix 秒数为 946728000，速度还须扣除地球自转项。 */
    double t = (fix->utc_s - 946728000.0) / (86400.0 * 36525);
    double gmst_s = 67310.54841 + t * (3164400184.812866 + t * (0.093104 - t * 0.0000062));
    double gmst = fmod(gmst_s, 86400.0) * (2 * M_PI / 86400.0);
    double cg = cos(gmst), sg = sin(gmst);
    vec target = teme_to_fixed(state->position, cg, sg);
    vec rate = teme_to_fixed(state->velocity, cg, sg);
    const double earth_rate = 7.2921151467e-5;
    rate.x += earth_rate * target.y;
    rate.y -= earth_rate * target.x;

    double lat = to_radians(fix->latitude_deg), lon = to_radians(fix->longitude_deg);
    double slat = sin(lat), clat = cos(lat), slon = sin(lon), clon = cos(lon);
    const double wgs84_e2 = 0.0066943799901413165;
    double n = 6378.137 / sqrt(1.0 - wgs84_e2 * square(slat));
    double h = fix->has_altitude ? fix->altitude_m * 0.001 : 0;
    vec d = {
        .x = target.x - (n + h) * clat * clon,
        .y = target.y - (n + h) * clat * slon,
        .z = target.z - (n * (1.0 - wgs84_e2) + h) * slat
    };
    double meridian = clon * d.x + slon * d.y;
    double east = -slon * d.x + clon * d.y;
    double north = -slat * meridian + clat * d.z;
    double up = clat * meridian + slat * d.z;
    double range = sqrt(square(east) + square(north) + square(up));
    if (!(range > 0.01)) {
        return false;
    }
    double radial = (d.x * rate.x + d.y * rate.y + d.z * rate.z) / range;
    /* 径向速度取远离为正（km/s）。用同单位的光速换算，远离时下调接收频率。 */
    double shift = -(double)nominal_rx_hz * (radial / 299792.458);
    if (!isfinite(radial) || fabs(radial) > 20) {
        return false;
    }
    int32_t shift_hz = (int32_t)(shift >= 0 ? shift + 0.5 : shift - 0.5);
    int64_t corrected = (int64_t)nominal_rx_hz + shift_hz;
    if (corrected < 1 || corrected > UINT32_MAX) {
        return false;
    }
    double azimuth = to_degrees(atan2(east, north));
    *look = (struct doppler_look){
        .azimuth_deg = azimuth < 0 ? azimuth + 360 : azimuth,
        .elevation_deg = to_degrees(atan2(up, sqrt(square(east) + square(north)))),
        .range_km = range, .range_rate_km_s = radial, .element_age_days = state->age_s / 86400,
        .receive_hz = (uint32_t)corrected, .shift_hz = shift_hz
    };
    return true;
}

bool doppler_calculate(const struct doppler_satellite *satellite, const struct gnss_fix *fix,
                       uint32_t nominal_rx_hz, struct doppler_look *look)
{
    struct doppler_orbit orbit;
    struct doppler_state state;
    return doppler_prepare_orbit(satellite, &orbit) && doppler_propagate(&orbit, fix, &state) &&
           doppler_observe(&state, fix, nominal_rx_hz, look);
}
