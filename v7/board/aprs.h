#ifndef K10_APRS_H
#define K10_APRS_H

#include <stdbool.h>
#include <stdint.h>

#define APRS_FRAME_MAX 256
#define APRS_MESSAGE_MAX 67
#if K10_FEATURE_APRS
void aprs_tx_abort(void);
#else
static inline void aprs_tx_abort(void) {}
#endif
struct aprs_position {
    uint32_t latitude, longitude, altitude_m; /* ddmm.mmmm × 10000，海拔米。 */
    uint16_t speed, course; /* 节，真航向度。 */
    char ns, ew;
};
struct aprs_config {
    struct aprs_position fixed;
    uint16_t delay_ms;
    uint8_t source_ssid, destination_ssid, position_source;
    bool mice, message_id, monitor, auto_valid;
    char symbol[2], source[7], destination[7], path[49], comment[49];
};
void aprs_companion_position(const uint8_t handshake[28]);
bool aprs_get_companion_position(struct aprs_position *position);
bool aprs_load_config(struct aprs_config *config);
bool aprs_valid_coordinate(uint32_t value, unsigned max_degrees);
bool aprs_valid_call(const char *call, unsigned size);
bool aprs_valid_path(const char *path);
uint16_t aprs_fcs(const uint8_t *data, unsigned length);
unsigned aprs_position_frame(uint8_t frame[APRS_FRAME_MAX], const struct aprs_config *config,
                             const struct aprs_position *position);
unsigned aprs_message_frame(uint8_t frame[APRS_FRAME_MAX], const struct aprs_config *config,
                            const char *addressee, const char *message, int sequence);
struct aprs_packet {
    char sender[10], text[81];
    uint8_t kind, info_offset; /* 原厂八种接收类别，与 NOR 配置 +7 的位顺序一致。 */
};
bool aprs_unpack(struct aprs_packet *packet, const uint8_t *frame, unsigned length);

/* 收发两端都按比特流工作，不为插零另开一份最大尺寸的帧缓冲。 */
struct aprs_modulator {
    const uint8_t *data;
    uint8_t length, cursor, bit, ones, flags, stage;
    bool space;
};
void aprs_modulator_start(struct aprs_modulator *tx, const uint8_t *data, unsigned length,
                          uint16_t delay_ms);
uint16_t aprs_modulator_step(struct aprs_modulator *tx);
struct aprs_demodulator {
    uint8_t frame[APRS_FRAME_MAX];
    int16_t history[7];
    uint16_t length;
    uint8_t sample, phase, window, count, ones, byte, bits;
    bool active, tone, previous;
};
unsigned aprs_receive_sample(struct aprs_demodulator *rx, int16_t sample, struct aprs_packet *packet);

enum aprs_ring { APRS_REPORTS, APRS_INBOX, APRS_OUTBOX };
bool aprs_history_read(enum aprs_ring ring, unsigned age, struct aprs_packet *packet);
void aprs_history_move(enum aprs_ring ring, uint8_t *age, bool older, struct aprs_packet *packet);
bool aprs_history_save(enum aprs_ring ring, unsigned kind, const char *name,
                       const uint8_t *frame, unsigned wire_length);
enum { APRS_HISTORY_OK = 1, APRS_LOCAL_MESSAGE = 2 };
unsigned aprs_history_receive(const struct aprs_packet *packet, const uint8_t *frame, unsigned length);
void aprs_schedule_reload(uint32_t now);
bool aprs_schedule_due(uint32_t now);
void aprs_schedule_attempt(uint32_t now);
bool aprs_modem_busy(void);
bool aprs_modem_completed(void);
#endif
