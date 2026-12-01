#include "goertzel.h"

#include "orbit_math.h"

int32_t goertzel_coefficient(double tone_hz, unsigned sample_rate)
{
    /* 递推系数 2·cos(2πf/fs) 按 2^14 缩放，四舍五入到最近的有符号整数。 */
    double q14 = 32768.0 * cos(6.283185307179586 * tone_hz / sample_rate);
    return (int32_t)(q14 >= 0 ? q14 + 0.5 : q14 - 0.5);
}
