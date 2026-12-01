#ifndef V7_CPS_PROTOCOL_H
#define V7_CPS_PROTOCOL_H
#include <stdbool.h>
#include <stdint.h>

enum { CPS_FRAME_MAX = 152 };
struct cps_stream {
    uint8_t frame[CPS_FRAME_MAX];  /* 一问一答，回复就地构造。 */
    uint16_t received, reply_length;
    uint32_t session;
    bool connected;
    uint8_t bluetooth_stage;
};
bool cps_access_allowed(void);
void cps_stream_reset(struct cps_stream *stream);
void cps_stream_byte(struct cps_stream *stream, uint8_t byte);
#endif
