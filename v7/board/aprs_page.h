#ifndef K10_APRS_PAGE_H
#define K10_APRS_PAGE_H
#include "aprs.h"
#include "gnss.h"
struct aprs_page {
    struct aprs_demodulator rx;
    struct aprs_modulator tx;
    uint32_t key_time, audio_time;
    char to[10], message[APRS_MESSAGE_MAX + 1];
    const char *notice;
    uint8_t edit, last_key, history_ring, history_age, tx_kind;
    bool beacon, sending, listening, dirty, tx_monitor, message_id;
    struct aprs_packet last;  /* 进出收件页保留最近一帧。 */
    struct {
        uint32_t due, hz;
        char recipient[10], id[6];
        uint16_t channel;
        uint8_t stage, delay;
    } reply;
};
enum aprs_tx_kind { APRS_BEACON, APRS_MESSAGE, APRS_ACK, APRS_REPLY };
bool aprs_audio_start(struct aprs_page *page, uint32_t now);
bool aprs_prepare_frame(struct aprs_page *page, const struct gnss_receiver *gps, uint32_t now,
                        bool beacon, bool automatic);
void aprs_begin_prepared(struct aprs_page *page, uint32_t now);
bool aprs_reply_due(struct aprs_page *page, uint32_t now);
bool aprs_prepare_reply(struct aprs_page *page, uint32_t now);
void aprs_reply_finished(struct aprs_page *page, uint32_t now, bool completed);
void aprs_audio_poll(struct aprs_page *page, uint32_t now);
bool aprs_page_open(struct aprs_page *page, bool beacon, uint32_t now);
void aprs_page_close(struct aprs_page *page);
void aprs_page_poll(struct aprs_page *page, const struct gnss_receiver *gps, uint32_t now);
void aprs_page_key(struct aprs_page *page, uint8_t key, uint32_t now);
void aprs_page_draw(const struct aprs_page *page, uint8_t *fb);
bool aprs_review_scrolls(const struct aprs_page *page);
void aprs_draw_packet(uint8_t *fb, unsigned page, const struct aprs_packet *packet);
#endif
