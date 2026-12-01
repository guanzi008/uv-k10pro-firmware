#ifndef K10_SIGNALING_H
#define K10_SIGNALING_H

#include <stdbool.h>
#include <stdint.h>

enum signaling_mode { SIGNAL_OFF, SIGNAL_DTMF, SIGNAL_FIVE };
enum signaling_mode signaling_start(uint8_t flags);
void signaling_reload(void);
void signaling_stop(void);
bool signaling_contact_code(bool five, const char *number, uint8_t code[14]);
const uint8_t *signaling_five_coefficients(void);
uint16_t signaling_five_word(unsigned index);
void signaling_symbol(unsigned code, uint32_t now);
void signaling_service(uint32_t now, bool qualified, bool scanning);
bool signaling_allows_audio(void);
void signaling_ring_half_second(uint32_t now);
bool signaling_dismiss_ring(void);
void signaling_carrier_closed(void);
bool signaling_take_reply(void);
void signaling_hold_call(bool keep);
void signaling_reply_code(uint8_t text[14]);

#endif
