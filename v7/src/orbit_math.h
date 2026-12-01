#ifndef K10_ORBIT_MATH_H
#define K10_ORBIT_MATH_H

#include <math.h>

/* 近地轨道计算的可选小型数学实现。正弦先把弧度归约到 [−π/2, π/2]，
 * 再选小角多项式求值。仅在定义 K10_COMPACT_ORBIT 的编译单元替换标准函数。 */
double orbit_remainder(double x, double period);
double orbit_sin(double radians);
double orbit_cos(double radians);
double orbit_atan2(double y, double x);

#ifdef K10_COMPACT_ORBIT
/* 裸机直接取 newlib 的 IEEE 结果，数值调用者从不查询 C 库的 errno。 */
#ifdef __ARM_EABI__
double __ieee754_sqrt(double);
#define sqrt __ieee754_sqrt
#endif
#define fmod orbit_remainder
#define sin orbit_sin
#define cos orbit_cos
#define atan2 orbit_atan2
#endif

#endif
