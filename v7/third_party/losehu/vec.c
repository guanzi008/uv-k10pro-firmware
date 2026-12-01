#include "vec.h"

vec vec_mul(double scalar, vec vector) {
    vec result = {.x = vector.x * scalar, .y = vector.y * scalar, .z = vector.z * scalar};
    return result;
}

vec vec_add(vec vector1, vec vector2) {
    vec result = {.x = vector1.x + vector2.x, .y = vector1.y + vector2.y, .z = vector1.z + vector2.z};
    return result;
}
