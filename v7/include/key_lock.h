#ifndef V7_KEY_LOCK_H
#define V7_KEY_LOCK_H

#include <stdbool.h>
#include <stdint.h>

void key_lock_init(void);
bool key_lock_active(void);
void key_lock_activity(void);
void key_lock_half_second(bool idle);
bool key_lock_accept(uint8_t key, uint8_t events);

#endif
