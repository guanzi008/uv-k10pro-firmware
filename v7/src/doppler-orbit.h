#ifndef K10_DOPPLER_ORBIT_H
#define K10_DOPPLER_ORBIT_H

#include "doppler.h"
#include "sgp.h"

struct doppler_orbit {
    sgp_model model;
    double epoch_utc_s;
};

struct doppler_state {
    vec position;   /* TEME 坐标下的地心位置，km。 */
    vec velocity;   /* 同一坐标系的速度，km/s。 */
    double age_s;   /* 观测时刻减去星历历元，单位秒，可为负。 */
};

bool doppler_prepare_orbit(const struct doppler_satellite *satellite, struct doppler_orbit *orbit);
bool doppler_propagate(const struct doppler_orbit *orbit, const struct gnss_fix *fix, struct doppler_state *state);
bool doppler_observe(const struct doppler_state *state, const struct gnss_fix *fix,
                     uint32_t nominal_rx_hz, struct doppler_look *look);

#endif
