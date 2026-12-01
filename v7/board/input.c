#include "receive_board.h"
#include "serial_gpio.h"

#include "k10/board.h"
#include "k10/hal.h"
#include "k10/mmio.h"

#define RCC_CR (K10_RCC_BASE + 0x00u)
#define RCC_CFGR (K10_RCC_BASE + 0x08u)
#define RCC_AHBENR (K10_RCC_BASE + 0x38u)
#define RCC_APBENR2 (K10_RCC_BASE + 0x40u)
#define RCC_IOPENR (K10_RCC_BASE + 0x34u)
#define SYSCFG_CFGR3 0x40010008u
#define USART1 0x40013800u
#define USART_SR (USART1 + 0x00u)
#define USART_DR (USART1 + 0x04u)
#define USART_BRR (USART1 + 0x08u)
#define USART_CR1 (USART1 + 0x0cu)
#define USART_CR2 (USART1 + 0x10u)
#define USART_CR3 (USART1 + 0x14u)
#define NVIC_ISER 0xe000e100u
#define NVIC_ICER 0xe000e180u
#define NVIC_ICPR 0xe000e280u

#define USART_IRQ_BIT (1u << 27)
#define USART_RXNE (1u << 5)
#define USART_ERRORS 0x0fu
#define USART_TC (1u << 6)
#define USART_TE (1u << 3)
/* 8 位游标自然回绕。255 个可用字节可容纳连续的多条合法 NMEA 语句。 */
#define GNSS_QUEUE 256u

#define TIM15 0x40014000u
#define TIM_CR1 (TIM15 + 0x00u)
#define TIM_CR2 (TIM15 + 0x04u)
#define TIM_EGR (TIM15 + 0x14u)
#define TIM_PSC (TIM15 + 0x28u)
#define TIM_ARR (TIM15 + 0x2cu)
#define ADC1 0x40012400u
#define ADC_SR (ADC1 + 0x00u)
#define ADC_CR1 (ADC1 + 0x04u)
#define ADC_CR2 (ADC1 + 0x08u)
#define ADC_SMPR2 (ADC1 + 0x10u)
#define ADC_SQR1 (ADC1 + 0x30u)
#define ADC_SQR3 (ADC1 + 0x38u)
#define ADC_DR (ADC1 + 0x50u)
#define ADC_START_CAL (1u << 2)
#define DMA1 0x40020000u
#define DMA_ISR (DMA1 + 0x00u)
#define DMA_IFCR (DMA1 + 0x04u)
#define DMA_CCR1 (DMA1 + 0x08u)
#define DMA_CNDTR1 (DMA1 + 0x0cu)
#define DMA_CPAR1 (DMA1 + 0x10u)
#define DMA_CMAR1 (DMA1 + 0x14u)
#define DMA_TRANSFER_ERROR (1u << 3)
#define DMA_HALF (1u << 2)
#define DMA_FULL (1u << 1)

#if K10_HAS_GNSS
static volatile uint8_t gnss_rd, gnss_wr;
static volatile uint8_t queue[GNSS_QUEUE];
static uint32_t baud_at;
static uint8_t baud_index;
static bool uart_on, baud_found;
/* 原厂 0x0801984C 在第一次 GSV 后选定模块输出；原厂字符串含 CR/LF。 */
static const char gnss_output_config[] = "$PCAS03,1,1,1,0,1,1,1,1*03\r\n";
static uint8_t config_pos, pa9_saved[5];
static bool configuring;
#endif

#if K10_HAS_ADC
static volatile uint16_t adc_samples[2 * RX_PCM_BLOCK];
static bool adc_on, adc_second;
static int32_t adc_mean_q8;
#endif

#if K10_HAS_GNSS || K10_HAS_ADC
static uint32_t apb_clock(void)
{
    uint32_t ppre = (mmio_read32(RCC_CFGR) >> 12) & 7u;
    return hal_clock_hz() >> (ppre >= 4 ? ppre - 3u : 0);
}
#endif

#if K10_HAS_GNSS
static void gnss_baud(unsigned baud)
{
    mmio_write32(NVIC_ICER, USART_IRQ_BIT);
    mmio_write32(USART_CR1, 0);
    gnss_rd = 0;
    gnss_wr = 0;
    mmio_write32(USART_BRR, (apb_clock() + baud / 2u) / baud);
    (void)mmio_read32(USART_SR);
    (void)mmio_read32(USART_DR);
    mmio_write32(NVIC_ICPR, USART_IRQ_BIT);
    /* 探测波特率时只开 RX。收到有效 GSV 后才需要 PA9 输出。 */
    mmio_write32(USART_CR1, (1u << 13) | (1u << 5) | (1u << 2));
    mmio_write32(NVIC_ISER, USART_IRQ_BIT);
}

bool gnss_uart_start(uint32_t now)
{
    if (uart_on) {
        return true;
    }
    if (!hal_clock_known() || apb_clock() < 115200u * 16u || !bk4829_probe()) {
        return false;
    }
    mmio_modify32(RCC_IOPENR, 0, 1u);
    mmio_modify32(RCC_APBENR2, 0, 1u << 14);
    (void)mmio_read32(RCC_APBENR2);
    mmio_modify32(K10_GPIOA_BASE + 0x24u, 15u << 8, 1u << 8); /* PA10 复用为 USART1 的 RX。 */
    mmio_modify32(K10_GPIOA_BASE + 0x00u, 3u << 20, 2u << 20);
    mmio_write32(USART_CR2, 0);
    mmio_write32(USART_CR3, 0);
    baud_index = 0;
    baud_found = false;
    config_pos = 0;
    configuring = false;
    baud_at = now;
    gnss_baud(9600);
    bk4829_gnss_power(true);
    uart_on = true;
    return true;
}

static void end_config(void)
{
    if (!configuring)
        return;
    mmio_modify32(USART_CR1, USART_TE, 0);
    serial_gpio_set(GNSS_TX_PA9,pa9_saved,false);
    configuring = false;
}

static void poll_config(void)
{
    if (!configuring) {
        if (config_pos == sizeof gnss_output_config - 1u)
            return;
        serial_gpio_set(GNSS_TX_PA9,pa9_saved,true);
        mmio_modify32(USART_CR1, 0, USART_TE);
        configuring = true;
    }
    /* TC 同原厂 0x0801AF84。忙时返回主循环，允许 PTT 中途退出。 */
    if (mmio_read32(USART_SR) & USART_TC) {
        if (config_pos < sizeof gnss_output_config - 1u)
            mmio_write32(USART_DR, (uint8_t)gnss_output_config[config_pos++]);
        else
            end_config();
    }
}

void gnss_uart_stop(void)
{
    if (uart_on) {
        end_config();
        mmio_write32(NVIC_ICER, USART_IRQ_BIT);
        mmio_write32(USART_CR1, 0);
        mmio_write32(NVIC_ICPR, USART_IRQ_BIT);
        bk4829_gnss_power(false);
        uart_on = false;
    }
}

/* 中断只入队。完整 NMEA 语句在主循环解析，避免阻塞后续字节。 */
void USART1_IRQHandler(void)
{
    uint32_t sr = mmio_read32(USART_SR);
    if (sr & (USART_RXNE | USART_ERRORS)) {
        uint8_t data = (uint8_t)mmio_read32(USART_DR);
        uint8_t next = (uint8_t)((gnss_wr + 1u) & (GNSS_QUEUE - 1u));
        if (next != gnss_rd && (sr & USART_RXNE) && !(sr & USART_ERRORS)) {
            queue[gnss_wr] = data;
            gnss_wr = next;
        }
    }
}

void gnss_uart_poll(struct gnss_receiver *receiver, uint32_t now)
{
    if (!uart_on) {
        return;
    }
    for (unsigned i = 0; i < GNSS_QUEUE && gnss_rd != gnss_wr; ++i) {
        char data = (char)queue[gnss_rd];
        gnss_rd = (uint8_t)((gnss_rd + 1u) & (GNSS_QUEUE - 1u));
        if (gnss_feed(receiver, data, now)) {
            baud_found = true;
        }
    }
    if (receiver->gsv_seen)
        poll_config();
    /* 识别到一条校验通过的语句就锁定波特率。换档时丢弃半条语句。 */
    static const uint32_t baud[] = {9600, 38400, 115200};
    if (!baud_found && now - baud_at >= 3000u) {
        baud_index = (uint8_t)((baud_index + 1u) % (sizeof(baud) / sizeof(*baud)));
        receiver->length = 0;
        baud_at = now;
        gnss_baud(baud[baud_index]);
    }
}
#endif

#if K10_HAS_ADC
/* 对照中文 8.01.49 的 0x08017B6C，PB1 的 ADC_IN9 由 TIM15 触发。
 * 这里按当前时钟设置 8 kHz，DMA 每收满 96 点给主循环一个 12 ms 音频块。 */
bool rx_adc_start(void)
{
    enum { sample_rate_hz = 8000 };
    uint32_t pclk = apb_clock();
    uint32_t timer_hz = pclk == hal_clock_hz() ? pclk : pclk * 2u;
    uint32_t clocks_per_sample = (timer_hz + sample_rate_hz / 2u) / sample_rate_hz;
    if (!hal_clock_known() || clocks_per_sample < 256 || clocks_per_sample > 65536u) {
        return false;
    }
    mmio_modify32(RCC_IOPENR, 0, 1u << 1);
    mmio_modify32(RCC_AHBENR, 0, 1u);
    mmio_modify32(RCC_APBENR2, 0, (1u << 16) | (1u << 9) | 1u);
    (void)mmio_read32(RCC_APBENR2);
    mmio_modify32(K10_GPIOB_BASE + 0x0cu, 3u << 2, 0);
    mmio_modify32(K10_GPIOB_BASE, 3u << 2, 3u << 2); /* PB1 切换为 ADC_IN9 模拟输入。 */

    mmio_write32(TIM_CR1, 0);
    mmio_write32(TIM_CR2, 0);
    mmio_write32(TIM_PSC, 0);
    mmio_write32(TIM_ARR, clocks_per_sample - 1u);
    mmio_write32(TIM_EGR, 1); /* 先装载 ARR/PSC，再允许触发 ADC。 */
    mmio_write32(TIM_CR2, 2u << 4); /* 使用更新事件作为 TRGO。 */
    mmio_modify32(RCC_CR, 3u << 21, 1u << 21);
    mmio_write32(ADC_CR1, 0);
    mmio_write32(ADC_CR2, 0);
    mmio_write32(ADC_SR, 0);
    mmio_write32(ADC_SQR1, 0);
    mmio_write32(ADC_SQR3, 9); /* 常规序列第一个通道。 */
    mmio_modify32(ADC_SMPR2, 7u << 27, 5u << 27);
    mmio_write32(ADC_CR2, ADC_START_CAL);
    for (unsigned attempt = 0; mmio_read32(ADC_CR2) & ADC_START_CAL; ++attempt) {
        if (attempt == 1000) {
            return false;
        }
        hal_delay_us(2);
    }

    mmio_modify32(SYSCFG_CFGR3, 0x3fu, 0); /* 将 ADC 请求分配给 DMA1 通道 1。 */
    mmio_write32(DMA_CCR1, 0);
    mmio_write32(DMA_IFCR, 0x0fu);
    mmio_write32(DMA_CPAR1, ADC_DR);
    mmio_write32(DMA_CMAR1, (uint32_t)(uintptr_t)adc_samples);
    mmio_write32(DMA_CNDTR1, 2 * RX_PCM_BLOCK);
    /* DMA 高优先级，外设和内存均为 16 位，内存递增并循环写入两个半区。 */
    mmio_write32(DMA_CCR1, (2u << 12) | (1u << 10) | (1u << 8) | (1u << 7) | (1u << 5) | 1u);
    mmio_write32(ADC_CR2, (1u << 20) | (5u << 17) | (1u << 8) | 1u);
    hal_delay_us(20);
    adc_mean_q8 = -1;
    adc_second = false;
    adc_on = true;
    mmio_write32(TIM_CR1, 1);
    return true;
}

void rx_adc_stop(void)
{
    if (adc_on) {
        mmio_write32(TIM_CR1, 0);
        mmio_write32(ADC_CR2, 0);
        mmio_write32(DMA_CCR1, 0);
        mmio_write32(DMA_IFCR, 0x0fu);
        adc_on = false;
    }
}

int rx_adc_take(int16_t pcm[RX_PCM_BLOCK])
{
    if (!adc_on) {
        return 0;
    }
    uint32_t flags = mmio_read32(DMA_ISR);
    uint32_t next = adc_second ? DMA_FULL : DMA_HALF;
    uint32_t opposite = adc_second ? DMA_HALF : DMA_FULL;
    if (flags & (opposite | DMA_TRANSFER_ERROR)) {
        rx_adc_stop();
        return -1;
    }
    if (!(flags & next)) {
        return 0;
    }
    mmio_write32(DMA_IFCR, next);
    unsigned bank = adc_second ? RX_PCM_BLOCK : 0;
    for (unsigned i = 0; i < RX_PCM_BLOCK; ++i) {
        int32_t sample = adc_samples[bank + i] & 0x0fffu;
        if (adc_mean_q8 < 0) {
            adc_mean_q8 = sample << 8;
        }
        int32_t centered = (sample << 8) - adc_mean_q8;
        adc_mean_q8 += centered >> 9;
        int32_t scaled = centered >> 4;
        pcm[i] = (int16_t)(scaled > INT16_MAX ? INT16_MAX : scaled < INT16_MIN ? INT16_MIN : scaled);
    }
    /* 拷贝期间 DMA 也在运行。另一半已满说明本次取数可能跨越覆盖边界。 */
    if (mmio_read32(DMA_ISR) & (opposite | DMA_TRANSFER_ERROR)) {
        rx_adc_stop();
        return -1;
    }
    adc_second = !adc_second;
    return 1;
}
#endif
