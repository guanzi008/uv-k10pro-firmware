#ifndef V7_FIRMWARE_VERSION_H
#define V7_FIRMWARE_VERSION_H

/* 正常构建从 Makefile 传入封包版本。单独编译驱动回放时沿用正式默认标签。 */
#ifndef K10_VERSION
#define K10_VERSION "K10V7"
#endif
_Static_assert(sizeof(K10_VERSION) >= 2 && sizeof(K10_VERSION) <= 16, "CPS version length");

#endif
