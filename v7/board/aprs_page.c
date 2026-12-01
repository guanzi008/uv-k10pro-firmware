#include "aprs_page.h"
#if K10_FEATURE_APRS
#include "panel.h"
#include "channel_display.h"
#include "receive_board.h"
#include "k10/board.h"
#include "k10/hal.h"
#include "k10/frontpanel.h"
#include "k10/mmio.h"
#include "k10/nor_settings.h"
#include "k10/spi_nor.h"
#include <stddef.h>
#include <string.h>

#define TIM16 0x40014400u
#define TIM16_IRQ (1u << 21)
static struct aprs_modulator *volatile owner;
static volatile bool finished;
static uint16_t sequence, tone_word;
static uint32_t last_schedule, last_beacon;
static uint16_t period_s;
static uint8_t gap_s;
static bool gap_active;
enum { INBOX, ADDRESS, MESSAGE, REVIEW, HISTORY };
enum { REPLY_NONE, REPLY_ACK, REPLY_TEXT };

/* 原厂 0x0801AC84：TIM16 每个比特产生一次更新事件。按当前 APB 时钟计算重装值。 */
static bool timer_setup(void)
{
    unsigned prescaler = (mmio_read32(K10_RCC_BASE + 8u) >> 12) & 7u;
    uint32_t clock = hal_clock_hz() >> (prescaler > 4 ? prescaler - 4u : 0);
    if (!hal_clock_known() || clock < 19200u)
        return false;
    mmio_modify32(K10_RCC_BASE + 0x40u, 0, 1u << 17);
    (void)mmio_read32(K10_RCC_BASE + 0x40u);
    mmio_write32(TIM16, 0);
    mmio_write32(TIM16 + 0x28u, 15);
    mmio_write32(TIM16 + 0x2cu, (clock + 9600u) / 19200u - 1u);
    mmio_write32(TIM16 + 0x14u, 1);
    mmio_write32(TIM16 + 0x10u, 0);
    mmio_write32(TIM16 + 0x0cu, 1);
    mmio_modify32(0xe000e414u, 0xff00u, 0x8000u);
    mmio_write32(0xe000e280u, TIM16_IRQ);
    return true;
}

static void modem_start(struct aprs_modulator *tx, bool monitor)
{
    static const struct bk_register audio_setup[] = {
        {0x21,0x06fd}, {0x24,0x8c2e}, {0x50,0xbb18}, {0x70,0xc300},
    };
    BK4829_WRITE_TABLE(audio_setup);
    tone_word = 12389;
    bk4829_write_register(0x71, tone_word);
    bk4829_write_register(0x47, 0x6342);
    bk4829_write_register(0x30, 0xc3fa);
    hal_delay_ms(50);
    bk4829_write_register(0x50, 0x3b18);
    hal_delay_ms(2);
    bk4829_set_audio_gate(monitor);
    finished = false;
    owner = tx;
    mmio_write32(0xe000e100u, TIM16_IRQ);
    mmio_write32(TIM16, 1);
}

void TIM16_IRQHandler(void)
{
    if (!(mmio_read32(TIM16 + 0x10u) & 1u))
        return;
    mmio_write32(TIM16 + 0x10u, ~1u);
    struct aprs_modulator *tx = owner;
    if (!tx || finished)
        return;
    uint16_t next = aprs_modulator_step(tx);
    if (next != tone_word) {
        bk4829_write_register(0x71, next);
        tone_word = next;
    }
    if (!tx->stage) {
        bk4829_write_register(0x71, 0);
        mmio_write32(TIM16, 0);
        finished = true;
    }
}

void aprs_tx_abort(void)
{
    if (!owner)
        return;
    mmio_write32(0xe000e180u, TIM16_IRQ);
    mmio_write32(TIM16, 0);
    mmio_write32(TIM16 + 0x0cu, 0);
    mmio_write32(0xe000e280u, TIM16_IRQ);
    owner = NULL;
    bk4829_set_audio_gate(false);
    static const struct bk_register audio_stop[] = {
        {0x50,0xbb18}, {0x47,0x6042}, {0x71,0}, {0x70,0},
        {0x24,0}, {0x30,0xc1fe},
    };
    BK4829_WRITE_TABLE(audio_stop);
}

bool aprs_audio_start(struct aprs_page *p, uint32_t now)
{
    memset(&p->rx, 0, sizeof p->rx);
    p->listening = rx_adc_start();
    p->audio_time = now;
    return p->listening;
}

static bool listen(struct aprs_page *p, uint32_t now)
{
    p->listening = panel_aprs_rx_tune() && aprs_audio_start(p, now);
    p->dirty = true;
    if (!p->listening)
        p->notice = "RX START FAILED";
    return p->listening;
}

bool aprs_page_open(struct aprs_page *p, bool beacon, uint32_t now)
{
    memset(p, 0, offsetof(struct aprs_page, last));
    p->beacon = beacon;
    p->last_key = 0xff;
    return listen(p, now);
}

void aprs_page_close(struct aprs_page *p)
{
    p->reply.stage = REPLY_NONE;
    if (p->sending) {
        panel_aprs_tx_stop();
        aprs_tx_abort();
        p->sending = false;
    }
    rx_adc_stop();
    p->listening = false;
}

static bool live_position(const struct gnss_receiver *gps, uint32_t now, struct aprs_position *position)
{
    if (!gps->gga_valid || !gps->gga_ns || gps->dimension < 2 || now - gps->gga_ms > 3000u)
        return false;
    bool motion = gps->valid && now - gps->fix_ms <= 3000u;
    *position = (struct aprs_position){
        .ns = gps->gga_ns, .ew = gps->gga_ew, .latitude = gps->gga_latitude, .longitude = gps->gga_longitude,
        .altitude_m = gps->gga_msl_m > 0 ? (uint32_t)gps->gga_msl_m : 0,
        .speed = motion && gps->fix.has_speed ? gps->fix.speed_knots : 0,
        .course = motion && gps->fix.has_course ? gps->fix.course_deg : 0
    };
    return true;
}

void aprs_schedule_reload(uint32_t now)
{
    uint16_t seconds = 0;
    uint8_t gap = 0;
    if (!spi_nor_read(K10_SETTINGS_APRS + 0x22u, &seconds, 2) || seconds > 7200u ||
        !spi_nor_read(K10_SETTINGS_APRS + 3u, &gap, 1) || gap > 60u)
        seconds = gap = 0;
    if (seconds != period_s)
        last_schedule = now;
    period_s = seconds;
    gap_s = gap;
}

static bool guard_elapsed(uint32_t now)
{
    if (gap_active && now - last_beacon >= (uint32_t)gap_s * 1000u)
        gap_active = false;
    return !gap_active;
}

bool aprs_schedule_due(uint32_t now)
{
    return period_s && now - last_schedule >= (uint32_t)period_s * 1000u && guard_elapsed(now);
}

void aprs_schedule_attempt(uint32_t now)
{
    last_schedule = now;
}

bool aprs_modem_busy(void)
{
    return owner && !finished;
}

bool aprs_modem_completed(void)
{
    return owner && finished;
}

/* 原厂 0x08004D04 等待空闲载波，0x08004D36 回 ack，成功后才处理 AA: 文本。
 * 只在本次接收的信道排队，换台、占台太久和取消都丢弃未发的应答。 */
static void queue_reply(struct aprs_page *p, unsigned length, uint32_t now)
{
    if (p->reply.stage || !p->last.sender[0])
        return;
    const uint8_t *body = p->rx.frame + p->last.info_offset + 11u;
    const uint8_t *end = p->rx.frame + length - 2u;
    const uint8_t *id = memchr(body, '{', end - body);
    if (!id || ++id == end || end - id > 5)
        return;
    for (const uint8_t *c = id; c != end; ++c)
        if (*c < '0' || *c > '9')
            return;
    while (id + 1 < end && *id == '0')
        ++id;
    memcpy(p->reply.id, id, end - id);
    p->reply.id[end - id] = 0;
    uint8_t opts[2];
    p->reply.delay = (end - body >= 3 && !memcmp(body, "AA:", 3)) ||
        !spi_nor_read(K10_SETTINGS_APRS + 0x25u, opts, sizeof opts) || opts[0] != 1 ?
        UINT8_MAX : opts[1];
    memcpy(p->reply.recipient, p->last.sender, sizeof p->last.sender);
    p->reply.channel = panel_aprs_channel(true, &p->reply.hz);
    p->reply.stage = REPLY_ACK;
    p->reply.due = now;
}

bool aprs_reply_due(struct aprs_page *p, uint32_t now)
{
    if (!p->reply.stage || owner)
        return false;
    uint32_t hz;
    int32_t elapsed = (int32_t)(now - p->reply.due);
    if (panel_aprs_channel(false, &hz) != p->reply.channel || hz != p->reply.hz || elapsed > 800) {
        p->reply.stage = REPLY_NONE;
        return false;
    }
    return elapsed >= 0;
}

static bool prepare_modulator(struct aprs_page *p, const struct aprs_config *c,
                              unsigned n, enum aprs_tx_kind kind)
{
    p->rx.active = false;
    if (!n || !timer_setup()) {
        p->notice = n ? "TX CLOCK ERROR" : "CHECK APRS SETTINGS";
        return false;
    }
    aprs_modulator_start(&p->tx, p->rx.frame, n, c->delay_ms);
    p->tx_monitor = c->monitor;
    p->message_id = c->message_id;
    p->tx_kind = kind;
    return true;
}

bool aprs_prepare_reply(struct aprs_page *p, uint32_t now)
{
    struct aprs_config c;
    if (!aprs_reply_due(p, now) || !aprs_load_config(&c))
        return false;
    char text[3 + 48 + 1];
    enum aprs_tx_kind kind;
    if (p->reply.stage == REPLY_ACK) {
        strcpy(text, "ack");
        strcpy(text + 3, p->reply.id);
        kind = APRS_ACK;
    } else {
        uint8_t enabled;
        if (!spi_nor_read(K10_SETTINGS_APRS + 0x25u, &enabled, 1) || enabled != 1 ||
            !spi_nor_read(K10_SETTINGS_APRS + 0xc8u, text + 3, 48))
            return false;
        memcpy(text, "AA:", 3);
        unsigned n = 3;
        while (n < sizeof text - 1 && text[n] && (uint8_t)text[n] != 0xff)
            ++n;
        if (n == 3)
            return false;
        text[n] = 0;
        kind = APRS_REPLY;
    }
    unsigned n = aprs_message_frame(p->rx.frame, &c, p->reply.recipient, text, -1);
    return prepare_modulator(p, &c, n, kind);
}

void aprs_reply_finished(struct aprs_page *p, uint32_t now, bool completed)
{
    if (completed && p->tx_kind == APRS_ACK && p->reply.stage == REPLY_ACK &&
        p->reply.delay != UINT8_MAX) {
        p->reply.stage = REPLY_TEXT;
        p->reply.due = now + (p->reply.delay ? 1000u * p->reply.delay : 100u);
    } else {
        p->reply.stage = REPLY_NONE;
    }
}

bool aprs_prepare_frame(struct aprs_page *p, const struct gnss_receiver *gps, uint32_t now, bool beacon,
                        bool automatic)
{
    struct aprs_config c;
    p->dirty = true;
    if (!aprs_load_config(&c) || (automatic && (!c.auto_valid || !guard_elapsed(now)))) {
        p->notice = "APRS CONFIG FAILED";
        return false;
    }
    struct aprs_position position = c.fixed;
    if (beacon && c.position_source == 2 && !aprs_get_companion_position(&position)) {
        p->notice = "WAIT COMPANION GPS";
        return false;
    }
    if (beacon && !c.position_source && !live_position(gps, now, &position)) {
        p->notice = "WAIT GPS FIX";
        return false;
    }
    unsigned n = beacon ? aprs_position_frame(p->rx.frame, &c, &position) :
                          aprs_message_frame(p->rx.frame, &c, p->to, p->message, sequence);
    return prepare_modulator(p, &c, n, beacon ? APRS_BEACON : APRS_MESSAGE);
}

void aprs_begin_prepared(struct aprs_page *p, uint32_t now)
{
    modem_start(&p->tx, p->tx_monitor);
    if (p->tx_kind == APRS_BEACON) {
        last_beacon = now;
        gap_active = gap_s != 0;
    } else if (p->tx_kind == APRS_MESSAGE && p->message_id)
        ++sequence;
}

static void send_frame(struct aprs_page *p, const struct gnss_receiver *gps, uint32_t now, bool beacon)
{
    if (!aprs_prepare_frame(p, gps, now, beacon, false))
        return;
    rx_adc_stop();
    p->listening = false;
    if (!panel_aprs_tx_start()) {
        p->notice = "TX BLOCKED";
        (void)listen(p, now);
        return;
    }
    aprs_begin_prepared(p, now);
    p->sending = true;
    p->notice = "SENDING";
}

void aprs_page_poll(struct aprs_page *p, const struct gnss_receiver *gps, uint32_t now)
{
    if (p->sending) {
        if (!finished && owner)
            return;
        bool sent = finished;
        panel_aprs_tx_stop();
        aprs_tx_abort();
        p->sending = false;
        p->notice = sent ? "FRAME SENT" : "TX CANCELED";
        if (sent && p->edit == REVIEW &&
            !aprs_history_save(APRS_OUTBOX, 2, p->to, p->rx.frame, p->tx.length))
            p->notice = "SENT / LOG FAILED";
        if (sent)
            p->edit = INBOX;
        (void)listen(p, now);
        return;
    }
    if (p->beacon) {
        p->beacon = false;
        send_frame(p, gps, now, true);
        return;
    }
    if (p->edit == REVIEW && p->last_key == 17) {
        p->last_key = 0xff;
        send_frame(p, gps, now, false);
        return;
    }
    if (!p->listening)
        return;
    bk4829_squelch_poll(now);
    aprs_audio_poll(p, now);
    if (p->edit == INBOX && aprs_reply_due(p, now) && !bk4829_carrier_present() &&
        !bk4829_receiving()) {
        if (aprs_prepare_reply(p, now) && panel_aprs_tx_start()) {
            p->listening = false;
            aprs_begin_prepared(p, now);
            p->sending = p->dirty = true;
        } else {
            p->reply.stage = REPLY_NONE;
            (void)listen(p, now);
        }
    }
}

void aprs_audio_poll(struct aprs_page *p, uint32_t now)
{
    int16_t samples[RX_PCM_BLOCK];
    int count = rx_adc_take(samples);
    if (count < 0 || (!count && now - p->audio_time > 100u)) {
        /* 不跨 DMA 缺口拼帧。重置同步器并在下一连续块重新捕获前导。 */
        rx_adc_stop();
        memset(&p->rx, 0, sizeof p->rx);
        p->listening = rx_adc_start();
        p->audio_time = now;
        if (!p->listening) {
            p->notice = "RX ADC ERROR";
            p->dirty = true;
        }
    } else if (count) {
        p->audio_time = now;
        for (unsigned i = 0; i < RX_PCM_BLOCK; ++i) {
            unsigned length = aprs_receive_sample(&p->rx, samples[i], &p->last);
            if (length) {
                p->dirty = true;
                unsigned stored = aprs_history_receive(&p->last, p->rx.frame, length);
                p->notice = (stored & APRS_HISTORY_OK) ? NULL : "LOG FAILED";
                if (stored == (APRS_LOCAL_MESSAGE | APRS_HISTORY_OK))
                    queue_reply(p, length, now);
                if (p->edit == HISTORY)
                    p->edit = INBOX;
            }
        }
    }
}

void aprs_page_key(struct aprs_page *p, uint8_t key, uint32_t now)
{
    if (p->sending)
        return;
    p->dirty = true;
    p->notice = NULL;
    if (p->edit == INBOX) {
        if (key == 1) {
            p->beacon = true;
        } else if (key == 2 || key == 17) {
            p->edit = ADDRESS;
            p->last_key = 0xff;
        } else if (key >= 3 && key <= 5) {
            p->history_ring = key - 3u;
            p->history_age = 0;
            if (aprs_history_read(p->history_ring, 0, &p->last))
                p->edit = HISTORY;
            else
                p->notice = "NO SAVED PACKET";
        }
        return;
    }
    if (p->edit == HISTORY) {
        if (key == 17 || key == 14)
            p->edit = INBOX;
        else if (key == 12 || key == 13)
            aprs_history_move(p->history_ring, &p->history_age, key == 13, &p->last);
        return;
    }
    if (key == 17) {
        if (p->edit == REVIEW || (p->edit == ADDRESS && !*p->to) || (p->edit == MESSAGE && !*p->message)) {
            p->last_key = 17;
        } else {
            ++p->edit;
            p->last_key = 0xff;
            p->key_time = now;
        }
        return;
    }
    if (p->edit == REVIEW) {
        if (key == 14)
            p->edit = MESSAGE;
        return;
    }
    char *buf = p->edit == ADDRESS ? p->to : p->message;
    unsigned n = strlen(buf), cap = p->edit == ADDRESS ? sizeof p->to : sizeof p->message;
    /* 机身字符输入使用同键连续轮换，上一字符可用 UP 确认以连续输入同键字母。 */
    static const char *const keys[] = {" 0", "1-./", "ABC2", "DEF3", "GHI4", "JKL5", "MNO6", "PQRS7", "TUV8", "WXYZ9"};
    if (key == 14 && n) {
        buf[n - ((uint8_t)buf[n-1] >= 0xa1u && n >= 2 ? 2u : 1u)] = 0;
    } else if (key <= 9) {
        const char *letters = keys[key];
        if (p->edit == ADDRESS && key == 0)
            letters = "0";
        if (n && p->last_key == key && now - p->key_time <= 800u) {
            const char *prev = strchr(letters, buf[n - 1]);
            buf[n - 1] = prev && prev[1] ? prev[1] : letters[0];
        } else if (n + 1 < cap) {
            buf[n] = letters[0];
            buf[n + 1] = 0;
        }
    }
    p->last_key = key;
    p->key_time = now;
}

static bool message_has_gb(const char *s)
{
    while (*s)
        if ((uint8_t)*s++ >= 0xa1u) return true;
    return false;
}

bool aprs_review_scrolls(const struct aprs_page *p)
{
    return p->edit == REVIEW && strlen(p->message) > 14 && message_has_gb(p->message);
}

static void wrapped(uint8_t *fb, unsigned page, const char *s)
{
    while (*s && page < 7) {
        char line[22];
        unsigned n = strlen(s);
        if (n > 21)
            n = 21;
        memcpy(line, s, n);
        line[n] = 0;
        frontpanel_draw_text(fb, page++, line, false);
        s += n;
    }
}

void aprs_draw_packet(uint8_t *fb, unsigned page, const struct aprs_packet *packet)
{
    frontpanel_draw_text(fb, page, packet->sender[0] ? packet->sender : "LISTENING", false);
    wrapped(fb, page + 1u, packet->text);
}

void aprs_page_draw(const struct aprs_page *p, uint8_t *fb)
{
    frontpanel_draw_text(fb, 0, "APRS 1200", true);
    if (p->edit == INBOX || p->edit == HISTORY) {
        aprs_draw_packet(fb, 1, &p->last);
        if (p->edit == HISTORY) {
            static const char *const names[] = {"REPORTS", "RECEIVED", "SENT"};
            frontpanel_draw_text(fb, 0, names[p->history_ring], true);
            frontpanel_draw_text(fb, 7, "UP/DOWN  MENU BACK", false);
        } else {
            frontpanel_draw_text(fb, 6, "3 REPORT 4 IN 5 OUT", false);
            frontpanel_draw_text(fb, 7, "1 BEACON   2 MESSAGE", false);
        }
    } else {
        frontpanel_draw_text(fb, 1, p->edit == ADDRESS ? "CALLSIGN-SSID" : p->to, true);
        if (p->edit != ADDRESS && message_has_gb(p->message))
            display_channel_name(fb,2,(const uint8_t *)p->message,
                                 p->edit == MESSAGE ? DISPLAY_NAME_END : hal_millis()-p->key_time);
        else
            wrapped(fb, 2, p->edit == ADDRESS ? p->to : p->message);
        frontpanel_draw_text(fb, 7, p->edit == REVIEW ? "MENU SEND   * EDIT" : "MENU NEXT   * DELETE", false);
    }
    if (p->notice)
        frontpanel_draw_text(fb, 6, p->notice, false);
}
#endif
