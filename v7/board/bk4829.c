#include "receive_board.h"
#include "receiver.h"
#include "signaling.h"

#include "k10/board.h"
#include "k10/hal.h"
#include "k10/mmio.h"
#include "k10/spi_nor.h"

#define RADIO_IO K10_GPIOF_BASE
#define RCC_IOPENR (K10_RCC_BASE + 0x34u)
#define MODER (RADIO_IO + 0x00u)
#define OTYPER (RADIO_IO + 0x04u)
#define IDR (RADIO_IO + 0x10u)
#define SET (RADIO_IO + 0x18u)
#define CLEAR (RADIO_IO + 0x28u)

#define SCK (1u << 5)
#define SDIO (1u << 6)
#define CS (1u << 9)
#define DATA_MODE (3u << 12)

enum {
    REG_RESET_ID = 0x00,
    REG_RECEIVER = 0x30,
    REG_OUTPUTS = 0x33,
    REG_PA = 0x36,
    REG_POWER = 0x37,
    REG_FREQ_LO = 0x38,
    REG_FREQ_HI = 0x39,
    REG_IF = 0x3d,
    REG_BANDWIDTH = 0x43,
    REG_AF = 0x47,
    REG_RSSI = 0x67
};

#define VHF_FILTER (1u << 2)
#define UHF_FILTER (1u << 3)
#define RX_INDICATOR (1u << 4)
#define RX_GATE_PIN (1u << 6)

static bool present, fm_audio, rx_sleeping;
#if K10_FEATURE_APRS
static bool aprs_channel;
#endif
static enum bk4829_scan_state scan_audio_state;
static enum signaling_mode decoder;
static uint16_t gpio_state;
static uint32_t tuned_hz;
static bool squelch_enabled, squelch_open, monitor_override, retry_irq;
static uint32_t last_irq_poll, tone_lost_at, tail_muted_at;
static bool have_tail_setting, suppress_tail, tail_armed, tail_muted;
static uint8_t tone_type;
static bool vox_enabled, vox_voice;
static bool vox_blocked;
static uint32_t vox_open_at;
static uint16_t vox_open, vox_close, receive_irq_mask;
static bool audio_gate, tone_match, tone_holding, tone_split, weather_scan, weather_audio;
#if K10_HAS_FM_RADIO
static bool fm_watch;

void bk4829_fm_watch(bool enable)
{
    fm_watch = enable;
}

bool bk4829_fm_call(void)
{
    return weather_audio || (bk4829_scan_rx_qualified() && signaling_allows_audio());
}
#endif
enum { IRQ_OPEN = 1u << 2, IRQ_CLOSE = 1u << 3, CTCSS_FOUND = 1u << 6, CTCSS_LOST = 1u << 7,
       DCS_FOUND = 1u << 8, DCS_LOST = 1u << 9, CTCSS_TAIL = 1u << 10 };
#if K10_FEATURE_BK_SPECTRUM
static uint16_t saved_bandwidth;
static bool sweep_profile;
#endif

static void send(uint16_t value, unsigned bits)
{
    for (unsigned i = bits; i > 0; --i) {
        if (value & (1u << (i - 1))) {
            mmio_write32(SET, SDIO);
        } else {
            mmio_write32(CLEAR, SDIO);
        }
        hal_delay_us(2);
        mmio_write32(SET, SCK);
        hal_delay_us(2);
        mmio_write32(CLEAR, SCK);
    }
}

static void write_register(uint8_t reg, uint16_t value)
{
    mmio_write32(CLEAR, CS | SCK);
    send(reg, 8);
    send(value, 16);
    mmio_write32(SET, CS | SCK | SDIO);
}

static uint16_t read_register(uint8_t reg)
{
    mmio_write32(CLEAR, CS | SCK);
    /* 地址最高位置 1 发起读操作，随后释放双向 SDIO 让芯片驱动 16 位返回值。 */
    send((uint8_t)(reg | 0x80u), 8);
    mmio_modify32(MODER, DATA_MODE, 0);
    uint16_t value = 0;
    for (unsigned i = 0; i < 16; ++i) {
        mmio_write32(SET, SCK);
        hal_delay_us(2);
        value = (uint16_t)((value << 1) | ((mmio_read32(IDR) & SDIO) != 0));
        mmio_write32(CLEAR, SCK);
        hal_delay_us(2);
    }
    mmio_write32(SET, CS | SCK | SDIO);
    mmio_modify32(MODER, DATA_MODE, 1u << 12);
    return value;
}

/* 常量寄存器序列保持原有写入顺序。动态参数、延时和引脚复查仍由调用处执行。 */
static void write_table(const struct bk_register *table, unsigned count)
{
    for (unsigned i = 0; i < count; ++i)
        write_register(table[i].reg,table[i].value);
}

void bk4829_write_table(const struct bk_register *table, unsigned count)
{
    if (present)
        write_table(table,count);
}

void bk4829_write_register(uint8_t reg, uint16_t value)
{
    if (present)
        write_register(reg, value);
}

uint16_t bk4829_read_register(uint8_t reg)
{
    return present ? read_register(reg) : 0xffffu;
}

void bk4829_set_output(unsigned gpio, bool on)
{
    if (present && gpio <= 6) {
        uint16_t mask = (uint16_t)(0x40u >> gpio);
        gpio_state = (uint16_t)((gpio_state & ~mask) | (on ? mask : 0u));
        write_register(REG_OUTPUTS, gpio_state);
    }
}

static void write_decoder_table(const uint8_t *coefficients, unsigned count)
{
    for (unsigned i = 0; i < count; ++i)
        write_register(0x09, (uint16_t)((i << 12) | coefficients[i]));
}

static void write_dtmf_table(void)
{
    static const uint8_t coefficients[16] = {
        0x6f, 0x6b, 0x67, 0x62, 0x50, 0x47, 0x3a, 0x2c,
        0x41, 0x37, 0x25, 0x17, 0xe4, 0xcb, 0xb5, 0x9f
    };
    write_decoder_table(coefficients, sizeof coefficients);
}

bool bk4829_probe(void)
{
    if (present) {
        return true;
    }
    mmio_modify32(RCC_IOPENR, 0, 1u << 5);
    (void)mmio_read32(RCC_IOPENR);
    mmio_write32(SET, CS | SCK | SDIO);
    mmio_modify32(OTYPER, CS | SCK | SDIO, 0);
    mmio_modify32(MODER, (3u << 10) | DATA_MODE | (3u << 18),
                  (1u << 10) | (1u << 12) | (1u << 18));
    if (read_register(REG_RESET_ID) != 0x4829) {
        return false;
    }
    /* 原厂 0x08019280 对 PA6 选推挽输出、速度 3、上拉。
     * 先清锁存再切换为输出，保持首次接收事件前的低电平。 */
    mmio_modify32(RCC_IOPENR, 0, 1u);
    (void)mmio_read32(RCC_IOPENR);
    mmio_write32(K10_GPIOA_BASE + 0x28u, RX_GATE_PIN);
    mmio_modify32(K10_GPIOA_BASE + 0x04u, RX_GATE_PIN, 0);
    mmio_modify32(K10_GPIOA_BASE + 0x08u, 3u << 12, 3u << 12);
    mmio_modify32(K10_GPIOA_BASE + 0x0cu, 3u << 12, 1u << 12);
    mmio_modify32(K10_GPIOA_BASE + 0x00u, 3u << 12, 1u << 12);
    /* 中文 8.01.49 的 0x080186D4 初始化电源、增益表和射频寄存器。
     * REG36 沿用该初始化过程的功放关闭值。 */
    static const struct bk_register init[] = {
        {REG_RESET_ID,0x8000},{REG_RESET_ID,0},{REG_RECEIVER,0},
        {REG_POWER, 0x9d1f}, {REG_PA, 0x0022}, {0x10, 0x0318}, {0x11, 0x033a},
        {0x12, 0x03db}, {0x13, 0x03df}, {0x14, 0x0210}, {0x49, 0x2ab2},
        {0x7b, 0x73dc}, {0x7d, 0xe920}, {0x48, 0x33a8}, {0x40, 0x3516},
    };
    static const struct bk_register filters[] = {
        {0x1c, 0x07c0}, {0x1d, 0xe555}, {0x1e, 0x4c58}, {0x1f, 0xc65a},
        {0x3e, 0x94c6}, {0x73, 0x4691}, {0x77, 0x88ef}, {0x19, 0x1041},
        {0x28, 0x0b40}, {0x29, 0xaa00}, {0x2a, 0x6600}, {0x2c, 0x1822},
        {0x2f, 0x9890}, {0x53, 0x2028}, {0x7e, 0x303e}, {0x46, 0x600a},
        {0x4a, 0x5430}, {0x07, 0x61ce}, {0x3f, 0}
    };
    write_table(init,sizeof init / sizeof *init);
    write_dtmf_table();
    write_table(filters,sizeof filters / sizeof *filters);
    gpio_state = 0x8000;
    write_register(REG_OUTPUTS, gpio_state);
    present = true;
    bk4829_set_audio(BK4829_AUDIO_FM);
    return true;
}

bool bk4829_frequency_supported(uint32_t hz)
{
    return (hz >= 18000000 && hz <= 630000000) ||
           (hz >= 840000000 && hz <= 1300000000);
}

static const uint32_t stock_bands[BK4829_STOCK_BANDS][2] = {
    {25000000, 76000000}, {108000000, 135999900}, {136000000, 173999900},
    {174000000, 349999900}, {350000000, 399999900},
    {400000000, 469999900}, {470000000, 580000000}
};

bool bk4829_stock_limits(unsigned band, uint32_t *low_hz, uint32_t *high_hz)
{
    if (band >= BK4829_STOCK_BANDS)
        return false;
    *low_hz = stock_bands[band][0];
    *high_hz = stock_bands[band][1];
    return true;
}

unsigned bk4829_stock_band(uint32_t hz)
{
    /* 中文 8.01.49 的 0x08005834 查七段校准表，边界已换算为 Hz。 */
    for (unsigned band = 0; band < BK4829_STOCK_BANDS; ++band) {
        if (hz >= stock_bands[band][0] && hz <= stock_bands[band][1]) {
            return band;
        }
    }
    return BK4829_STOCK_BANDS;
}

static bool tune(uint32_t hz, bool verify)
{
    if (!present || !bk4829_frequency_supported(hz)) {
        return false;
    }
    /* REG38/39 合为 10 Hz 频率字。跨 280 MHz 时 REG33 同时切换前端滤波。 */
    uint32_t units = (hz + 5u) / 10u;
    uint16_t path = hz < 280000000 ? VHF_FILTER : UHF_FILTER;
    uint16_t next_gpio = (uint16_t)((gpio_state & ~(VHF_FILTER | UHF_FILTER)) | path);
    bool full = verify || !tuned_hz || next_gpio != gpio_state ||
                bk4829_stock_band(units * 10u) != bk4829_stock_band(tuned_hz);
    if (next_gpio != gpio_state) {
        gpio_state = next_gpio;
        write_register(REG_OUTPUTS, gpio_state);
    }
    write_register(REG_FREQ_LO, (uint16_t)units);
    write_register(REG_FREQ_HI, (uint16_t)(units >> 16));
    if (full) {
        write_register(REG_POWER, 0x9f1f);
    }
    write_register(REG_RECEIVER, 0);
    write_register(REG_RECEIVER, 0xbff1);
    if (full) {
        uint32_t lo = read_register(REG_FREQ_LO);
        uint32_t hi = read_register(REG_FREQ_HI);
        if (((hi << 16) | lo) != units) {
            bk4829_rx_off();
            return false;
        }
    }
    tuned_hz = units * 10u;
    return true;
}

bool bk4829_tune_rx_hz(uint32_t hz)
{
    return tune(hz, true);
}

#if K10_FEATURE_BK_SPECTRUM
bool bk4829_sweep_rx_hz(uint32_t hz)
{
    /* 原厂 0x080189E0 同频段快扫依次写频率低字、高字和两次接收控制。 */
    return tune(hz, false);
}
#endif

uint32_t bk4829_rx_hz(void)
{
    return tuned_hz;
}

static void set_demodulator(enum bk4829_audio mode)
{
    /* 0x0801838C 清除旧解调状态。0x080067C2 根据原厂模式调用
     * 0x080183D0，AM 和 USB/CW 都在这套检波参数上工作。 */
    bool usb = mode == BK4829_AUDIO_USB;
    uint16_t demod = read_register(0x31) & 0xfff0u;
    write_register(0x31, demod);
    write_register(0x51, 0);
    write_register(0x24, 0);
    write_register(0x31, read_register(0x31) & 0xfffeu);
    static const struct bk_register default_profile[] = {
        {0x42,0x6b5a}, {0x2a,0x7400}, {0x2b,0}, {0x2f,0x9890},
        {0x52,0x028f},
    };
    write_table(default_profile,sizeof default_profile / sizeof *default_profile);
    if (mode != BK4829_AUDIO_FM) {
        write_register(0x31, read_register(0x31) | 1u);
        static const struct bk_register am_usb_profile[] = {
            {0x42,0x6f5c}, {0x2a,0x7434}, {0x2b,0x0400}, {0x2f,0x9990},
        };
        write_table(am_usb_profile,sizeof am_usb_profile / sizeof *am_usb_profile);
    }
    /* 原厂模式 2/3 另选零中频和 AF 输出 5。FM/AM 使用 AF 输出 1。 */
    write_register(REG_IF, usb ? 0 : 0x2aab);
    write_register(REG_AF, usb ? 0x6542 : 0x6142);
}

void bk4829_set_channel_audio(enum bk4829_audio mode, bool narrow)
{
    if (!present)
        return;
    /* 中文 8.01.49 主接收路径 0x08006740 按模式设置 REG43。
     * 只有 FM 使用信道窄带位。AM 和 USB/CW 各有固定滤波值。 */
    fm_audio = mode == BK4829_AUDIO_FM;
    uint16_t bandwidth;
    switch (mode) {
    case BK4829_AUDIO_AM:  bandwidth = 0x345c; break;
    case BK4829_AUDIO_USB: bandwidth = 0x005c; break;
    default:               bandwidth = narrow ? 0x4048 : 0x3028; break;
    }
    write_register(REG_BANDWIDTH, bandwidth);
    set_demodulator(mode);
}

void bk4829_set_audio(enum bk4829_audio mode)
{
    bk4829_set_channel_audio(mode, false);
}

#if K10_FEATURE_BK_SPECTRUM
bool bk4829_begin_sweep(void)
{
    const uint16_t bandwidth = 0x4048; /* 原厂 0x0801168E 的频谱带宽配置。 */
    if (!present) {
        return false;
    }
    if (sweep_profile) {
        return true;
    }
    uint16_t previous = read_register(REG_BANDWIDTH);
    if (previous == 0xffffu) {
        return false;
    }
    saved_bandwidth = previous;
    sweep_profile = true;
    write_register(REG_BANDWIDTH, bandwidth);
    if (read_register(REG_BANDWIDTH) == bandwidth) {
        /* 扫描临时使用 FM 检波。本次进入前的 REG43 已保存，暂停时恢复。 */
        set_demodulator(BK4829_AUDIO_FM);
        return true;
    }
    bk4829_end_sweep();
    return false;
}

bool bk4829_end_sweep(void)
{
    if (sweep_profile) {
        write_register(REG_BANDWIDTH, saved_bandwidth);
        if (read_register(REG_BANDWIDTH) != saved_bandwidth) {
            return false;
        }
        sweep_profile = false;
    }
    return true;
}
#endif

/* REG33 bit4 跟随裸载波，PA6 跟随已通过亚音鉴别的接收。 */
bool bk4829_carrier_present(void)
{
    return squelch_open;
}

#if K10_FEATURE_APRS
bool bk4829_aprs_carrier(void)
{
    return aprs_channel && squelch_open;
}
#endif

bool bk4829_receiving(void)
{
    return audio_gate;
}

/* 本地按键音使用 TONE1 和音频 DAC。PA6 指向扬声器，独立于静噪门控状态。 */
enum beep_phase { BEEP_IDLE, BEEP_SETUP, BEEP_GATE, BEEP_PLAY, BEEP_MUTE, BEEP_CLOSE,
                  BEEP_RESTORE, BEEP_PITCH };
static struct {
    uint32_t due;
    uint16_t af, gain, tone, pitch;
    uint8_t phase;
    bool second, ring;
} beep;

static void beep_gate(bool on)
{
    mmio_write32(K10_GPIOA_BASE + (on ? 0x18u : 0x28u), RX_GATE_PIN);
}

static void beep_restore(void)
{
    write_register(0x70, beep.tone);
    write_register(REG_AF, 0x6042);
    write_register(0x50, beep.gain);
    write_register(REG_RECEIVER, 0);
    write_register(REG_RECEIVER, 0xbff1);
}

void bk4829_key_beep_stop(void)
{
    /* 重调、PC13 或收到 IRQ 时先完整交还音路，随后原业务才写自己的寄存器。 */
    if (beep.phase > BEEP_SETUP) {
        beep_gate(false);
        if (beep.phase != BEEP_PITCH)
            beep_restore();
        write_register(0x71, beep.pitch);
        write_register(REG_AF, beep.af);
    }
    beep.phase = BEEP_IDLE;
}

bool bk4829_ringing(void)
{
    return beep.phase != BEEP_IDLE && beep.ring;
}

void bk4829_beep(enum bk_beep kind, uint32_t now)
{
    if (!squelch_enabled || squelch_open || audio_gate || vox_voice || retry_irq ||
        (gpio_state & (1u << 5)) || (read_register(0x0c) & 1u))
        return;
    bk4829_key_beep_stop();
    if (read_register(REG_RECEIVER) != 0xbff1) return;
    beep_gate(false);
    beep.second = kind == BK_BEEP_REJECT;
    beep.ring = kind == BK_BEEP_RING;
    beep.phase = BEEP_SETUP;
    beep.due = now + 20u;
}

bool bk4829_key_beep_poll(uint32_t now)
{
    if (beep.phase == BEEP_IDLE || (int32_t)(now - beep.due) < 0)
        return beep.phase != BEEP_IDLE;
    unsigned wait;
    uint8_t next = beep.phase + 1u;
    switch (beep.phase) {
    case BEEP_SETUP:
        beep.af = read_register(REG_AF);
        beep.gain = read_register(0x50);
        beep.tone = read_register(0x70);
        beep.pitch = read_register(0x71);
        static const struct bk_register beep_setup[] = {
            {0x50,0xbb18}, {REG_AF,0x6342}, {0x70,0xa300}, {REG_RECEIVER,0},
            {REG_RECEIVER,0x0302},
        };
        write_table(beep_setup,sizeof beep_setup / sizeof *beep_setup);
        write_register(0x71, beep.ring ? 4542u : beep.second ? 5162u : 10324u);
        wait = 2;
        break;
    case BEEP_GATE:
        beep_gate(true);
        wait = 60;  /* 原厂 0x0800E7CC 在启扬声器后等待，再解除静音。 */
        break;
    case BEEP_PLAY:
        write_register(0x50, 0x3b18);
        wait = beep.ring ? 500u : 60u;
        break;
    case BEEP_MUTE:
        write_register(0x50, 0xbb18);
        if (beep.second) {
            beep.second = false;
            next = BEEP_PLAY;
        }
        wait = 20;
        break;
    case BEEP_CLOSE:
        beep_gate(false);
        wait = 5;
        break;
    case BEEP_RESTORE:
        beep_restore();
        wait = 5;
        break;
    default:
        write_register(0x71, beep.pitch);
        write_register(REG_AF, beep.af);
        beep.phase = BEEP_IDLE;
        return false;
    }
    beep.phase = next;
    beep.due = now + wait;
    return true;
}

void bk4829_set_audio_gate(bool enable)
{
    if (enable) bk4829_key_beep_stop();
    if (present && audio_gate != enable) {
        mmio_write32(K10_GPIOA_BASE + (enable ? 0x18u : 0x28u), RX_GATE_PIN);
        audio_gate = enable;
    }
}

bool bk4829_scan_rx_qualified(void)
{
    return squelch_open && !weather_scan && !tail_muted && (!tone_type || tone_match || tone_holding);
}

static void update_receive_outputs(void)
{
    bool indicator = monitor_override || squelch_open;
    uint16_t next = (uint16_t)((gpio_state & ~RX_INDICATOR) | (indicator ? RX_INDICATOR : 0));
    if (present && next != gpio_state) {
        gpio_state = next;
        write_register(REG_OUTPUTS, gpio_state);
    }
#if K10_HAS_FM_RADIO
    /* PA6 为对讲和广播共用的扬声器。关闭广播音源后再开放对讲音频。 */
    if (fm_watch)
        return;
#endif
    /* 扫描期间原厂 0x0800D90C 绕过普通来电号码筛选，仍需通过载波和亚音。 */
    bool allowed = scan_audio_state == BK_SCAN_AUDIO || (scan_audio_state == BK_SCAN_OFF && signaling_allows_audio());
    bk4829_set_audio_gate(monitor_override || weather_audio || (bk4829_scan_rx_qualified() && allowed));
}

void bk4829_scan_audio(enum bk4829_scan_state state)
{
    scan_audio_state = state;
    update_receive_outputs();
}

#if K10_FEATURE_WX
void bk4829_weather_audio(bool enable)
{
    weather_audio = weather_scan && enable;
    update_receive_outputs();
}
#endif

/* 数字亚音为 9 位码加固定前缀，原厂 0x0801890C 计算 Golay 校验位。 */
uint32_t bk4829_dcs_word(uint32_t code)
{
    uint32_t data = code | 0x800u;
    uint16_t remainder = (uint16_t)data;
    for (unsigned i = 0; i < 12; ++i) {
        remainder <<= 1;
        if (remainder & 0x1000u)
            remainder ^= 0x8eau;
    }
    return data | ((uint32_t)((remainder & 0xfffu) >> 1) << 12);
}

static uint16_t setup_receive_tone(uint32_t setting)
{
    unsigned type = (setting & ~BK_TONE_SPLIT) >> 24;
    uint32_t value = setting & 0xffffffu;
    tone_type = type < BK_TONE_WEATHER ? type : BK_TONE_NONE;
    tone_split = (setting & BK_TONE_SPLIT) != 0;
    weather_scan = type == BK_TONE_WEATHER_SCAN;
    if (type == BK_TONE_WEATHER || weather_scan)
        return IRQ_OPEN | IRQ_CLOSE;
    if (tone_type == BK_TONE_NONE || tone_type == BK_TONE_CTCSS) {
        uint32_t tenth_hz = tone_type == BK_TONE_NONE ? 550u : value;
        write_register(0x51, 0x9040);
        write_register(0x07, (uint16_t)(tenth_hz * 2065u / 1000u));
        if (tone_type == BK_TONE_NONE)
            write_register(0x52, 0x008f);
        else
            write_register(0x07, 0x21ce);
        return IRQ_OPEN | IRQ_CLOSE | CTCSS_FOUND | CTCSS_LOST | (tone_type ? CTCSS_TAIL : 0u);
    }
    if (tone_type == BK_TONE_DCS || tone_type == BK_TONE_DCS_INVERTED) {
        value = bk4829_dcs_word(value);
        if (tone_type == BK_TONE_DCS_INVERTED)
            value ^= 0x7fffffu;
    }
    write_register(0x51, tone_type == BK_TONE_RAW24 ? 0x8820 : 0x8020);
    write_register(0x07, 0x0ad7);
    write_register(0x08, value & 0xfffu);
    write_register(0x08, 0x8000u | (value >> 12));
    return IRQ_OPEN | IRQ_CLOSE | CTCSS_FOUND | CTCSS_LOST | DCS_FOUND | DCS_LOST;
}

static uint16_t write_vox_profile(void)
{
    if (!vox_enabled)
        return 0;
    uint16_t reg31 = read_register(0x31);
    write_register(0x46, 0x6000u | (vox_open & 0x7ffu));
    write_register(0x79, 0x1800u | (vox_close & 0x7ffu));
    write_register(0x7a, 0x289a);
    write_register(0x31, reg31 | 4u);
    return 0x30u;
}

bool bk4829_vox_configure(bool on, uint8_t level)
{
    if (on) {
        uint16_t open, close;
        unsigned offset = 2u * (level <= 9 ? level : 5u);
        if (!spi_nor_read(0x20128u + offset, &open, sizeof open) ||
            !spi_nor_read(0x20140u + offset, &close, sizeof close))
            return false;
        vox_open = open;
        vox_close = close;
    }
    vox_enabled = on;
    vox_blocked = false;
    vox_voice = false;
    if (squelch_enabled) {
        if (on)
            write_vox_profile();
        else
            write_register(0x31, (uint16_t)(read_register(0x31) & ~4u));
        write_register(0x3f, (uint16_t)(receive_irq_mask | (on ? 0x30u : 0u)));
    }
    return true;
}

bool bk4829_vox_active(void)
{
    return vox_voice && !vox_blocked;
}

bool bk4829_vox_ready(uint32_t now)
{
    return bk4829_vox_active() && now - vox_open_at >= 200u;
}

void bk4829_vox_block(void)
{
    /* 超时、拒发或异常中止后，须先收到真正的麦克风闭门中断。 */
    vox_blocked = true;
}

static void vox_event(uint16_t events, uint32_t now)
{
    if (events & 0x10u) {
        vox_open_at = now;
        vox_voice = true;
    }
    if (events & 0x20u)
        vox_voice = vox_blocked = false;
}

/* 省电收听窗口在 VOX 起始中断延长 40 拍；门控策略仍由正常发射入口决定。 */
bool bk4829_vox_rising(uint32_t now)
{
    return vox_enabled && vox_voice && vox_open_at == now;
}

void bk4829_vox_tx_begin(void)
{
    /* RX 停止时会关中断。发射中仍需监听话筒，释放后才能开始尾音。 */
    write_register(0x3f, write_vox_profile());
    vox_voice = true;
}

bool bk4829_vox_tx_poll(uint32_t now)
{
    if (now - last_irq_poll < 10u)
        return true;
    last_irq_poll = now;
    uint16_t status = read_register(0x0c);
    if (status == 0xffffu)
        return false;
    if (status & 1u) {
        write_register(0x02, 0);
        uint16_t event = read_register(0x02);
        if (!event || event == 0xffffu)
            return false;
        vox_event(event, now);
    }
    return true;
}

void bk4829_rx_sleep(bool sleep)
{
    if (!present || sleep == rx_sleeping)
        return;
    /* 0x08011658 / 0x0801223C。GPIO0 控制外部接收通路，GPIO1 是独立发射通路。 */
    if (sleep) {
        write_register(0x31, read_register(0x31) & ~4u);
        write_register(REG_RECEIVER, 0);
        write_register(REG_POWER, 0x1d00);
        bk4829_set_output(0, false);
    } else {
        bk4829_set_output(0, true);
        write_register(REG_POWER, 0x9f1f);
        write_register(REG_RECEIVER, 0);
        write_register(REG_RECEIVER, 0xbff1);
        write_vox_profile();
    }
    rx_sleeping = sleep;
}

void bk4829_squelch_stop(void)
{
    bk4829_key_beep_stop();
    bk4829_rx_sleep(false);
#if K10_FEATURE_APRS
    receiver_background_audio_stop();
    aprs_channel = false;
#endif
    if (squelch_enabled)
        write_register(0x3f, 0);
    squelch_enabled = squelch_open = monitor_override = retry_irq = false;
    tone_type = BK_TONE_NONE;
    decoder = SIGNAL_OFF;
    vox_voice = false;
    signaling_stop();
    scan_audio_state = BK_SCAN_OFF;
    tone_match = tone_holding = weather_scan = weather_audio = tail_muted = false;
    update_receive_outputs();
}

void bk4829_squelch_start(uint32_t nominal_hz, uint8_t level, uint32_t rx_tone, uint8_t signaling)
{
    if (!present || !tuned_hz)
        return;
    if (!(gpio_state & 0x40u))
        bk4829_set_output(0, true);
    /* 0x0800572C 以标称接收频率选校准记录，表外沿用第 5 段。 */
    unsigned band = bk4829_stock_band(nominal_hz);
    if (band == BK4829_STOCK_BANDS)
        band = 5;
    uint8_t limits[6] = {0, 0, 127, 127, 255, 255};
    if (level) {
        uint8_t pairs[12];
        if (level > 9 || !spi_nor_read(0x20000u + 24u * band, pairs, sizeof pairs))
            return;
        bool erased = true;
        for (unsigned i = 0; i < 6; ++i) {
            /* 原厂先截为 8 位，再把两项噪声门限限制到 7 位。 */
            uint8_t base = pairs[2 * i], step = pairs[2 * i + 1];
            uint8_t value = (uint8_t)(base + (level - 1u) * step);
            limits[i] = (i == 2 || i == 3) && value > 127 ? 127 : value;
            if (base != 255 || step != 255)
                erased = false;
        }
        if (erased)
            return;
    }

    /* 换台前已屏蔽事件。使能新频率的开关事件之前，排净旧频道挂起的锁存。 */
    for (unsigned attempt = 0; ; ++attempt) {
        uint16_t status = read_register(0x0c);
        if (status == 0xffff)
            return;
        if (!(status & 1u))
            break;
        if (attempt == 8)
            return;
        write_register(0x02, 0);
        hal_delay_us(1000);
    }
    uint16_t mask = setup_receive_tone(rx_tone);
#if K10_FEATURE_APRS
    aprs_channel = fm_audio && (signaling & BK_SIGNAL_APRS);
#endif
    if (!have_tail_setting) {
        uint8_t setting;
        have_tail_setting = spi_nor_read(0x1301bu, &setting, 1);
        /* 原厂 0x0800F93C 将大于 1 的设置归为 1；NOR 故障下暂不启用。 */
        suppress_tail = have_tail_setting && setting != 0;
    }
    tail_armed = suppress_tail && mask != (IRQ_OPEN | IRQ_CLOSE) && (tone_type || level);
    if (mask != (IRQ_OPEN | IRQ_CLOSE)) {
        decoder = signaling_start(fm_audio ? signaling : signaling & ~BK_SIGNAL_CHANNEL);
        if (decoder != SIGNAL_OFF) {
            if (decoder == SIGNAL_DTMF)
                write_dtmf_table();
            else
                write_decoder_table(signaling_five_coefficients(), 15);
            write_register(0x21, decoder == SIGNAL_DTMF ? 0x06d8 : 0x06fd);
            write_register(0x24, decoder == SIGNAL_DTMF ? 0x8c7e : 0x8c2e);
            mask |= 1u << 11;
        }
    }
    receive_irq_mask = mask;
    write_register(0x3f, mask | write_vox_profile());
    write_register(0x70, 0);
    write_register(0x4d, 0xa000u | limits[4]);
    write_register(0x4e, 0x6f00u | limits[5]);
    write_register(0x4f, ((uint16_t)limits[3] << 8) | limits[2]);
    write_register(0x78, ((uint16_t)limits[0] << 8) | limits[1]);
    /* 0x08018974 装载完六项门限后，调用 0x080189BC 重启接收。 */
    static const struct bk_register restart[] = {
        {REG_POWER,0x9f1f}, {REG_RECEIVER,0}, {REG_RECEIVER,0xbff1},
    };
    write_table(restart,sizeof restart / sizeof *restart);
    squelch_enabled = true;
    last_irq_poll = hal_millis();
}

void bk4829_squelch_monitor(bool on)
{
    monitor_override = on && tuned_hz;
    update_receive_outputs();
}

static void service_tone_timers(uint32_t now)
{
    /* 同频失码和尾音静音使用两个独立的原厂倒计时。超时后重新捕获载波。 */
    if ((!tone_holding || (!tone_split && now - tone_lost_at < 1000u)) &&
        (!tail_muted || now - tail_muted_at < 400u))
        return;
    tone_holding = tone_match = squelch_open = tail_muted = false;
    update_receive_outputs();
    write_register(REG_RECEIVER, 0);
    write_register(REG_RECEIVER, 0xbff1);
}

void bk4829_squelch_poll(uint32_t now)
{
    /* 原厂遇到状态已置位但事件字为零时，延迟 180 ms 再取一次。
     * 用主循环时钟实现这段等待，使 LCD 和按键可继续运行。 */
    if (rx_sleeping || !squelch_enabled || now - last_irq_poll < (retry_irq ? 180u : 10u))
        return;
    last_irq_poll = now;
    uint16_t status = read_register(0x0c);
    if (status & 1u) bk4829_key_beep_stop();
    if (status == 0xffffu) {
        retry_irq = vox_voice = squelch_open = tone_match = tone_holding = tail_muted = false;
        signaling_service(now, false, scan_audio_state != BK_SCAN_OFF);
        update_receive_outputs();
        return;
    }
    if (!retry_irq) {
        if (!(status & 1u)) {
            service_tone_timers(now);
            signaling_service(now, bk4829_scan_rx_qualified(), scan_audio_state != BK_SCAN_OFF);
            update_receive_outputs();
            return;
        }
        write_register(0x02, 0);
    }
    uint16_t events = read_register(0x02);
    if (!retry_irq && !events) {
        retry_irq = true;
        return;
    }
    retry_irq = false;
    if (events == 0xffffu) {
        vox_voice = squelch_open = tone_match = tone_holding = tail_muted = false;
    } else {
        if (vox_enabled)
            vox_event(events, now);
        if (decoder != SIGNAL_OFF && (events & (1u << 11))) {
            uint16_t reg = read_register(0x0b);
            if (reg != 0xffffu)
                signaling_symbol((reg >> 8) & 15u, now);
        }
        bool previous = tone_match;
        if (tone_type == BK_TONE_CTCSS) {
            if (events & CTCSS_FOUND)
                tone_match = true;
            if (events & CTCSS_LOST)
                tone_match = false;
        } else if (tone_type) {
            if (events & DCS_FOUND) {
                /* 原厂 0x08008236 的子程序再次读取 REG0C 的高两位，1 表示符合当前码。 */
                tone_match = (read_register(0x0c) >> 14) == 1u;
            }
            if (events & DCS_LOST)
                tone_match = false;
        }
        if (tone_match)
            tone_holding = false;
        else if (previous && squelch_open && !tone_holding) {
            /* 同频原厂容忍 100 个 10 ms 节拍的失码，异频使用零节拍。 */
            tone_holding = true;
            tone_lost_at = now;
        }
        if (events & IRQ_OPEN)
            squelch_open = true;
        /* 0x08008172 先用 REG0C bit1 消去过期的关闭事件。两种事件
         * 同时保留时，原厂先处理开启，再处理关闭，最终为关闭。 */
        if ((events & IRQ_CLOSE) && !(status & 2u)) {
            if (squelch_open) signaling_carrier_closed();
            squelch_open = tone_match = tone_holding = tail_muted = false;
        }
        /* 原厂 CTCSS 使用独立的相位尾音事件。数字码及无亚音台采用 CTCSS
         * 检测事件。先关 PA6，在 40 个节拍结束前仍显示当前载波。 */
        uint16_t tail_event = tone_type == BK_TONE_CTCSS ? CTCSS_TAIL : CTCSS_FOUND;
        if (tail_armed && !tail_muted && audio_gate && squelch_open &&
            !monitor_override && (events & tail_event)) {
            tail_muted = true;
            tail_muted_at = now;
        }
        service_tone_timers(now);
    }
    signaling_service(now, bk4829_scan_rx_qualified(), scan_audio_state != BK_SCAN_OFF);
    update_receive_outputs();
}

bool bk4829_read_strength(uint8_t *strength)
{
    if (rx_sleeping || !tuned_hz) {
        return false;
    }
    /* REG67 的低 9 位为原始强度，右移一位后供频谱和分频段校准使用。 */
    uint16_t raw = read_register(REG_RSSI);
    if (raw == 0xffffu) {
        return false;
    }
    *strength = (uint8_t)((raw & 0x01ffu) >> 1);
    return true;
}

void bk4829_rx_off(void)
{
    if (present) {
        bk4829_squelch_stop();
        write_register(REG_RECEIVER, 0);
        tuned_hz = 0;
    }
}

void bk4829_gnss_power(bool on)
{
    bk4829_set_output(6, on); /* 模块使能使用 REG33 bit0。 */
}
