#!/usr/bin/env python3
"""中文 8.01.49 气象预置与 v7 面板的离线对照，读写仅发生在仿真内存。"""
import argparse
import hashlib
import json
from pathlib import Path
import struct

from elftools.elf.elffile import ELFFile
from unicorn.arm_const import UC_ARM_REG_R0, UC_ARM_REG_R1, UC_ARM_REG_R2, UC_ARM_REG_R4, UC_ARM_REG_R6, UC_ARM_REG_R7
from compare_stock import STOCK_HASH
from fwtool import unpack_firmware
from replay_startup_channels import PanelStartup, StockStartup, RUNTIME, fixture

SETTINGS = 0x200023d8


def panel_layout(elf):
    """让寄存器比较和配置字段检查使用同一次常规编译的 ELF。"""
    structs = {}
    with elf.open('rb') as file:
        for cu in ELFFile(file).get_dwarf_info().iter_CUs():
            for die in cu.iter_DIEs():
                name = die.attributes.get('DW_AT_name')
                if die.tag != 'DW_TAG_structure_type' or not name or name.value not in (b'channel', b'side'):
                    continue
                if 'DW_AT_byte_size' in die.attributes:
                    members = {d.attributes['DW_AT_name'].value.decode(): d.attributes['DW_AT_data_member_location'].value
                               for d in die.iter_children() if d.tag == 'DW_TAG_member'}
                    structs[name.value] = (die.attributes['DW_AT_byte_size'].value, members)
                if len(structs) == 2:
                    return structs[b'side'], structs[b'channel'][1]
    raise ValueError('ELF 缺少 v7 的信道布局调试信息')


class WeatherReplay:
    def __init__(self, raw, elf, layout, nor):
        self.layout = layout
        self.stock = StockStartup(raw)
        self.panel = PanelStartup(elf)
        self.panel.start(nor)
        self.stock.start(nor)

    def check(self):
        s, v = self.stock, self.panel
        old, new = s.state(), v.state()
        assert new == old, (old, new)
        number = 'AB'.index(old['active'])
        base = RUNTIME + number * 124
        # 运行原厂正常接收路径，气象自动搜索尚未启动。比较实际写到 BK4829 的频率字。
        s.writes.clear()
        s.run(0x08006764, 0x080067c2, ((UC_ARM_REG_R6, base), (UC_ARM_REG_R7, base + 64),
                                      (UC_ARM_REG_R4, base + 96)))
        writes = dict(s.writes)
        assert v.freq == 10 * ((writes[0x39] << 16) | writes[0x38]) == old['tuned_hz']
        (side_size, side_fields), fields = self.layout
        for i, label in enumerate(old['sides']):
            if not str(label).startswith('WX-'):
                continue
            ref = s.uc.mem_read(RUNTIME + 124 * i, 124)
            actual = v.symbol['sides'] + side_size * i + side_fields['active']
            assert v.read32(actual + fields['step_hz']) == struct.unpack_from('<H', ref, 96)[0] * 10
            for name, offset in (('audio', 109), ('narrow', 13), ('squelch', 23)):
                assert v.uc.mem_read(actual + fields[name], 1)[0] == ref[offset], (label, name, ref[offset])
        return new

    def stock_key(self, key, press):
        s = self.stock
        s.run(0x0800a04c, registers=((UC_ARM_REG_R0, key), (UC_ARM_REG_R1, press), (UC_ARM_REG_R2, 0)))
        # 执行主循环按状态请求重载当前接收配置的后续步骤。
        if s.uc.mem_read(0x200000dc, 1)[0]:
            side = s.uc.mem_read(SETTINGS + 16, 1)[0]
            s.run(0x0800eea0, registers=((UC_ARM_REG_R0, side), (UC_ARM_REG_R1, 2)),
                  max_instructions=300000)
            s.uc.mem_write(0x200000dc, b'\0')

    def arrow(self, key):
        self.stock_key(key, 1)
        self.panel.call('panel_key', key, 100)
        return self.check()

    def toggle(self):
        self.stock_key(6, 0)
        self.panel.call('panel_key', 17, 100)
        self.panel.call('panel_key', 0, 108)
        return self.check()

    def digits(self, digits):
        # 0x200000E9 是原厂数字录入上下文。设定此入口状态后交由完整按键分派处理。
        self.stock.uc.mem_write(0x200000e9, b'\1')
        for key in digits:
            self.stock_key(int(key), 1)
            self.panel.call('panel_key', int(key), 200)
        return self.check()


def pair(nor, offset, a, b):
    struct.pack_into('<2H', nor, offset, a, b)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('stock', type=Path)
    parser.add_argument('elf', type=Path)
    args = parser.parse_args()
    raw = unpack_firmware(args.stock.read_bytes()).raw
    if hashlib.sha256(raw).hexdigest() != STOCK_HASH:
        parser.error('只能使用中文 8.01.49 原厂镜像')
    layout = panel_layout(args.elf)
    nor = fixture()
    tuned = {}
    for n in range(10):
        pair(nor, 0x15000, 1006 + n, 1015 - n)
        for side in (0, 1):
            nor[0x1300c] = side + 1
            r = WeatherReplay(raw, args.elf, layout, nor)
            state = r.check()
            tuned[state['sides'][side]] = state['tuned_hz']
    outcomes = {}
    for key, name in ((12, 'key_12'), (13, 'key_13')):
        outcomes[name] = [r.arrow(key)['sides'][1] for _ in range(10)]
    # 每种输入自同一 WX01 起步，可识别无效数字错误地转入普通 CH 的情况。
    entries = {}
    pair(nor, 0x15000, 22, 1006)
    for n in (0, *range(1, 12), 99):
        r = WeatherReplay(raw, args.elf, layout, nor)
        digits = f'{n:02}'
        entries[digits] = r.digits(digits)['sides'][1]
    toggles = {}
    for source in (15, 1004, 1010):
        for bookmark in (1005, 1006, 1015, 1016):
            pair(nor, 0x15000, 22, source)
            pair(nor, 0x1500c, 1006, bookmark)
            r = WeatherReplay(raw, args.elf, layout, nor)
            initial = r.check()['sides'][1]
            toggles[f'{source}_{bookmark}'] = [initial, r.toggle()['sides'][1], r.toggle()['sides'][1]]
    returns = {}
    for case in ('empty_saved', 'disabled_band', 'wrap_last_slot', 'all_slots_empty'):
        data = fixture()
        pair(data, 0x15000, 1006, 1007)
        if case == 'empty_saved':
            data[0x11000 + 15] = 0xff
        elif case == 'disabled_band':
            data[0x1c010 + 2] = 0
        elif case == 'wrap_last_slot':
            pair(data, 0x15008, 22, 998)
        else:
            data[0x11000:0x11000 + 999] = b'\xff' * 999
        r = WeatherReplay(raw, args.elf, layout, data)
        state = r.toggle()
        returns[case] = [state['sides'][1], state['tuned_hz']]
    # 从 WX 直接选择 v7 的菜单 6/7 后，检查普通信道及 VFO；A/B 往返仍回到原来的天气侧。
    pair(nor, 0x15000, 22, 1015)
    r = WeatherReplay(raw, args.elf, layout, nor)
    for side, key in ((0, 10), (1, 10)):
        r.panel.call('panel_key', key, 300)
        assert r.panel.state()['active'] == 'AB'[side]
    for key in (17, 7):
        r.panel.call('panel_key', key, 350)
    assert r.panel.freq == 435025000
    for key in (17, 0, 17, 6):
        r.panel.call('panel_key', key, 400)
    assert r.panel.state()['sides'][1] == 1
    levels = {}
    for value in (0, 4, 9, 10, 255):
        nor[0x13001] = value
        r = WeatherReplay(raw, args.elf, layout, nor)
        r.check()
        levels[value] = r.stock.uc.mem_read(RUNTIME + 124 + 23, 1)[0]
    print(json.dumps({'stock_sha256': STOCK_HASH, 'hz': dict(sorted(tuned.items())), 'key_sequences': outcomes,
                      'two_digit_inputs': entries, 'bookmark_round_trips': toggles, 'memory_bookmark_search': returns,
                      'weather_squelch': levels,
                      'panel_ab_memory_vfo_transitions': 'passed'}, indent=2))


if __name__ == '__main__':
    main()
