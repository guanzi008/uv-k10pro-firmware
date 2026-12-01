#!/usr/bin/env python3
"""对中文原厂与 v7 注入相同 NOR、按键、静噪中断和节拍，核对记忆扫描的实际射频和 PA6。"""
import argparse
import hashlib
import json
import struct
from pathlib import Path

from unicorn import UC_HOOK_CODE
from unicorn.arm_const import UC_ARM_REG_R0, UC_ARM_REG_R1, UC_ARM_REG_R2, UC_ARM_REG_R4, UC_ARM_REG_R6, UC_ARM_REG_R7

from compare_stock import STOCK_HASH
from fwtool import unpack_firmware
from replay_startup_channels import fixture
from replay_watch import FactoryWatch, RadioPanel


class StockScan(FactoryWatch):
    def __init__(self, raw, nor):
        super().__init__(raw, nor)
        # 原厂命中后退出会提交 NOR，射频仍由状态机实际驱动。此项只比较书签内容及接收。
        self.uc.hook_add(UC_HOOK_CODE, self.draw, begin=0x08010594, end=0x08010594)

    def key(self, key, held=0):
        self.run(0x0800a04c, registers=[(UC_ARM_REG_R0, key), (UC_ARM_REG_R1, 1), (UC_ARM_REG_R2, held)],
                 max_instructions=120000)

    def tick(self, event):
        self.run(0x0801c15c)
        if event:
            self.irq([1, 0], [event])
        self.run(0x0800d790)
        self.run(0x0800d49e, 0x0800d5c0, [
            (UC_ARM_REG_R4, 0), (UC_ARM_REG_R6, 0x2000019a), (UC_ARM_REG_R7, 0x20000086)],
            max_instructions=120000)
        self.run(0x0800d790)

    def sample(self):
        hz, _, speaker, carrier = self.result()
        return hz, speaker, carrier, bool(self.uc.mem_read(0x200000b8, 1)[0])


def image(group, priority, members, resume):
    nor = fixture()
    nor[0x13000] = nor[0x13003] = nor[0x1300c] = 0
    nor[0x13015] = resume
    nor[0x20000:0x200a8] = bytes([8, 3]) * 84
    for index in range(24):
        nor[index * 64 + 22] = group
    if group < 32:
        addr = 0x16000 + 128 * group
        struct.pack_into('<2H', nor, addr + 16, *priority)
        struct.pack_into(f'<{len(members)}H', nor, addr + 24, *members)
    return nor


def compare(raw, elf, nor, ticks, events=None, keys=None):
    stock = StockScan(raw, nor)
    device = RadioPanel(elf, nor)
    def actual():
        hz, _, speaker, carrier = device.result()
        return hz, speaker, carrier, bool(device.uc.mem_read(device.symbol['scan_state'], 1)[0])
    stock.key(14, 1)
    device.call('panel_key_long', 14, 0)
    states = []
    for tick in range(ticks + 1):
        if tick:
            if keys and tick in keys:
                key = keys[tick]
                stock.key(key, int(key == 14))
                device.call('panel_key_long' if key == 14 else 'panel_key', key, tick * 10 - 10)
            event = (events or {}).get(tick, 0)
            stock.tick(event)
            device.event = event
            device.call('panel_poll', tick * 10)
        expected = stock.sample()
        observed = actual()
        assert expected == observed, (tick * 10, expected, observed, states[-1:] if states else [])
        if not states or states[-1][1:] != list(expected):
            states.append([tick * 10, *expected])
    return states


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('stock', type=Path)
    parser.add_argument('elf', type=Path)
    args = parser.parse_args()
    raw = unpack_firmware(args.stock.read_bytes()).raw
    assert hashlib.sha256(raw).hexdigest() == STOCK_HASH
    results = {}
    cases = [
        ('two_priority', 3, [3, 5], [1, 3, 5, 2, 22, 4], None),
        ('home_priority', 31, [0x5a5a, 3], [3, 3, 22, 4, 4, 9], None),
        ('equal_priorities', 12, [5, 5], [5, 5, 1, 4], None),
        ('missing_priority_and_invalid_members', 0, [998, 8], [255, 7, 1000, 8, 998, 9], None),
        ('blank_list', 1, [0xffff, 0xffff], [], None),
        ('invalid_list', 255, [0xffff, 0xffff], [], None),
        ('scan_all_wrap', 32, [0, 0], [], {41: 12, 121: 13}),
        ('reverse_and_exit', 6, [8, 3], [4, 22, 3, 8, 9, 10], {57: 12, 151: 13, 182: 14}),
    ]
    for name, group, priority, members, keys in cases:
        nor = image(group, priority, members, 1)
        results[name] = compare(raw, args.elf, nor, 310, keys=keys)
    for name, home_list, member_list in [('group_to_all', 3, 32), ('all_to_group', 32, 15)]:
        nor = image(home_list, [3, 5], [1, 3, 4, 5, 10, 14, 22], 1)
        nor[(3 if home_list == 3 else 23) * 64 + 22] = member_list
        results[name] = compare(raw, args.elf, nor, 160)
    nor = image(4, [3, 10], [1, 3, 4, 5, 10, 14, 22], 0)
    nor[0x1c010 + 2] = 0
    results['disabled_band_priority'] = compare(raw, args.elf, nor, 250)
    nor = image(4, [0x5a5a, 22], [3, 22, 5, 4], 0)
    results['same_channel_distinct_priority_slots'] = compare(raw, args.elf, nor, 180)
    for resume, name in ((0, 'time'), (1, 'carrier'), (2, 'search'), (255, 'invalid_resume')):
        nor = image(3, [3, 5], [1, 3, 5, 2, 22, 4], resume)
        states = compare(raw, args.elf, nor, 650, events={55: 4, 180: 8})
        results[name] = [row for row in states if row[0] <= 6000]
    nor = image(3, [3, 5], [1, 3, 5, 2, 22, 4], 1)
    results['second_carrier'] = compare(raw, args.elf, nor, 620, {55: 4, 180: 8, 200: 4, 250: 8})
    results['brief_carrier'] = compare(raw, args.elf, nor, 91, {55: 4, 65: 8})
    results['manual_stop_after_hit'] = compare(raw, args.elf, nor, 175, {55: 4}, {160: 14})
    nor[5 * 64 + 10] = 1
    struct.pack_into('<I', nor, 5 * 64 + 40, 1000)
    results['carrier_tone_mismatch'] = compare(raw, args.elf, nor, 91, {55: 4})
    for name, hz, step, low, high, custom, keys in [
        ('vfo_normal', 145003000, 9, 144982000, 145039000, None, {100: 12, 140: 13, 160: 14}),
        ('vfo_833', 145000000, 6, 144990000, 145050000, None, {110: 12}),
        ('vfo_reversed_window', 145001000, 9, 145056000, 145006000, None, {73: 12}),
        ('vfo_custom_band_wrap', 145050000, 9, 145031000, 144980000, (144950000, 145060000), {72: 12}),
        ('vfo_equal_bounds', 145000000, 9, 145000000, 145000000, None, {}),
        ('vfo_physical_band_edge', 136000000, 3, 0, 0, None, {2: 12}),
        ('vfo_custom_833', 145001000, 6, 144980000, 145006000, (144982200, 145030000), {}),
        ('vfo_default_bounds', 145000000, 9, 0, 0, None, {73: 12}),
    ]:
        nor = image(0, [0, 0], [], 1)
        struct.pack_into('<H', nor, 0x15000, 1001)
        address = 0x10100
        struct.pack_into('<I', nor, address, hz // 10)
        nor[address + 14] = step
        struct.pack_into('<II', nor, address + 48, low // 10, high // 10)
        if custom:
            for i, limit in enumerate(custom):
                struct.pack_into('<I', nor, 0x1c010 + 16 + 32 * i + 2 * 4, limit // 10)
        results[name] = compare(raw, args.elf, nor, 190, keys=keys)
    print(json.dumps({'stock_sha256': STOCK_HASH, 'physical_radio': False,
                      'fields': ['ms', 'BK4829_Hz', 'PA6', 'REG33_carrier', 'scanning'], 'cases': results}, indent=2))


if __name__ == '__main__':
    main()
