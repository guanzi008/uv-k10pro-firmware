#ifndef FATE_VEC_H
#define FATE_VEC_H
typedef union {
    struct { double x, y, z; };
    double axis[3];
} vec;

/**
 * Performs a scalar multiplication on the given vector.
 *
 * @return a new vector containing the multiplied values
 */
vec vec_mul(double, vec);

/**
 * Adds the values of two vectors together.
 *
 * @return a new vector containing the added values
 */
vec vec_add(vec, vec);

#endif /* FATE_VEC_H */
