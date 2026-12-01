#ifndef V7_CPS_BLUETOOTH_H
#define V7_CPS_BLUETOOTH_H
#include "cps_usb.h"

/* 工作区的末尾保存跨 USB/蓝牙切换的页面状态。 */
enum { CPS_TRANSPORT_BYTES = 500 };
bool cps_bt_available(void);
void cps_bt_start(void *workspace);
void cps_bt_stop(void *workspace);
void cps_bt_poll(void *workspace);
enum cps_bluetooth_state cps_bt_state(void *workspace);
struct cps_stream;
bool cps_bt_observer(const struct cps_stream *stream);
void cps_bt_background_power(bool on);
void cps_bt_background_suspend(bool suspended);
void cps_bt_background_poll(void);
void cps_bt_report_version(const uint8_t version[16]);
const char *cps_bt_version(void);
#endif
