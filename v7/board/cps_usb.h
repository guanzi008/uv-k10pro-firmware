#ifndef V7_CPS_USB_H
#define V7_CPS_USB_H
#include <stdbool.h>
#include <stdint.h>

/* 工作区由接收工具联合体独占提供，至少四字节对齐。所有访问都在主循环中。 */
bool cps_usb_open(uint8_t workspace[512]);
void cps_usb_close(void);
void cps_usb_poll(void);
bool cps_usb_configured(void);
/* 原厂蓝牙状态字：1 已供电，2 模块就绪，3 已连接；0 表示本页使用 USB。 */
enum cps_bluetooth_state { CPS_BT_OFF, CPS_BT_WAIT, CPS_BT_READY, CPS_BT_LINKED };
bool cps_usb_select_bluetooth(bool bluetooth);
enum cps_bluetooth_state cps_usb_bluetooth_state(void);
/* 跨 USB 总线复位保留，退出前采样，关闭后返回 false。 */
bool cps_usb_modified(void);
bool cps_usb_settings_modified(void);
#endif
