/* Adapted to reuse orbital coefficients across propagation calls. See LICENSE. */
#include "tle.h"
#include "vec.h"
#include <stdbool.h>

#ifndef FATE_SGP_H
#define FATE_SGP_H

typedef struct {
    vec u; /* orientation */
    vec v;

    vec r; /* position */
    vec r_dot; /* velocity */
} sgp_result;

typedef struct {
    double inclination, sin_inclination, cos_inclination;
    double eccentricity, perigee, node, anomaly;
    double semimajor, mean_motion;
    double anomaly_rate, perigee_rate, node_rate, node_drag;
    double eta, anomaly_drag, perigee_drag, anomaly_epoch_cubed, sin_anomaly_epoch;
    double c1, eccentricity_rate, eccentricity_sine;
    double d2, d3, d4, longitude3, longitude4, longitude5, longitude_bias;
    bool simple;
} sgp_model;

/* Coefficients remain valid until the TLE changes. Times are minutes from epoch. */
bool sgp4_prepare(const tle_data *data, sgp_model *model);
sgp_result sgp4_propagate(const sgp_model *model, double minutes_since_epoch);
sgp_result sgp4(const tle_data *data, double minutes_since_epoch);

#endif /* FATE_SGP_H */
