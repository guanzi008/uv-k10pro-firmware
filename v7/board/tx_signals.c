#include "voice_tx.h"
#include "receive_board.h"
#include "signaling.h"
#include "k10/hal.h"
#include "k10/spi_nor.h"
#include <stddef.h>
#include <string.h>

/* 中文原厂 0x08018EE8 / 0x08018E10 的两种结束标识。等待留给主循环，
 * 尚在发射的各阶段都能被物理 PTT、按键或超时立即终止。 */
enum { SPEAKER = 0xfd, WAIT = 0xfe, DONE = 0xff };
static const struct bk_register roger[] = {
    {0x21,0x06fd}, {0x24,0x8c2e}, {0x50,0xbb18}, {0x47,0x6042}, {0x70,0xc300}, {0x30,0xc3fa},
    {WAIT,50}, {0x71,0x142a}, {0x50,0x3b18}, {WAIT,80},
    {0x50,0xbb18}, {0x71,0x1c3b}, {0x50,0x3b18}, {WAIT,80},
    {0x50,0xbb18}, {0x70,0}, {0x24,0}, {0x30,0xc1fe}, {DONE,0}
};
static const struct bk_register digital_roger[] = {
    {0x47,0x6042}, {0x58,0x37c3}, {0x72,0x3065}, {0x70,0x00c3}, {0x5d,0x0d00},
    {0x59,0x8068}, {0x59,0x0068}, {0x5a,0x5555}, {0x5b,0x55aa}, {0x5c,0xaa30},
    {0x5f,0xf1a2}, {0x5f,0x7446}, {0x5f,0x61a4}, {0x5f,0x6544}, {0x5f,0x4e8a},
    {0x5f,0xe044}, {0x5f,0xea84}, {WAIT,20}, {0x59,0x0868}, {WAIT,180},
    {0x59,0x0068}, {0x70,0}, {0x58,0}, {DONE,0}
};
/* 0x08011CCA 起。首音的调制已稳定 50 ms，再等 2 ms 接通扬声器。 */
static const struct bk_register call_tone[] = {
    {0x50,0x3b18}, {WAIT,2}, {SPEAKER,1}, {WAIT,40}, {0x50,0xbb18}, {WAIT,20},
    {0x50,0x3b18}, {WAIT,40}, {0x50,0xbb18}, {WAIT,20}, {0x71,0x3269},
    {0x50,0x3b18}, {WAIT,40}, {0x50,0xbb18}, {SPEAKER,0}, {DONE,0}
};
/* 拨号取消执行前四步，语音尾消还复位发射模式，恢复话筒再清静音位。 */
static const struct bk_register voice_audio[] = {
    {0x50,0xbb18}, {0x47,0x6042}, {0x70,0}, {0x24,0}, {0x30,0xc1fe}, {0x50,0x3b18},
};
static const struct bk_register *next;
static uint8_t end_marker;
static uint32_t deadline, ending_limit;
static uint16_t tail;
static bool digital_tail, mute_pending;

static uint8_t dialing = 255;
static uint16_t dial_low, dial_high;
static uint32_t dial_at;

static uint16_t dial_words(unsigned key, bool five, uint16_t *high)
{
    /* 行列取自 0x080182BC，末六键按 0x08006EF4 的映射。 */
    static const uint16_t rows[] = {7196,7950,8796,9715}, cols[] = {12482,13793,15249,16860};
    static const uint8_t position[] = {13,0,1,2,4,5,6,8,9,10,3,7,11,15,12,14};
    *high = five ? 0 : cols[position[key] % 4u];
    return five ? signaling_five_word(key) : rows[position[key] / 4u];
}

static void dial_modulator(bool five, bool sidetone)
{
    bk4829_write_register(0x21, five ? 0x06fd : 0x06d8);
    bk4829_write_register(0x24, five ? 0x8c2e : 0x8c7e);
    bk4829_write_register(0x50, 0xbb18);
    bk4829_write_register(0x47, sidetone ? 0x6342 : 0x6042);
    bk4829_write_register(0x70, five ? 0xc300 : 0xc3c3);
    bk4829_write_register(0x30, 0xc3fa);
}

void tx_dial_poll(uint32_t now)
{
    if (dial_low && now - dial_at >= 50u) {
        bk4829_write_register(0x71, dial_low);
        if (dial_high)
            bk4829_write_register(0x72, dial_high);
        bk4829_write_register(0x50, 0x3b18);
        dial_low = 0;
    }
}

void tx_dial_cancel(void)
{
    if (dialing == 255)
        return;
    bk4829_set_audio_gate(false);
    bk4829_write_table(voice_audio, 4);
    dialing = 255;
    dial_low = 0;
}

void tx_dial_key(uint8_t key, bool pressed, const struct channel *channel, uint32_t now)
{
    if (!pressed) {
        if (key == dialing && dialing != 255) {
            tx_dial_cancel();
            bk4829_write_table(voice_audio + 4, 2);
            /* 0x0800872E：CW 拨号结束仍让语音倒频保持关闭。 */
            voice_scrambler(channel->audio == CHANNEL_CW ? 0 : channel->scrambler);
        }
        return;
    }
    bool five = (channel->signaling & BK_SIGNAL_FIVE) != 0;
    if (dialing != 255 || key >= (five ? 15u : 16u))
        return;
    /* 0x08006EF4：两种键盘共用 0–9、A–D。键 14/15 在 DTMF 为星/井，五音为 E/空。 */
    uint16_t low = dial_words(key, five, &dial_high);
    uint8_t sidetone;
    if (!low || !spi_nor_read(0x1302bu, &sidetone, 1))
        return;
    dialing = key;
    dial_at = now;
    dial_low = low;
    if (sidetone != 0)
        bk4829_set_audio_gate(true);
    voice_scrambler(0);
    dial_modulator(five, sidetone != 0);
}

enum id_phase { ID_IDLE, ID_SETUP, ID_SIDETONE, ID_SYMBOL, ID_GAP, CALL_WAIT, CALL_PLAY };
static struct {
    enum id_phase phase;
    bool five, sidetone, ending, pending_end, failed, call_tone, reply;
    uint8_t mode, repeat, scrambler, index, length[2], code[2][14];
    uint16_t pre, first, normal, special, gap;
    uint32_t at;
} id;

static uint8_t dial_code(uint8_t c, bool five)
{
    if (c >= '0' && c <= '9')
        return c - '0';
    if (c >= 'A' && c <= (five ? 'E' : 'D'))
        return 10u + c - 'A';
    if (!five && (c == '*' || c == '#'))
        return c == '*' ? 14 : 15;
    return 255;
}

static uint16_t bounded_ms(uint16_t ms, unsigned minimum, unsigned fallback)
{
    return ms >= minimum && ms <= 1000u ? ms : fallback;
}

bool tx_id_configure(const struct voice_tx *tx, bool five, const char *contact, bool call_reply)
{
    unsigned mode = tx->ptt_id;
    if (contact) mode |= 1u;
    id.scrambler = tx->scrambler;
    id.call_tone = tx->call_tone;
    id.reply = call_reply;
    id.phase = ID_IDLE;
    id.failed = false;
    id.pending_end = (mode & 2u) != 0;
    id.mode = mode;
    if (!mode)
        return true;
    uint16_t times[8], special;
    uint8_t repeat, sidetone;
    if (!spi_nor_read(0x13068u, times, sizeof times) || !spi_nor_read(0x13042u, &special, 2) ||
        !spi_nor_read(0x13050u, &repeat, 1) || !spi_nor_read(0x1302bu, &sidetone, 1))
        return false;
    id.five = five;
    id.sidetone = sidetone != 0;
    id.repeat = repeat >= 'A' && repeat <= 'E' ? dial_code(repeat, true) : 14;
    id.pre = bounded_ms(times[five], 30, 300);
    id.first = bounded_ms(times[2u + five], 30, 50);
    id.normal = bounded_ms(times[4u + five], 30, 50);
    id.gap = bounded_ms(times[6u + five], five ? 0 : 30, five ? 0 : 50);
    id.special = bounded_ms(special, 30, 50);
    /* 起发前检查五音资源。发射中的逐字符再读失败时立即切断。 */
    if (five && !signaling_five_word(0))
        return false;
    for (unsigned end = 0; end < 2; ++end) {
        if (!(mode & (1u << end)))
            continue;
        uint8_t data[14], last = 255;
        if (call_reply) {
            signaling_reply_code(data);
        } else if (contact && !end) {
            if (!signaling_contact_code(five,contact,data)) return false;
        } else if (!spi_nor_read(0x13088u + 32u * end + 16u * five,data,sizeof data))
            return false;
        unsigned n = 0;
        /* 原厂空串采用 123456/654321，中途非法字符结束；每条最多十四字符。 */
        if (dial_code(data[0], five) == 255)
            memcpy(data, end ? "654321" : "123456", 7);
        while (n < sizeof data) {
            uint8_t key = dial_code(data[n], five);
            if (key == 255)
                break;
            id.code[end][n++] = five && key == last ? id.repeat : key;
            last = five && key == last ? 255 : key;
        }
        id.length[end] = n;
    }
    return true;
}

bool tx_id_active(void)
{
    return id.phase != ID_IDLE;
}

bool tx_id_failed(void)
{
    return id.failed;
}

void tx_id_begin(uint32_t now)
{
    id.ending = false;
    if (!(id.mode & 1u)) {
        if (id.call_tone) {
            id.phase = CALL_WAIT;
            id.at = now + 300u;
        }
        return;
    }
    id.index = 0;
    id.phase = ID_SETUP;
    if (id.sidetone)
        bk4829_set_audio_gate(true);
    id.at = now + (id.sidetone && id.pre < 60u ? 60u : id.pre);
}

static unsigned symbol_ms(unsigned end, unsigned index)
{
    if (!end && !index)
        return id.first;
    return !id.five && id.code[end][index] >= 14u ? id.special : id.normal;
}

static bool sequence_poll(uint32_t now)
{
    if ((int32_t)(now - deadline) < 0)
        return true;
    while (next) {
        struct bk_register command = *next++;
        if (command.reg == WAIT) {
            deadline = now + command.value;
            return true;
        }
        if (command.reg == DONE) {
            next = NULL;
            break;
        }
        if (command.reg == SPEAKER)
            bk4829_set_audio_gate(command.value != 0);
        else
            bk4829_write_register(command.reg, command.value);
    }
    return false;
}

static void prepare_burst(uint16_t word);

static void resume_microphone(void)
{
    BK4829_WRITE_TABLE(voice_audio);
}

bool tx_id_poll(uint32_t now)
{
    if (!tx_id_active() || (int32_t)(now - id.at) < 0)
        return tx_id_active();
    if (id.phase == CALL_WAIT) {
        prepare_burst(0x3c7e);  /* 1500 Hz */
        next = call_tone;
        deadline = now + 50u;
        id.phase = CALL_PLAY;
    }
    if (id.phase == CALL_PLAY) {
        if (sequence_poll(now)) return true;
        resume_microphone();
        voice_scrambler(id.scrambler);
        id.phase = ID_IDLE;
        return false;
    }
    if (id.phase == ID_SIDETONE) {
        bk4829_set_audio_gate(true);
        id.at = now + 60u;
        id.phase = ID_SYMBOL;
        return true;
    }
    if (id.phase == ID_SETUP)
        dial_modulator(id.five, id.sidetone);
    if (id.phase == ID_GAP) {
        if (id.gap)
            bk4829_write_register(0x50, 0xbb18);
        id.phase = ID_SYMBOL;
        ++id.index;
        if (id.gap) {
            id.at = now + id.gap;
            return true;
        }
    }
    if (id.index < id.length[id.ending]) {
        unsigned code = id.code[id.ending][id.index];
        uint16_t high;
        uint16_t low = dial_words(code, id.five, &high);
        if (!low) {
            id.failed = true;
            return false;
        }
        bk4829_write_register(0x71, low);
        if (high)
            bk4829_write_register(0x72, high);
        bk4829_write_register(0x50, 0x3b18);
        id.phase = ID_GAP;
        id.at = now + symbol_ms(id.ending, id.index);
        return true;
    }
    bk4829_set_audio_gate(false);
    id.phase = ID_IDLE;
    if (!id.ending) {
        resume_microphone();
        if (id.call_tone) {
            /* BOT 已完成的路径只等待 75 ms，再进入同一个三声序列。 */
            id.phase = CALL_WAIT;
            id.at = now + 75u;
            return true;
        }
        voice_scrambler(id.scrambler);
    }
    return false;
}

static void prepare_burst(uint16_t word)
{
    /* 0x08011CA4 → 0x08017E60。1750 Hz 的 BK 字为 18067，开启本地侧音。 */
    static const struct bk_register audio_setup[] = {
        {0x21,0x06fd}, {0x24,0x8c2e}, {0x50,0xbb18}, {0x70,0xc300},
    };
    BK4829_WRITE_TABLE(audio_setup);
    bk4829_write_register(0x71, word);
    bk4829_write_register(0x47, 0x6342);
    bk4829_write_register(0x30, 0xc3fa);
}

static void tx_burst(uint16_t word)
{
    prepare_burst(word);
    hal_delay_ms(50);
    bk4829_write_register(0x50, 0x3b18);
    hal_delay_ms(2);
    bk4829_set_audio_gate(true);
}

void tx_1750_begin(void)
{
    tx_burst(18067);
}

void tx_alarm_burst(void)
{
    tx_burst(5162);
}

void tx_alarm_local(bool initial)
{
    if (initial) {
        static const struct bk_register audio_setup[] = {
            {0x50,0xbb18}, {0x47,0x6342}, {0x70,0xe000},
        };
        BK4829_WRITE_TABLE(audio_setup);
    }
    bk4829_write_register(0x30, 0);
    bk4829_write_register(0x30, 0x0302);
    if (initial)
        bk4829_write_register(0x71, 5162);
}

void tx_alarm_pitch(unsigned step)
{
    /* 0x08017EC8 采用截断。初始 500 Hz，每拍加 25 Hz，1500 Hz 后回到 500。 */
    bk4829_write_register(0x71, (500u + 25u * step) * 258111u / 25000u);
}

void tx_signal_cancel(void)
{
    id.phase = ID_IDLE;
    id.pending_end = false;
    next = NULL;
    tail = 0;
    bk4829_set_audio_gate(false);
    static const struct bk_register stop_signals[] = {
        {0x59,0x0068}, {0x58,0}, {0x70,0}, {0x24,0},
    };
    BK4829_WRITE_TABLE(stop_signals);
}

void tx_end_prepare(const struct voice_tx *tx)
{
    end_marker = tx->roger;
    tail = tx->tail_ms;
    digital_tail = (tx->tone >> 24) >= BK_TONE_DCS;
    ending_limit = tail + (tx->roger == 1 ? 210u : tx->roger == 2 ? 200u : 0u);
}

bool tx_end_begin(uint32_t now)
{
    mute_pending = true;
    next = end_marker == 1 ? roger : end_marker == 2 ? digital_roger : NULL;
    deadline = now;
    ending_limit += now;
    if (id.pending_end) {
        ending_limit += id.sidetone ? 62u : 0u;
        for (unsigned i = 0; i < id.length[1]; ++i)
            ending_limit += symbol_ms(1, i) + id.gap;
    }
    return tx_end_poll(now);
}

bool tx_end_poll(uint32_t now)
{
    /* 若前台迟到超过此配置整段应有的结束时刻，不再补播过期的尾音。 */
    if ((int32_t)(now - ending_limit) > 0)
        return false;
    if (sequence_poll(now))
        return true;
    if (id.pending_end) {
        id.pending_end = false;
        id.ending = true;
        id.index = 0;
        dial_modulator(id.five, id.sidetone);
        id.phase = id.sidetone ? ID_SIDETONE : ID_SYMBOL;
        id.at = now + (id.sidetone ? 2u : 0u);
    }
    if (tx_id_poll(now))
        return true;
    if (id.failed)
        return false;
    if (!mute_pending)
        return false;
    /* 0x080107FE → 0x08010864。DCS 与模拟/无亚音使用不同的尾消寄存器。 */
    if (!id.reply)
        bk4829_write_table(voice_audio, 5);
    mute_pending = false;
    if (!tail)
        return false;
    bk4829_write_register(digital_tail ? 0x52 : 0x07, digital_tail ? 0x828f : 0x046f);
    bk4829_write_register(0x51, digital_tail ? 0x8040 : 0x9040);
    deadline = now + tail;
    tail = 0;
    return true;
}

/* 超时退出也会令 tx_end_poll 返回 false。只允许正常走完尾消的 PTT 追加信标。 */
bool tx_end_completed(uint32_t now)
{
    return !id.failed && !mute_pending && (int32_t)(now - deadline) >= 0;
}
