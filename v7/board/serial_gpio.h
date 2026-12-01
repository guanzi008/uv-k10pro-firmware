#ifndef V7_SERIAL_GPIO_H
#define V7_SERIAL_GPIO_H
#include <stdint.h>
#include <stdbool.h>

enum serial_pin { GNSS_TX_PA9, BLUETOOTH_RX_PB11 };
/* 保存/恢复实际借用的五个字段，其他引脚继续使用原来的 GPIO 配置。 */
void serial_gpio_set(enum serial_pin pin, uint8_t saved[5], bool enable);
#endif
