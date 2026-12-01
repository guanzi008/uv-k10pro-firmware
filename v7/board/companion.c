#include "aprs.h"
#include "cps_bluetooth.h"
#include <string.h>

/* 原厂模块状态 0x320 上报版本 16 B；另加终止符，避免版本占满时读到相邻状态。 */
static char module_version[17];
void cps_bt_report_version(const uint8_t version[16])
{
    /* 正常版本为 ASCII。未终止的 16 个字符有效，异常高位不送入双字节字库。 */
    unsigned n = 0;
    while (n < 16 && version[n] >= 32 && version[n] <= 126)
        ++n;
    memcpy(module_version,version,n);
    module_version[n] = 0;
}
const char *cps_bt_version(void)
{
    return module_version;
}

bool aprs_valid_coordinate(uint32_t x, unsigned max_degrees)
{
    return x <= max_degrees * 1000000u && x / 10000u % 100u < 60u;
}

/* 手机/PC 的定位跟随已校验的 CPS 握手进入 RAM。无定位的后续握手保留前次值。 */
static struct aprs_position companion;
void aprs_companion_position(const uint8_t b[28])
{
    struct aprs_position fix = {.ns = b[13], .ew = b[14]};
    if (b[12] != 1 || (fix.ns != 'N' && fix.ns != 'S') || (fix.ew != 'E' && fix.ew != 'W'))
        return;
    memcpy(&fix.latitude, b + 16, 4);
    memcpy(&fix.longitude, b + 20, 4);
    memcpy(&fix.altitude_m, b + 24, 4);
    if (aprs_valid_coordinate(fix.latitude, 90) && aprs_valid_coordinate(fix.longitude, 180) && fix.altitude_m <= 300000)
        companion = fix;
}

bool aprs_get_companion_position(struct aprs_position *position)
{
    if (!companion.ns)
        return false;
    *position = companion;
    return true;
}
