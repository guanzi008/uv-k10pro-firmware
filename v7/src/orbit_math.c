#include "orbit_math.h"

#include <stdbool.h>
#include <stdint.h>

/* Cortex-M0+ 的双精度乘加由软件完成。三个多项式共用霍纳循环，系数按原求值顺序排列。 */
static double polynomial(double square, const double *coefficients, unsigned count)
{
    double p = *coefficients++;
    while (--count)
        p = *coefficients++ + square * p;
    return p;
}

double orbit_remainder(double x, double period)
{
    double turns = x / period;
    if (!(turns > INT32_MIN && turns < INT32_MAX))
        return NAN;
    return x - (int32_t)turns * period;
}

double orbit_sin(double radians)
{
    const double pi = 3.14159265358979323846;
    double x = orbit_remainder(radians, 2.0 * pi);
    if (x > pi)
        x -= 2.0 * pi;
    if (x < -pi)
        x += 2.0 * pi;
    if (x > pi / 2.0)
        x = pi - x;
    if (x < -pi / 2.0)
        x = -pi - x;
    if (fabs(x) > pi / 4.0) {
        /* 靠近极值时改算小余角的余弦，避免逆行轨道的 SGP4 分母受 −1 附近误差影响。 */
        double d = pi / 2.0 - fabs(x);
        double d2 = d * d;
        static const double coefficients[] = {-1.0/20922789888000.0,1.0/87178291200.0,
            -1.0/479001600.0,1.0/3628800.0,-1.0/40320.0,1.0/720.0,-1.0/24.0};
        double p = polynomial(d2,coefficients,sizeof coefficients / sizeof *coefficients);
        double y = 1.0 - d2 * (0.5 + d2 * p);
        return x < 0 ? -y : y;
    }
    double x2 = x * x;
    static const double coefficients[] = {1.0/355687428096000.0,-1.0/1307674368000.0,
        1.0/6227020800.0,-1.0/39916800.0,1.0/362880.0,-1.0/5040.0,1.0/120.0,-1.0/6.0};
    double p = polynomial(x2,coefficients,sizeof coefficients / sizeof *coefficients);
    return x * (1.0 + x2 * p);
}

double orbit_cos(double radians)
{
    return orbit_sin(radians + 1.57079632679489661923);
}

double orbit_atan2(double y, double x)
{
    const double pi = 3.14159265358979323846;
    double ax = fabs(x), ay = fabs(y);
    bool steep = ay > ax;
    if (ax == 0 && ay == 0)
        return 0;
    double t = steep ? ax / ay : ay / ax;
    double base = 0;
    if (t > 0.41421356237309504880) {
        t = (t - 1.0) / (t + 1.0);
        base = pi / 4.0;
    }
    /* 归约到 |t| ≤ tan(π/8) 再展开 atan，首个省略项小于 3×10⁻⁹ 弧度。 */
    double t2 = t * t;
    static const double coefficients[] = {1.0/17.0,-1.0/15.0,1.0/13.0,-1.0/11.0,
        1.0/9.0,-1.0/7.0,1.0/5.0,-1.0/3.0};
    double p = polynomial(t2,coefficients,sizeof coefficients / sizeof *coefficients);
    double angle = base + t * (1.0 + t2 * p);
    if (steep)
        angle = pi / 2.0 - angle;
    if (x < 0)
        angle = pi - angle;
    return y < 0 ? -angle : angle;
}
