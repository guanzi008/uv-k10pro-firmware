#include "memory_menu.h"
#include "channels.h"
#include "channel_display.h"
#include "settings.h"
#include "k10/frontpanel.h"

enum page { INACTIVE, CHOOSE, NUMBER, CONFIRM, RESULT };
static enum page page;
static bool deleting, success, direct;
static unsigned digits;
static uint16_t destination;

static void begin_number(bool erase)
{
    deleting = erase;
    destination = digits = 0;
    page = NUMBER;
}

void memory_menu_open(enum memory_action action)
{
    direct = action != MEMORY_CHOOSE;
    if (direct)
        begin_number(action == MEMORY_DELETE);
    else
        page = CHOOSE;
}

void memory_menu_close(void)
{
    page = INACTIVE;
}

bool memory_menu_active(void)
{
    return page != INACTIVE;
}

uint16_t memory_menu_key(uint8_t key, unsigned side, uint16_t index, const struct channel *channel)
{
    if (key == 18) {
        memory_menu_close();
    } else if (page == CHOOSE && (key == 1 || key == 2)) {
        begin_number(key == 2);
    } else if (page == NUMBER && key <= 9) {
        destination = (uint16_t)(destination * 10u + key);
        if (++digits == 3u) {
            if (destination)
                page = CONFIRM;
            else
                digits = 0;
        }
    } else if (page == CONFIRM && key == 17) {
        uint32_t before = settings_write_generation();
        success = deleting ? settings_delete_memory(destination - 1u) :
                  settings_save_memory(side, index, channel, destination - 1u);
        page = RESULT;
        if (success && before != settings_write_generation())
            return destination - 1u;
    } else if (page == RESULT && key == 17) {
        page = direct ? INACTIVE : CHOOSE;
    }
    return UINT16_MAX;
}

static void fill_number(char number[7])
{
    if (digits)
        decimal_bytes((uint8_t *)number + 3, destination, digits);
}

/* 原厂分类及动作名已画在第 0、2 页。其余两行随当前语言显示。 */
void memory_menu_draw_action(uint8_t *fb, bool english)
{
    char number[] = "CH-___";
    fill_number(number);
    const char *message = number;
    const char *hint = english ? "Enter 001-999" : "输入 001-999";
    if (page == CONFIRM)
        hint = english ? "MENU confirm" : "MENU确认 EXIT取消";
    if (page == RESULT) {
        hint = english ? "MENU back" : "MENU返回";
        message = success ? (english ? "Done" : "已完成") : (english ? "Write failed" : "写入失败");
    }
    display_channel_name(fb, 4, (const uint8_t *)message, 0);
    display_channel_name(fb, 6, (const uint8_t *)hint, 0);
}

void memory_menu_draw(uint8_t *fb)
{
    const char *action = deleting ? "DELETE CHANNEL" : "SAVE CHANNEL";
    frontpanel_draw_text(fb, 0, "MEMORY MANAGEMENT", true);
    if (page == CHOOSE) {
        frontpanel_draw_text(fb, 2, "1 SAVE CHANNEL", false);
        frontpanel_draw_text(fb, 4, "2 DELETE CHANNEL", false);
    } else if (page == RESULT) {
        frontpanel_draw_text(fb, 2, success ? (deleting ? "CHANNEL DELETED" : "CHANNEL SAVED") : "WRITE FAILED", false);
        frontpanel_draw_text(fb, 5, "MENU BACK", false);
    } else {
        char number[] = "CH-___";
        fill_number(number);
        frontpanel_draw_text(fb, 2, action, false);
        frontpanel_draw_text(fb, 3, number, false);
        frontpanel_draw_text(fb, 5, page == CONFIRM ? "MENU CONFIRM" : "ENTER 001-999", false);
    }
    frontpanel_draw_text(fb, 7, "EXIT CANCEL / CLOSE", false);
}
