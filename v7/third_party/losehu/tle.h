/* Reduced to the fields used by the portable SGP4 routine. See LICENSE. */
#ifndef FATE_TLE_H
#define FATE_TLE_H

typedef struct {
    double drag;
    double inclination;
    double r_node_ascension;
    double eccentricity;
    double perigee_arg;
    double mean_anomaly;
    double rev_per_day;
} tle_data;

#endif
