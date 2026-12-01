#!/usr/bin/env python3
"""从面板进入 CPS，向已链接的 ARM 程序发送 CDC 数据包后退出，检查实际 A/B 和射频。"""
import argparse
import json
from pathlib import Path
import struct

from unicorn import UC_HOOK_MEM_READ, UC_HOOK_MEM_WRITE

from replay_cps import FRAME, HELLO, request
from replay_settings import ArmSettings
from replay_startup_channels import fixture


class PanelCDC(ArmSettings):
    """只建模本回放使用的端点 FIFO、数据就绪位和读后清的中断状态。"""
    usb = 0x40005c00

    def __init__(self, elf, nor):
        super().__init__(elf, nor)
        self.index = 0
        self.setup = self.out = self.in_event = False
        self.input = bytearray()
        self.output = bytearray()
        self.sent = bytearray()
        self.uc.hook_add(UC_HOOK_MEM_READ, self.usb_read, begin=self.usb, end=self.usb + 48)
        self.uc.hook_add(UC_HOOK_MEM_WRITE, self.usb_write, begin=self.usb, end=self.usb + 48)
        self.call('key_lock_init')
        self.call('side_keys_init')

    def usb_read(self, uc, _, address, size, __, ___):
        part = address - self.usb
        value = 0
        if part in (32, 40):
            assert self.input
            value = self.input.pop(0)
        elif part in (17, 28):
            value = len(self.input)
        elif part == 6:
            value, self.in_event = int(self.in_event), False
        elif part == 16 and self.index == 0:
            value = int(self.setup)
        elif part == 25 and self.index == 2:
            value = int(self.out)
        uc.mem_write(address, value.to_bytes(size, 'little'))

    def usb_write(self, _, __, address, size, value, ___):
        part = address - self.usb
        if part == 14:
            self.index = value
        elif part == 16 and self.index == 0 and value & 64:
            self.setup = False
        elif part == 25 and self.index == 2 and not value & 1:
            self.out = False
        elif part == 36:
            self.sent.append(value)
        elif part == 21 and self.index == 1 and value & 1:
            self.output.extend(self.sent)
            self.sent.clear()

    def enter(self):
        self.call('panel_key', 17, 10)
        self.call('panel_key', 13, 20)
        assert self.call('receiver_current') == 7 and not self.call('cps_usb_modified')
        self.input = bytearray(struct.pack('<BBHHH', 0, 9, 1, 0, 0))
        self.setup = self.in_event = True
        self.call('panel_poll', 30)
        assert not self.input and self.call('cps_usb_configured')
        self.host(HELLO, 701)

    def host(self, body, expected):
        self.output.clear()
        wire = FRAME(body)
        for pos in range(0, len(wire), 64):
            self.input = bytearray(wire[pos:pos + 64])
            self.out = True
            self.call('panel_poll', 40)
            assert not self.input
        for _ in range(4):
            self.call('panel_poll', 50)
        assert self.output[:2] == b'\xab\xcd' and self.output[-2:] == b'\xdc\xba', self.output
        code = (self.output[4] ^ 0x16) | ((self.output[5] ^ 0x6c) << 8)
        assert code == expected, code

    def write(self, address, data):
        self.host(request(address, len(data), bytes(data)), 710)

    def exit(self):
        self.call('panel_key', 18, 60)
        assert self.call('receiver_current') == 0
        return self.state()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('elf', type=Path)
    args = parser.parse_args()
    image = fixture()
    image[0x13000] = image[0x1300c] = 0
    d = PanelCDC(args.elf, image)
    initial = d.state()
    d.enter()
    address = 22 * 64
    record = bytearray(image[address:address+64])
    d.write(address, record)
    assert not d.call('cps_usb_modified') and d.exit() == initial
    d.enter()
    struct.pack_into('<I', record, 0, 43312500)
    d.write(address, record)
    assert d.call('cps_usb_modified') and not d.call('cps_usb_settings_modified')
    memory = d.exit()
    assert memory['hz'][0] == memory['tuned_hz'] == 433125000 and not d.call('panel_take_display_change')
    d.enter()
    book = bytearray(image[0x15000:0x15010])
    struct.pack_into('<H', book, 2, 14)
    d.write(0x15000, book)
    general = bytearray(image[0x13000:0x13080])
    general[0] = general[4] = 1
    general[0x11] = 12  # SK1 短按改为时钟，关蓝牙和 GNSS，以免引入无关外设。
    general[0x1c] = general[0x27] = 0
    d.write(0x13000, general)
    assert d.call('cps_usb_settings_modified')
    settings = d.exit()
    assert settings['active'] == 'B' and settings['sides'][1] == 15 and settings['tuned_hz'] == 145350000
    assert d.call('key_lock_active') and d.call('panel_take_display_change') and not d.call('panel_take_display_change')
    assert d.uc.mem_read(d.symbol['mappings'], 1)[0] == 12
    print(json.dumps({'input': 'MENU, DOWN, CDC SET_CONFIGURATION, CPS handshake/write, EXIT',
                      'same_content': initial, 'memory_changed': memory, 'general_and_bookmarks': settings,
                      'key_lock': True, 'backlight_reload_requests': 1, 'side_key_1_action': 12}, indent=2))


if __name__ == '__main__':
    main()
