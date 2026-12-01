#ifndef V7_CONTACT_MENU_H
#define V7_CONTACT_MENU_H

#include "name_editor.h"

enum contact_action { CONTACT_CHOOSE, CONTACT_EDIT, CONTACT_DELETE };
enum contact_result { CONTACT_STAY, CONTACT_BACK, CONTACT_PREPARED };

struct contact_editor {
    struct name_editor name;
    uint8_t slot, phase, typed, length;
    char number[4];
    enum contact_action action;
    bool five, failed, number_changed;
};

void contact_open(struct contact_editor *editor, bool five, enum contact_action action);
enum contact_result contact_key(struct contact_editor *editor, uint8_t key, uint32_t now);
void contact_draw(const struct contact_editor *editor, uint8_t *fb, bool english);
#endif
