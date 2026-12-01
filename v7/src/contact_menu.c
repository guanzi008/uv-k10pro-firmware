#include "contact_menu.h"
#include "channel_display.h"
#include "cps_settings.h"
#include "settings.h"
#include "k10/nor_settings.h"
#include <string.h>

enum { SELECT_SLOT, EDIT_NAME, EDIT_NUMBER, CONFIRM_RECORD };
static uint8_t selected_slot[2];

static uint32_t record_address(const struct contact_editor *e)
{
    return K10_SETTINGS_CONTACTS + (e->five ? 0x800u : 0u) + 24u*(e->slot-1u);
}

static const char *alphabet(const struct contact_editor *e)
{
    return e->five ? "0123456789ABCDE" : "0123456789ABCD*#";
}

static bool load_contact(struct contact_editor *e)
{
    uint8_t record[24];
    if (!settings_read_public(record_address(e),record,sizeof record))
        return false;
    /* 0x08006F6E 取 24 B。原厂面板使用名称的前 8 B、号码的前 3 B。 */
    name_editor_open(&e->name,record,8,8);
    e->length = 0;
    while (e->length < 3 && record[16+e->length] && strchr(alphabet(e),record[16+e->length])) {
        e->number[e->length] = (char)record[16+e->length];
        ++e->length;
    }
    e->number[e->length] = 0;
    e->number_changed = false;
    return true;
}

static void slot_text(char text[3], unsigned n)
{
    unsigned i = 0;
    if (n >= 10) text[i++] = '1';
    text[i++] = (char)('0' + n%10);
    text[i] = 0;
}

static bool save_contact(struct contact_editor *e)
{
    uint8_t record[24];
    uint32_t address = record_address(e);
    if (e->action == CONTACT_DELETE)
        memset(record,0xff,sizeof record);
    else {
        if (!e->name.changed && !e->number_changed) return e->length != 0;
        if (!e->length || !settings_recover_committed() || !settings_read_public(address,record,sizeof record))
            return false;
        /* CPS 会将未用槽填零。首次从面板建联时，与原厂写入器一样用 FF 填充其余字节。 */
        unsigned i = 0;
        while (i < sizeof record && (record[i] == 0 || record[i] == 0xff)) ++i;
        if (i == sizeof record) memset(record,0xff,sizeof record);
        /* 重读后只覆盖改过的字段，同一槽内 PC 方较长的原字段在只改另一项时仍保留。 */
        if (e->name.changed || !e->name.length) {
            memset(record,0,9);
            if (e->name.length)
                memcpy(record,e->name.text,e->name.length);
            else {
                memcpy(record,"No.",3);
                slot_text((char *)record+3,e->slot-1u);
            }
        }
        if (e->number_changed) {
            memset(record+16,0,4);
            memcpy(record+16,e->number,e->length);
        }
    }
    return settings_import_public(address,record,sizeof record);
}

void contact_open(struct contact_editor *e, bool five, enum contact_action action)
{
    uint8_t slot = selected_slot[five];
    *e = (struct contact_editor){.slot=action == CONTACT_CHOOSE && slot ? slot : 1u,.five=five,.action=action};
}

enum contact_result contact_key(struct contact_editor *e, uint8_t key, uint32_t now)
{
    e->failed = false;
    if (key == 18) return CONTACT_BACK;
    if (e->phase == SELECT_SLOT) {
        if (key <= 9) {
            unsigned next = e->typed ? 10u*e->slot+key : key;
            if (next <= 16) {
                e->slot = next;
                e->typed = 1;
            }
        } else if (key == 12 || key == 13) {
            if (key == 12) e->slot = e->slot%16u+1u;
            else e->slot = e->slot <= 1 ? 16 : e->slot-1u;
            e->typed = 0;
        } else if (key == 17) {
            if (!e->slot || !load_contact(e))
                e->failed = true;
            else {
                e->phase = e->action == CONTACT_EDIT ? EDIT_NAME : CONFIRM_RECORD;
                e->typed = 0;
            }
        }
    } else if (e->phase == EDIT_NAME) {
        if (key == 17) {
            if (e->name.code_digits) e->failed = true;
            else e->phase = EDIT_NUMBER;
        } else e->failed = !name_editor_key(&e->name,key,now,false);
    } else if (key == 17) {
        if (e->action == CONTACT_CHOOSE) {
            if (e->length) {
                selected_slot[e->five] = e->slot;
                return CONTACT_PREPARED;
            }
        } else if (save_contact(e)) return CONTACT_BACK;
        e->failed = true;
    } else if (e->phase == EDIT_NUMBER) {
        const char *keys = alphabet(e);
        if (key == 16 && e->length) {
            --e->length;
            e->number_changed = true;
        } else if (key < strlen(keys)) {
            if (!e->number_changed) e->length = 0;
            if (e->length < 3) e->number[e->length++] = keys[key];
            e->number_changed = true;
        }
        e->number[e->length] = 0;
    }
    return false;
}

void contact_draw(const struct contact_editor *e, uint8_t *fb, bool english)
{
    char text[20], tag[3];
    slot_text(tag,e->slot);
    const char *shown = text, *hint = "MENU";
    if (e->phase == SELECT_SLOT) {
        strcpy(text,english ? "Slot " : "位置 ");
        strcat(text,tag);
        hint = "1-16  MENU";
    } else if (e->phase == EDIT_NAME) {
        shown = (const char *)e->name.text;
        name_editor_hint(&e->name,text);
        hint = text;
    } else if (e->phase == EDIT_NUMBER) {
        shown = e->number;
        hint = english ? "ID   MENU save" : "号码 MENU保存";
    } else {
        strcpy(text,tag);
        strcat(text," ");
        strcat(text,e->number);
        strcat(text," ");
        strcat(text,(const char *)e->name.text);
        hint = e->action == CONTACT_CHOOSE ? (english ? "MENU select" : "MENU选择") :
                                             (english ? "MENU delete" : "MENU确认删除");
    }
    display_channel_name(fb,4,(const uint8_t *)shown,0);
    if (e->failed) hint = english ? "Check value / NOR" : "请检查数值或存储";
    display_channel_name(fb,6,(const uint8_t *)hint,0);
}
