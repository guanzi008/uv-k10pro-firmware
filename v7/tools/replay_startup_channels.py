#!/usr/bin/env python3
"""在同一份 NOR 快照上执行中文原厂和 v7 的开机信道选择，只使用离线内存模型。"""
import argparse
import hashlib
import json
from pathlib import Path
import struct

from unicorn import UC_HOOK_CODE
from unicorn.arm_const import UC_ARM_REG_LR, UC_ARM_REG_PC, UC_ARM_REG_R0, UC_ARM_REG_R1, UC_ARM_REG_R2, UC_ARM_REG_R3

from compare_stock import STOCK_HASH, Stock
from fwtool import unpack_firmware
from replay_arm import FRAME, Lab
from replay_panel import make_record

NOR_HASH = 'f79ff74186390f89f40023e262e300dfac6fe1ad4c0637864d30ed033fb6971d'
RUNTIME = 0x20002afc


def supply_nor(uc, nor):
    start, dest, length = (uc.reg_read(r) for r in (UC_ARM_REG_R0, UC_ARM_REG_R1, UC_ARM_REG_R2))
    assert start + length <= len(nor), (start, length)
    uc.mem_write(dest, bytes(nor[start:start + length]))
    uc.reg_write(UC_ARM_REG_PC, uc.reg_read(UC_ARM_REG_LR))


class StockStartup(Stock):
    def read_settings(self, uc, _address, _size, _context):
        supply_nor(uc, self.nor)

    def start(self, nor):
        self.nor = nor
        # 先执行原厂初始化数据解压，随后沿用 0x0800DF50 起的启动调用顺序。
        args = (UC_ARM_REG_R0, UC_ARM_REG_R1, UC_ARM_REG_R2)
        self.run(0x08002ab8, registers=zip(args, (0x0801f768, 0x20000000, 0x4c8)))
        # 分别调用子程序时，给依赖现行侧的扫描列表加载器提供有效的初始运行时指针。
        self.uc.mem_write(0x20000184, struct.pack('<I', RUNTIME))
        self.run(0x080078e4)  # 频段组数
        self.run(0x0800f704, max_instructions=150000)  # 设置、主侧和当前模式
        for side in range(2):
            self.run(0x0800eea0, registers=zip(args[:2], (side, 2)))
        self.run(0x08006b9c)  # 将活动侧应用到接收参数指针
        return self.state()

    def state(self):
        uc = self.uc
        indices = struct.unpack('<2H', uc.mem_read(0x200023d8, 4))
        active_ptr, = struct.unpack('<I', uc.mem_read(0x20000184, 4))
        assert active_ptr in (RUNTIME, RUNTIME + 124)
        active_side = (active_ptr - RUNTIME) // 124
        hz = [10 * struct.unpack('<I', uc.mem_read(RUNTIME + 124 * side + 64, 4))[0] for side in range(2)]
        labels = []
        for index in indices:
            if index < 999:
                labels.append(index + 1)
            elif 1006 <= index <= 1015:
                labels.append(f'WX-{index - 1005:02d}')
            else:
                labels.append('VFO')
        return {'sides': labels, 'hz': hz,
                'active': 'AB'[active_side], 'tuned_hz': hz[active_side]}


class PanelStartup(Lab):
    def read_nor(self, uc, address, size, context):
        supply_nor(uc, self.nor)
        uc.reg_write(UC_ARM_REG_R0, 1)

    def start(self, nor):
        self.nor = nor
        self.call('panel_init')
        return self.state()

    def state(self):
        labels, hz = [None, None], [None, None]  # 编号或名称模式下，屏幕不提供频率。
        active = []
        address = self.symbol['frontpanel_draw_text'] & ~1

        def text(uc, _addr, _size, _ctx):
            page, pointer, inverted = (uc.reg_read(r) for r in (UC_ARM_REG_R1, UC_ARM_REG_R2, UC_ARM_REG_R3))
            value = bytes(uc.mem_read(pointer, 24)).split(b'\0', 1)[0].decode('ascii')
            side = page // 4
            if page in (0, 4):
                name, mode = value.split()
                assert name == 'AB'[side]
                labels[side] = int(mode[3:]) if mode.startswith('CH-') else mode
                if inverted:
                    active.append(name)
            if page in (3, 7):
                if value.startswith('CH-'):
                    labels[side] = int(value[3:])
                else:
                    mhz, decimals = value.split('.')
                    hz[side] = int(mhz) * 1000000 + int(decimals.ljust(6, '0'))

        hook = self.uc.hook_add(UC_HOOK_CODE, text, begin=address, end=address)
        try:
            self.call('panel_draw', FRAME, 0)
        finally:
            self.uc.hook_del(hook)
        assert len(active) == 1
        return {'sides': labels, 'hz': hz, 'active': active[0], 'tuned_hz': self.freq}


def fixture():
    """构造空白 NOR、七个频段、24 条普通信道以及 A/B 当前选择。"""
    nor = bytearray(b'\xff' * 0x200000)
    nor[0x13000:0x1300d] = bytes([1, 4, 1, 1, 0, 0, 0, 2, 1, 3, 0, 4, 2])
    nor[0x19008:0x1900b] = b'\1\1\0'
    struct.pack_into('<I', nor, 0x1c000, 0x5a5a9876)
    nor[0x1c010:0x1c017] = nor[0x19010:0x19017] = bytes([1] * 7)
    for band, hz in enumerate([55000000, 119000000, 145000000, 245000000, 360000000, 435000000, 490000000]):
        for side in (0, 1):
            address = 0x10000 + 128 * band + 64 * side
            nor[address:address + 64] = make_record(hz + side * 25000, 0, b'')
        nor[0x11000 + 999 + band] = band
    for index in range(24):
        vhf = 10 <= index < 16
        hz = (145000000 if vhf else 435000000) + 25000 * index
        nor[index * 64:(index + 1) * 64] = make_record(hz, 0, b'')
        nor[0x11000 + index] = 2 if vhf else 5
    struct.pack_into('<8H', nor, 0x15000, 22, 15, 1000, 1004, 22, 15, 1006, 1007)
    return nor


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('stock', type=Path)
    parser.add_argument('elf', type=Path)
    parser.add_argument('nor', type=Path, nargs='?', help='可选，项目归档的原厂 USB 双读快照')
    args = parser.parse_args()
    raw = unpack_firmware(args.stock.read_bytes()).raw
    assert hashlib.sha256(raw).hexdigest() == STOCK_HASH
    snapshot = fixture()

    def pair(a, b):
        return struct.pack('<2H', a, b)

    cases = {}
    def compare(name, changes, source=snapshot):
        nor = bytearray(source)
        for address, data in changes:
            nor[address:address + len(data)] = data
        expected = StockStartup(raw).start(nor)
        actual = PanelStartup(args.elf).start(nor)
        if expected != actual:
            raise ValueError(f'{name}: 原厂 {expected}, v7 {actual}')
        cases[name] = actual

    if args.nor:
        saved = args.nor.read_bytes()
        assert hashlib.sha256(saved).hexdigest() == NOR_HASH
        compare('factory_backup', [], saved)
    for main_side, watch in ((0, 0), (1, 0), (1, 1), (0, 2), (1, 255), (255, 0)):
        compare(f'main_{main_side}_watch_{watch}', [(0x13000, bytes([main_side])), (0x1300c, bytes([watch]))])
    compare('two_vfo', [(0x15000, pair(1000, 1004))])
    compare('memory_and_vfo', [(0x15000, pair(1, 1000))])
    compare('vfo_disabled', [(0x15000, pair(1000, 1004)), (0x13008, b'\0')])
    compare('forced_memory', [(0x15000, pair(1000, 1004)), (0x1900a, b'\1')])
    compare('invalid_memory_bookmark', [(0x15008, pair(999, 65535)), (0x13008, b'\0')])
    compare('skip_disabled_band', [(0x15000, pair(9, 10)), (0x1c010, bytes([0, 0, 1, 0, 0, 0, 0]))])
    compare('inline_band_table', [(0x19009, b'\0'), (0x15000, pair(9, 10)), (0x19010, bytes([0, 0, 1, 0, 0, 0, 0]))])
    compare('absent_group', [(0x19009, b'\2'), (0x15000, pair(9, 10)), (0x19010, bytes([0, 0, 1, 0, 0, 0, 0]))])
    compare('empty_band_table', [(0x15000, pair(15, 15)), (0x1c010, bytes(7))])
    compare('band_table_disabled', [(0x19008, b'\0'), (0x15000, pair(9, 10)), (0x1c010, bytes(7))])
    compare('empty_saved_slot', [(0x15000, pair(998, 998))])
    compare('end_channel', [(0x15000, pair(998, 998)), (0x11000 + 998, b'\2'), (998 * 64, snapshot[15 * 64:16 * 64])])
    # 通过面板菜单 7 取回对应侧的 VFO 书签。对照值来自原厂装载这两个 VFO 索引。
    bookmarks = snapshot[0x15004:0x15008]
    vfo_input = bytearray(snapshot)
    vfo_input[0x15000:0x15004] = bookmarks
    vfo_hz = StockStartup(raw).start(vfo_input)['hz']
    panel = PanelStartup(args.elf)
    panel.start(snapshot)  # 合成配置以 B 为活动侧
    for key in (17, 7):
        panel.call('panel_key', key, 10)
    assert panel.freq == vfo_hz[1]
    for key in (10, 17, 7):
        panel.call('panel_key', key, 20)
    assert panel.freq == vfo_hz[0]

    if 'channels_weather' not in panel.symbol:
        without_wx = bytearray(snapshot)
        without_wx[0x15000:0x15004] = pair(1006, 1015)
        panel = PanelStartup(args.elf)
        initial = panel.start(without_wx)
        assert initial == {'sides': ['VFO', 'VFO'], 'hz': vfo_hz, 'active': 'B', 'tuned_hz': vfo_hz[1]}
        for key in (17, 0, 18):
            panel.call('panel_key', key, 30)
        assert panel.state() == initial

    blank = PanelStartup(args.elf).start(b'\xff' * len(snapshot))
    assert blank == {'sides': ['VFO', 'VFO'], 'hz': [145500000, 435000000], 'active': 'A', 'tuned_hz': 145500000}
    print(json.dumps({'stock_sha256': STOCK_HASH, 'nor_sha256': NOR_HASH if args.nor else None, 'stock_v7_matches': cases,
                      'menu7_saved_vfo_hz': vfo_hz, 'v7_blank_fallback': blank}, indent=2))


if __name__ == '__main__':
    main()
