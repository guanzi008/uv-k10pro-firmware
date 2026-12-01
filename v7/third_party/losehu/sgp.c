/* Adapted for portable receive-only use. See LICENSE and ../../README.md. */
#include "sgp.h"
#include "util.h"
#ifdef K10_COMPACT_ORBIT
#include "orbit_math.h"
#endif

static const double EARTH_KM = 6378.135;
static const double K_E = 0.0743669161;
static const double K_2 = 5.413080E-4;
static const double K_4 = 0.62098875E-6;
static const double A_3_COMMA_0 = 2.53881E-06;
static const double TWO_THIRDS = 2.0 / 3.0;

static double fourth(double x)
{
    return square(square(x));
}

static double two_thirds_power(double x)
{
    /* K_E / xno lies in [0.94, 2.67] for supported mean motions. */
    double root = 1.25;
    for (unsigned i = 0; i < 6; ++i)
        root = (2 * root + x / square(root)) / 3;
    return square(root);
}

bool sgp4_prepare(const tle_data *data, sgp_model *model)
{
    double eccentricity = data->eccentricity;
    if (!(data->rev_per_day >= 1440.0 / 225.0 && data->rev_per_day <= 18) ||
        !(eccentricity >= 0 && eccentricity < 1))
        return false;

    double inclination = to_radians(data->inclination);
    double theta = cos(inclination), theta2 = square(theta), theta4 = square(theta2);
    double sin_i = sin(inclination);
    double anomaly = to_radians(data->mean_anomaly);
    double perigee = to_radians(data->perigee_arg);
    double xno = data->rev_per_day * (2 * M_PI / 1440.0);
    double beta2 = 1 - square(eccentricity), beta = sqrt(beta2);
    double beta3 = beta * beta2, beta4 = square(beta2), beta8 = square(beta4);
    double delta_factor = 1.5 * K_2 * (3 * theta2 - 1) / beta3;
    double a1 = two_thirds_power(K_E / xno);
    double delta1 = delta_factor / square(a1);
    double a0 = a1 * (1 - delta1 / 3 - square(delta1) - (134.0 / 81.0) * cube(delta1));
    double delta0 = delta_factor / square(a0);
    double mean_motion = xno / (1 + delta0);
    double semimajor = a0 / (1 - delta0);
    double semimajor2 = square(semimajor), semimajor4 = square(semimajor2);
    double perigee_km = (semimajor * (1 - eccentricity) - 1) * EARTH_KM;
    double s = 1.0122292801892716, q_minus_s4 = 1.88027916E-9;
    if (perigee_km < 98) {
        s = 20.0 / EARTH_KM + 1;
        q_minus_s4 = fourth(120.0 / EARTH_KM + 1 - s);
    } else if (perigee_km <= 156) {
        s = semimajor * (1 - eccentricity) - s + 1;
        q_minus_s4 = fourth(120.0 / EARTH_KM + 1 - s);
    }

    double xi = 1 / (semimajor - s);
    double eta = semimajor * eccentricity * xi;
    double eta2 = square(eta), eta3 = eta2 * eta;
    double eta_complement = 1 - eta2;
    if (!(mean_motion > 0 && semimajor > 0 && eta_complement > 0))
        return false;

    double q_xi = q_minus_s4 * fourth(xi);
    double drag_scale = q_xi / (cube(eta_complement) * sqrt(eta_complement));
    double c2 = drag_scale * mean_motion *
        (semimajor * (1 + 1.5 * eta2 + 4 * eccentricity * eta + eccentricity * eta3) +
         (1.5 * K_2 * xi / eta_complement) * (-0.5 + 1.5 * theta2) *
         (8 + 24 * eta2 + 3 * square(eta2)));
    double drag = data->drag;
    double c1 = drag * c2;
    /* Disable these terms for near-circular orbits. */
    bool has_eccentricity = eccentricity > 1.0e-4;
    double c3 = has_eccentricity ? q_xi * xi * A_3_COMMA_0 * mean_motion *
                                 sin_i / (K_2 * eccentricity) : 0;
    double c4 = 2 * mean_motion * drag_scale * semimajor * beta2 *
        ((2 * eta * (1 + eccentricity * eta) + 0.5 * eccentricity + 0.5 * eta3) -
         (2 * K_2 * xi / (semimajor * eta_complement)) *
         (3 * (1 - 3 * theta2) * (1 + 1.5 * eta2 - 2 * eccentricity * eta - 0.5 * eccentricity * eta3) +
          0.75 * (1 - theta2) * (2 * eta2 - eccentricity * eta - eccentricity * eta3) * cos(2 * perigee)));
    double c5 = 2 * drag_scale * semimajor * beta2 *
                (1 + (11.0 / 4.0) * eta * (eta + eccentricity) + eccentricity * eta3);
    double k22 = square(K_2);
    double anomaly_rate = (1 + 3 * K_2 * (-1 + 3 * theta2) / (2 * semimajor2 * beta3) +
        3 * k22 * (13 - 78 * theta2 + 137 * theta4) / (16 * semimajor4 * beta4 * beta3)) * mean_motion;
    double perigee_rate = (-3 * K_2 * (1 - 5 * theta2) / (2 * semimajor2 * beta4) +
        3 * k22 * (7 - 114 * theta2 + 395 * theta4) / (16 * semimajor4 * beta8) +
        5 * K_4 * (3 - 36 * theta2 + 49 * theta4) / (4 * semimajor4 * beta8)) * mean_motion;
    double node_rate = (-3 * K_2 * theta / (semimajor2 * beta4) +
        3 * k22 * (4 * theta - 19 * theta * theta2) / (2 * semimajor4 * beta8) +
        5 * K_4 * theta * (3 - 7 * theta2) / (2 * semimajor4 * beta8)) * mean_motion;

    double c1_2 = square(c1), c1_3 = c1 * c1_2, c1_4 = square(c1_2);
    double d2 = 4 * semimajor * xi * c1_2;
    double d3 = (4.0 / 3.0) * semimajor * square(xi) * (17 * semimajor + s) * c1_3;
    double d4 = TWO_THIRDS * semimajor * cube(xi) * (221 * semimajor + 31 * s) * c1_4;
    *model = (sgp_model){
        .inclination = inclination, .sin_inclination = sin_i, .cos_inclination = theta,
        .eccentricity = eccentricity, .perigee = perigee,
        .node = to_radians(data->r_node_ascension), .anomaly = anomaly,
        .semimajor = semimajor, .mean_motion = mean_motion,
        .anomaly_rate = anomaly_rate, .perigee_rate = perigee_rate, .node_rate = node_rate,
        .node_drag = -10.5 * mean_motion * K_2 * theta * c1 / (semimajor2 * beta2),
        .eta = eta,
        .anomaly_drag = has_eccentricity ? -TWO_THIRDS * q_xi * drag / (eccentricity * eta) : 0,
        .perigee_drag = drag * c3 * cos(perigee),
        .anomaly_epoch_cubed = cube(1 + eta * cos(anomaly)), .sin_anomaly_epoch = sin(anomaly),
        .c1 = c1, .eccentricity_rate = drag * c4, .eccentricity_sine = drag * c5,
        .d2 = d2, .d3 = d3, .d4 = d4,
        .longitude3 = d2 + 2 * c1_2,
        .longitude4 = 2.5 * c1_3,
        .longitude5 = 3 * c1_4,
        /* Preserve the grouping of the original LoseHu longitude terms. */
        .longitude_bias = 0.25 * (3 * d3 + 12 * c1 * d2) +
            0.2 * (3 * d4 + 12 * c1 * d3 + 6 * square(d2) + 30 * c1_2 * d2),
        .simple = perigee_km < 220,
    };
    return true;
}

sgp_result sgp4_propagate(const sgp_model *model, double minutes)
{
    double minutes2 = square(minutes), minutes3 = minutes * minutes2;
    double anomaly = model->anomaly + model->anomaly_rate * minutes;
    double perigee = model->perigee + model->perigee_rate * minutes;
    double node = model->node + model->node_rate * minutes + model->node_drag * minutes2;
    double a_scale = 1 - model->c1 * minutes;
    double e = model->eccentricity - model->eccentricity_rate * minutes;
    double longitude_drag = 1.5 * model->c1 * minutes2;
    if (!model->simple) {
        double perigee_drag = model->perigee_drag * minutes;
        double anomaly_drag = model->anomaly_drag *
            (cube(1 + model->eta * cos(anomaly)) - model->anomaly_epoch_cubed);
        anomaly += perigee_drag + anomaly_drag;
        perigee -= perigee_drag - anomaly_drag;
        e -= model->eccentricity_sine * (sin(anomaly) - model->sin_anomaly_epoch);
        a_scale -= model->d2 * minutes2 + model->d3 * minutes3 + model->d4 * square(minutes2);
        longitude_drag += minutes3 * (model->longitude3 + minutes *
                                     (model->longitude4 + minutes * model->longitude5)) +
                          model->longitude_bias;
    }
    double a = model->semimajor * square(a_scale);
    if (!(a > 0 && e > -1 && e < 1))
        return (sgp_result){0};
    double beta2 = 1 - square(e);
    double n = K_E / (a * sqrt(a));
    double theta = model->cos_inclination, theta2 = square(theta);
    double sin_i = model->sin_inclination;
    double longitude = anomaly + perigee + node + model->mean_motion * longitude_drag;
    double ax = e * cos(perigee);
    double ay_long = A_3_COMMA_0 * sin_i / (4 * K_2 * a * beta2);
    double longitude_long = 0.5 * ay_long * ax * (3 + 5 * theta) / fmax(1 + theta, 1.5e-12);
    double ay = e * sin(perigee) + ay_long;
    double u_long = fmod(longitude + longitude_long - node, 2 * M_PI);
    double eccentric_anomaly = u_long;
    double ax_cos = 0, ax_sin = 0, ay_cos = 0, ay_sin = 0;
    for (unsigned iteration = 0; iteration < 10; ++iteration) {
        double s = sin(eccentric_anomaly), c = cos(eccentric_anomaly);
        ax_cos = ax * c;
        ax_sin = ax * s;
        ay_cos = ay * c;
        ay_sin = ay * s;
        double change = (u_long - ay_cos + ax_sin - eccentric_anomaly) / (1 - ay_sin - ax_cos);
        if (fabs(change) <= 1.0e-6)
            break;
        eccentric_anomaly += change;
    }
    double e_cos = ax_cos + ay_sin, e_sin = ax_sin - ay_cos;
    double e_long2 = square(ax) + square(ay);
    double p = a * (1 - e_long2);
    double r = a * (1 - e_cos);
    if (!(p > 0 && r > 0))
        return (sgp_result){0};
    double beta_long = sqrt(1 - e_long2);
    double r_dot = K_E * sqrt(a) / r * e_sin;
    double r_f_dot = K_E * sqrt(p) / r;
    double cos_u = (a / r) * (cos(eccentric_anomaly) - ax + ay * e_sin / (1 + beta_long));
    double sin_u = (a / r) * (sin(eccentric_anomaly) - ay - ax * e_sin / (1 + beta_long));
    /* Normalize the pair to compute the short-period rotation directly. */
    double norm = sqrt(square(cos_u) + square(sin_u));
    if (!(norm > 0))
        return (sgp_result){0};
    cos_u /= norm;
    sin_u /= norm;
    double cos_2u = square(cos_u) - square(sin_u), sin_2u = 2 * sin_u * cos_u;
    double dr = K_2 / (2 * p) * (1 - theta2) * cos_2u;
    double du = -K_2 / (4 * square(p)) * (7 * theta2 - 1) * sin_2u;
    double dnode = 3 * K_2 * theta / (2 * square(p)) * sin_2u;
    double di = 3 * K_2 * theta / (2 * square(p)) * sin_i * cos_2u;
    double dr_dot = -K_2 * n / p * (1 - theta2) * sin_2u;
    double dr_f_dot = K_2 * n / p * ((1 - theta2) * cos_2u - 1.5 * (1 - 3 * theta2));
    double r_k = r * (1 - 1.5 * K_2 * beta_long / square(p) * (3 * theta2 - 1)) + dr;
    double node_k = node + dnode, i_k = model->inclination + di;
    double sin_du = sin(du), cos_du = cos(du);
    double sin_u_k = sin_u * cos_du + cos_u * sin_du;
    double cos_u_k = cos_u * cos_du - sin_u * sin_du;
    double sin_node = sin(node_k), cos_node = cos(node_k), cos_i = cos(i_k);
    const double m[] = {-sin_node * cos_i, cos_node * cos_i, sin(i_k)};
    const double n_axis[] = {cos_node, sin_node, 0};
    const double radius = EARTH_KM * r_k;
    const double radial_speed = r_dot + dr_dot, transverse_speed = r_f_dot + dr_f_dot;
    sgp_result result;
    /* 三轴沿用同一组径向和切向系数。逐轴计算保留原先乘加次序。 */
    for (unsigned axis = 0; axis < 3; ++axis) {
        double u = m[axis] * sin_u_k + n_axis[axis] * cos_u_k;
        double v = m[axis] * cos_u_k + n_axis[axis] * -sin_u_k;
        result.u.axis[axis] = u;
        result.v.axis[axis] = v;
        result.r.axis[axis] = u * radius;
        result.r_dot.axis[axis] = (u * radial_speed + v * transverse_speed) * (EARTH_KM / 60);
    }
    return result;
}

sgp_result sgp4(const tle_data *data, double minutes_since_epoch)
{
    sgp_model model;
    if (!sgp4_prepare(data, &model))
        return (sgp_result){0};
    return sgp4_propagate(&model, minutes_since_epoch);
}
