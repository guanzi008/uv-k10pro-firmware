#include "key_lock.h"
#include "settings.h"
#include "k10/keypad.h"
#include "k10/spi_nor.h"

static bool locked, automatic;
static uint8_t remaining;

static bool read_switch(uint32_t address)
{
    uint8_t value;
    return spi_nor_read(address, &value, 1u) && value == 1u;
}

void key_lock_init(void)
{
    locked = read_switch(0x13004u);
    automatic = read_switch(0x13016u);
    key_lock_activity();
}

bool key_lock_active(void)
{
    return locked;
}

void key_lock_activity(void)
{
    remaining = automatic ? 30u : 0u;
}

void key_lock_half_second(bool idle)
{
    /* 原厂在半秒服务中只消耗已挂起的一拍。自动上锁发生在 RAM；
     * 手动长按锁键才标记设置，由矩阵松开事件提交。 */
    if (idle && remaining && --remaining == 0u)
        locked = true;
}

bool key_lock_accept(uint8_t key, uint8_t events)
{
    if (key == 15u && (events & KEYPAD_HELD)) {
        locked = !locked;
        settings_key_lock(locked);
        return false;
    }
    return !locked || key == KEYPAD_PTT || (key >= 23u && key <= 25u);
}
