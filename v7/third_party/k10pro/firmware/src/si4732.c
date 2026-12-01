/* SPDX-License-Identifier: MIT
 * Independent Si4732 command driver; board evidence and primary references
 * are recorded in docs/pinmap.md. No patch or vendor implementation included. */
#include "k10/si4732.h"
#include "k10/board.h"
#include "k10/hal.h"
#include "k10/mmio.h"
#include <stddef.h>

static enum si4732_error last_error = SI4732_NOT_INITIALIZED;
static uint8_t last_status;

#if K10_ENABLE_SI4732

#define GPIO_MODER       0x00u
#define GPIO_OTYPER      0x04u
#define GPIO_OSPEEDR     0x08u
#define GPIO_PUPDR       0x0cu
#define GPIO_IDR         0x10u
#define GPIO_BSRR        0x18u
#define GPIO_BRR         0x28u
#define RCC_IOPENR       0x34u
#define SCL_MASK         (UINT32_C(1) << K10_SI4732_SCL_PIN)
#define SDA_MASK         (UINT32_C(1) << K10_SI4732_SDA_PIN)
#define BUS_MASK         (SCL_MASK | SDA_MASK)
#define BUS_MODE_MASK    ((UINT32_C(3) << (2u * K10_SI4732_SCL_PIN)) | \
                         (UINT32_C(3) << (2u * K10_SI4732_SDA_PIN)))
#define BUS_OUTPUT_MODE  ((UINT32_C(1) << (2u * K10_SI4732_SCL_PIN)) | \
                         (UINT32_C(1) << (2u * K10_SI4732_SDA_PIN)))
#define HALF_PERIOD_US   10u
#define CTS              UINT8_C(0x80)
#define COMMAND_ERR      UINT8_C(0x40)
#define STC              UINT8_C(0x01)
#define COMMAND_WAIT_MS  1000u

static bool bus_ready;
static bool powered_up;
static bool part_confirmed;
static bool am_active, patch_mode;

static bool fail(enum si4732_error error)
{
    last_error = error;
    return false;
}

/* With OTYPER set, a high output latch releases the line. These helpers
 * never drive a push-pull high against an acknowledging receiver. */
static void drive_low(uint32_t mask)
{
    mmio_write32(K10_GPIOB_BASE + GPIO_BRR, mask);
}

static void release_line(uint32_t mask)
{
    mmio_write32(K10_GPIOB_BASE + GPIO_BSRR, mask);
}

static bool line_high(uint32_t mask)
{
    return (mmio_read32(K10_GPIOB_BASE + GPIO_IDR) & mask) == mask;
}

static bool clock_high(void)
{
    release_line(SCL_MASK);
    uint32_t started = hal_millis();
    for (uint32_t attempts = 0; attempts < 2000u; ++attempts) {
        if (line_high(SCL_MASK))
            return true;
        if ((uint32_t)(hal_millis() - started) >= 2u)
            break;
        hal_delay_us(1u);
    }
    return fail(SI4732_TIMEOUT);
}

static bool start_condition(void)
{
    release_line(SDA_MASK);
    if (!clock_high())
        return false;
    hal_delay_us(HALF_PERIOD_US);
    if (!line_high(SDA_MASK))
        return fail(SI4732_BUS_STUCK);
    drive_low(SDA_MASK);
    hal_delay_us(HALF_PERIOD_US);
    drive_low(SCL_MASK);
    return true;
}

static bool stop_condition(void)
{
    drive_low(SCL_MASK);
    drive_low(SDA_MASK);
    hal_delay_us(HALF_PERIOD_US);
    if (!clock_high()) {
        release_line(BUS_MASK);
        return false;
    }
    hal_delay_us(HALF_PERIOD_US);
    release_line(SDA_MASK);
    hal_delay_us(HALF_PERIOD_US);
    if (!line_high(SDA_MASK))
        return fail(SI4732_BUS_STUCK);
    return true;
}

static bool write_byte(uint8_t value)
{
    for (uint8_t bit = 0; bit < 8u; ++bit) {
        if ((value & 0x80u) != 0u)
            release_line(SDA_MASK);
        else
            drive_low(SDA_MASK);
        hal_delay_us(HALF_PERIOD_US);
        if (!clock_high())
            return false;
        hal_delay_us(HALF_PERIOD_US);
        drive_low(SCL_MASK);
        value = (uint8_t)(value << 1);
    }
    release_line(SDA_MASK);
    hal_delay_us(HALF_PERIOD_US);
    if (!clock_high())
        return false;
    hal_delay_us(HALF_PERIOD_US);
    bool acknowledged = !line_high(SDA_MASK);
    drive_low(SCL_MASK);
    return acknowledged ? true : fail(SI4732_NACK);
}

static bool read_byte(uint8_t *value, bool last)
{
    uint8_t result = 0u;
    release_line(SDA_MASK);
    for (uint8_t bit = 0; bit < 8u; ++bit) {
        hal_delay_us(HALF_PERIOD_US);
        if (!clock_high())
            return false;
        hal_delay_us(HALF_PERIOD_US);
        result = (uint8_t)((uint8_t)(result << 1) |
                           (line_high(SDA_MASK) ? 1u : 0u));
        drive_low(SCL_MASK);
    }
    if (last)
        release_line(SDA_MASK); /* NACK ends the response. */
    else
        drive_low(SDA_MASK);
    hal_delay_us(HALF_PERIOD_US);
    if (!clock_high())
        return false;
    hal_delay_us(HALF_PERIOD_US);
    drive_low(SCL_MASK);
    release_line(SDA_MASK);
    *value = result;
    return true;
}

static bool finish_packet(bool ok)
{
    enum si4732_error cause = last_error;
    bool stopped = stop_condition();
    if (!ok)
        last_error = cause; /* Preserve the command/address NACK or timeout. */
    return ok && stopped;
}

static bool begin_packet(bool read)
{
    if (!bus_ready)
        return fail(SI4732_NOT_INITIALIZED);
    if (!start_condition()) {
        release_line(BUS_MASK);
        return false;
    }
    return write_byte((uint8_t)((K10_SI4732_ADDRESS << 1) | read)) || finish_packet(false);
}

static bool write_packet(const uint8_t *data, size_t length)
{
    if (!begin_packet(false))
        return false;
    bool ok = true;
    for (size_t i = 0; i < length && ok; ++i)
        ok = write_byte(data[i]);
    return finish_packet(ok);
}

static bool read_packet(uint8_t *data, size_t length)
{
    if (!begin_packet(true))
        return false;
    bool ok = true;
    for (size_t i = 0; i < length && ok; ++i)
        ok = read_byte(&data[i], i + 1u == length);
    return finish_packet(ok);
}

static bool wait_status(uint8_t mask)
{
    uint32_t started = hal_millis();
    for (uint32_t attempts = 0; attempts < COMMAND_WAIT_MS; ++attempts) {
        uint8_t status;
        if (!read_packet(&status, 1u))
            return false;
        last_status = status;
        if ((status & CTS) != 0u) {
            if ((status & COMMAND_ERR) != 0u)
                return fail(SI4732_COMMAND_ERROR);
            if ((status & mask) == mask)
                return true;
        }
        if ((uint32_t)(hal_millis() - started) >= COMMAND_WAIT_MS)
            break;
        /* Independent attempt limit also bounds a stalled SysTick. */
        hal_delay_us(1000u);
    }
    return fail(SI4732_TIMEOUT);
}

#define wait_cts() wait_status(CTS)

static bool send_command(const uint8_t *command, size_t length)
{
    return wait_cts() && write_packet(command, length) && wait_cts();
}

static bool read_response(uint8_t *response, size_t length)
{
    if (!read_packet(response, length))
        return false;
    last_status = response[0];
    if ((last_status & (CTS | COMMAND_ERR)) != CTS)
        return fail(SI4732_COMMAND_ERROR);
    return true;
}

bool si4732_get_revision(struct si4732_revision *revision)
{
    if (revision == NULL)
        return fail(SI4732_INVALID_ARGUMENT);
    if (!powered_up)
        return fail(SI4732_NOT_INITIALIZED);
    const uint8_t command = 0x10u;
    uint8_t response[9];
    if (!send_command(&command, 1u) || !read_response(response, sizeof response))
        return false;
    revision->part_number = response[1];
    revision->firmware_major = response[2];
    revision->firmware_minor = response[3];
    revision->patch_id = (uint16_t)((uint16_t)response[4] << 8) | response[5];
    revision->component_major = response[6];
    revision->component_minor = response[7];
    revision->chip_revision = response[8];
    part_confirmed = revision->part_number == 0x20u;
    if (!part_confirmed)
        return fail(SI4732_UNEXPECTED_PART);
    last_error = SI4732_OK;
    return true;
}

bool si4732_power_down(void)
{
    if (!powered_up)
        return true;
    const uint8_t down = 0x11u;
    /* 之前的命令可能留下 ERR。POWER_DOWN 允许结束失败的补丁会话。 */
    if (!write_packet(&down, 1u) || !wait_cts())
        return false;
    powered_up = am_active = patch_mode = false;
    return true;
}

bool si4732_init(void)
{
    if (am_active && !si4732_power_down())
        return false;
    if (powered_up) {
        struct si4732_revision revision;
        return si4732_get_revision(&revision);
    }
    bus_ready = false;
    part_confirmed = false;
    last_status = 0u;
    mmio_modify32(K10_RCC_BASE + RCC_IOPENR, 0u, UINT32_C(2));
    (void)mmio_read32(K10_RCC_BASE + RCC_IOPENR);
    /* Configure open drain before switching to output, with both latches high.
     * Internal pulls supplement board pull-ups; no unknown GPIO is changed. */
    mmio_modify32(K10_GPIOB_BASE + GPIO_OTYPER, 0u, BUS_MASK);
    release_line(BUS_MASK);
    mmio_modify32(K10_GPIOB_BASE + GPIO_PUPDR, BUS_MODE_MASK, BUS_OUTPUT_MODE);
    mmio_modify32(K10_GPIOB_BASE + GPIO_OSPEEDR, BUS_MODE_MASK, 0u);
    mmio_modify32(K10_GPIOB_BASE + GPIO_MODER, BUS_MODE_MASK, BUS_OUTPUT_MODE);
    hal_delay_us(HALF_PERIOD_US);
    if (!line_high(BUS_MASK))
        return fail(SI4732_BUS_STUCK);
    bus_ready = true;
    /* Observed three-byte POWER_UP: crystal oscillator, FM, analog outputs.
     * Hardware reset/power sequencing is unresolved and intentionally absent. */
    const uint8_t power_up[] = {0x01u, 0x10u, 0x05u};
    if (!write_packet(power_up, sizeof power_up) || !wait_cts())
        return false;
    /* 按 AN332，启用 XOSCEN 后须等待至少 500 ms 让晶振稳定，随后才可首次调谐。 */
    for (uint16_t i = 0; i < 500u; ++i)
        hal_delay_us(1000u);
    powered_up = true;
    struct si4732_revision revision;
    return si4732_get_revision(&revision);
}

static bool wait_for_frequency(uint8_t status_command, uint16_t frequency)
{
    const uint8_t tune_status[] = {status_command, 0x01u}; /* acknowledge STC */
    uint8_t response[8];
    /* AN332 的状态字同时报告 CTS 与 STC，无需重复发 GET_INT_STATUS。 */
    if (!wait_status(CTS | STC) || !send_command(tune_status, sizeof tune_status) ||
        !read_response(response, sizeof response))
        return false;
    uint16_t actual = (uint16_t)((uint16_t)response[2] << 8) | response[3];
    if (actual != frequency)
        return fail(SI4732_TUNE_MISMATCH);
    last_error = SI4732_OK;
    return true;
}

static bool fm_tune(uint16_t frequency_10khz, bool fast)
{
    if (!part_confirmed || !powered_up || am_active)
        return fail(SI4732_NOT_INITIALIZED);
    if (frequency_10khz < 6400u || frequency_10khz > 10800u)
        return fail(SI4732_INVALID_ARGUMENT);
    const uint8_t tune[] = {
        0x20u, fast ? 1u : 0u, (uint8_t)(frequency_10khz >> 8),
        (uint8_t)frequency_10khz, 0x00u
    };
    if (!send_command(tune, sizeof tune))
        return false;
    return wait_for_frequency(0x22u, frequency_10khz);
}

bool si4732_fm_tune(uint16_t frequency_10khz) { return fm_tune(frequency_10khz, false); }
bool si4732_fm_listen_tune(uint16_t frequency_10khz) { return fm_tune(frequency_10khz, true); }

static bool set_property(uint16_t id, uint16_t value)
{
    const uint8_t request[] = {0x12, 0, id >> 8, (uint8_t)id, value >> 8, (uint8_t)value};
    return send_command(request, sizeof request);
}

bool si4732_fm_seek(uint16_t low, uint16_t high, uint16_t step, bool upward)
{
    /* 0x080117EC 与 0x0801A478：FM 步进、下限、上限、无回绕的搜台。 */
    const uint8_t command[] = {0x21u, upward ? 8u : 0u};
    return set_property(0x1402, step) && set_property(0x1400, low) &&
           set_property(0x1401, high) && send_command(command, sizeof command);
}

bool si4732_fm_seek_cancel(void)
{
    const uint8_t command[] = {0x22, 3}; /* CANCEL | INTACK */
    return send_command(command, sizeof command);
}

int si4732_fm_seek_poll(uint16_t *frequency)
{
    uint8_t status, response[8];
    if (!read_packet(&status, 1) || (status & COMMAND_ERR))
        return -1;
    if (!(status & STC))
        return 0;
    const uint8_t command[] = {0x22, 1}; /* INTACK */
    if (!send_command(command, sizeof command) || !read_response(response, sizeof response))
        return -1;
    *frequency = (uint16_t)(response[2] << 8) | response[3];
    return 1 + (response[1] & 1u);
}

bool si4732_fm_setup(uint16_t reference_hz)
{
    if (!part_confirmed || !powered_up || am_active)
        return fail(SI4732_NOT_INITIALIZED);
    /* 中文版 0x0801A398 的 FM 音量、RDS 属性与 REFCLK，按原厂顺序写入。 */
    return set_property(0x4000, 63) && set_property(0x1500, 1) &&
           set_property(0x1501, 12) && set_property(0x1502, 0xaa01) &&
           set_property(0x0201, reference_hz);
}

bool si4732_start_am(bool patched)
{
    if (!part_confirmed)
        return fail(SI4732_NOT_INITIALIZED);
    if (!si4732_power_down())
        return false;
    const uint8_t up[] = {0x01, patched ? 0x31u : 0x11u, 0x05};
    if (!write_packet(up, sizeof up))
        return false;
    powered_up = am_active = true;
    patch_mode = patched;
    if (!wait_cts())
        return false;
    /* 0x0801A398 与 0x0801A74C 启动晶振后分别等 500/550 ms。 */
    for (unsigned i = 0; i < (patched ? 550u : 500u); ++i)
        hal_delay_us(1000u);
    return true;
}

bool si4732_patch_line(const uint8_t data[8])
{
    if (!patch_mode || !data || (data[0] != 0x15 && data[0] != 0x16))
        return fail(SI4732_INVALID_ARGUMENT);
    return send_command(data, 8u);
}

bool si4732_am_filter(void)
{
    return am_active && set_property(0x3302, 0) && set_property(0x3103, 0x7800);
}

bool si4732_am_setup(bool ssb, uint16_t reference_hz)
{
    if (!am_active || ssb != patch_mode)
        return fail(SI4732_NOT_INITIALIZED);
    /* 原厂 0x0801A782 得到 0x9012，另从音量、软静音和 AVC 属性恢复音频。 */
    if (ssb && !set_property(0x0101, 0x9012))
        return false;
    const uint8_t agc[] = {0x48, 1, 0};
    return set_property(0x4000, 63) &&
           (ssb || (send_command(agc, sizeof agc) && si4732_am_filter())) &&
           set_property(0x0201, reference_hz);
}

bool si4732_am_tune(enum si4732_demod mode, uint16_t khz)
{
    if (!am_active || (mode != SI4732_AM) != patch_mode)
        return fail(SI4732_NOT_INITIALIZED);
    if (mode < SI4732_AM || mode > SI4732_USB || khz < 150u || khz > 30000u)
        return fail(SI4732_INVALID_ARGUMENT);
    /* 原厂 0x0801A548 的低/高边带位和 1800 kHz 分界；AM 使用自动调谐电容。
     * 标准 AM 命令发送完整的两个 ANTCAP 字节，再核对 STC 和实际频率。 */
    uint8_t band = mode == SI4732_AM ? 1u : mode == SI4732_LSB ? 0x40u : 0x80u;
    const uint8_t tune[] = {0x40, band, khz >> 8, (uint8_t)khz, 0,
                            (patch_mode && khz >= 1800u) ? 1u : 0u};
    return send_command(tune, sizeof tune) && wait_for_frequency(0x42u, khz);
}

bool si4732_bfo(int16_t hz)
{
    return patch_mode && set_property(0x0100u, (uint16_t)hz);
}

bool si4732_fm_rssi(uint8_t *dbuv)
{
    if (!part_confirmed || !powered_up || am_active || !dbuv)
        return fail(SI4732_NOT_INITIALIZED);
    /* 按 AN332 读取 FM_RSQ_STATUS，INTACK=0 保留中断状态，RESP4 给出 RSSI。 */
    const uint8_t command[] = {0x23u, 0x00u};
    uint8_t response[8];
    if (!send_command(command, sizeof command) || !read_response(response, sizeof response))
        return false;
    *dbuv = response[4];
    last_error = SI4732_OK;
    return true;
}

#else

bool si4732_init(void)
{
    last_error = SI4732_DISABLED;
    return false;
}

bool si4732_get_revision(struct si4732_revision *revision)
{
    (void)revision;
    last_error = SI4732_DISABLED;
    return false;
}

bool si4732_fm_tune(uint16_t frequency_10khz)
{
    (void)frequency_10khz;
    last_error = SI4732_DISABLED;
    return false;
}

bool si4732_fm_rssi(uint8_t *dbuv)
{
    (void)dbuv;
    last_error = SI4732_DISABLED;
    return false;
}

bool si4732_power_down(void) { return true; }
bool si4732_start_am(bool patched) { (void)patched; return false; }
bool si4732_fm_setup(uint16_t reference_hz) { (void)reference_hz; return false; }
bool si4732_fm_listen_tune(uint16_t frequency) { (void)frequency; return false; }
bool si4732_patch_line(const uint8_t data[8]) { (void)data; return false; }
bool si4732_am_filter(void) { return false; }
bool si4732_am_setup(bool ssb, uint16_t reference_hz) { (void)ssb; (void)reference_hz; return false; }
bool si4732_am_tune(enum si4732_demod mode, uint16_t khz) { (void)mode; (void)khz; return false; }
bool si4732_bfo(int16_t hz) { (void)hz; return false; }

#endif

enum si4732_error si4732_last_error(void)
{
    return last_error;
}

uint8_t si4732_last_status(void)
{
    return last_status;
}
