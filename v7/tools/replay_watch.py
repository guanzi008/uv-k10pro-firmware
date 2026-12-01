#!/usr/bin/env python3
"""在中文原厂 SysTick 和实际面板 ELF 之间比较双守候与气象自动搜索。"""
import argparse
import hashlib
import json
from pathlib import Path
import struct

from unicorn import UC_HOOK_CODE, UC_HOOK_MEM_WRITE
from unicorn.arm_const import UC_ARM_REG_LR, UC_ARM_REG_PC, UC_ARM_REG_R0, UC_ARM_REG_R4, UC_ARM_REG_R5, UC_ARM_REG_R6, UC_ARM_REG_R7

from compare_stock import STOCK_HASH
from fwtool import unpack_firmware
from replay_squelch import StockSquelch
from replay_startup_channels import PanelStartup, fixture
from replay_weather import WeatherReplay, panel_layout


class FactoryWatch(StockSquelch):
    def __init__(self, raw, nor):
        super().__init__(raw)
        for address, size in ((0x40000000, 0x30000), (0x50000000, 0x2000), (0xe000e000, 0x1000)):
            self.uc.mem_map(address, size)
        self.uc.hook_add(UC_HOOK_CODE, self.delay, begin=0x0801d6fc, end=0x0801d6fc)
        # RSSI 和标题的 LCD 绘图出口需要真实显示帧地址，不影响计数或调谐。
        for fn in (0x08013270, 0x080130ac, 0x08011df8):
            self.uc.hook_add(UC_HOOK_CODE, self.draw, begin=fn, end=fn)
        self.gate = False
        self.uc.hook_add(UC_HOOK_MEM_WRITE, self.pin, begin=0x50000018, end=0x50000028)
        self.radio.update(dict.fromkeys(range(128), 0))
        self.start(nor)
        self.run(0x080066cc, registers=[(UC_ARM_REG_R0, 1)])
        self.run(0x08011848)  # 原厂开机在调谐后初始化气象搜索

    def draw(self, uc, _addr, _size, _ctx):
        uc.reg_write(UC_ARM_REG_PC, uc.reg_read(UC_ARM_REG_LR))

    def pin(self, _uc, _kind, addr, _size, value, _ctx):
        if value & 64 and addr in (0x50000018, 0x50000028):
            self.gate = addr == 0x50000018

    def poll(self, event=0):
        self.run(0x0801c15c)
        if event:
            self.irq([1, 0], [event])
        self.run(0x0800d790)
        self.run(0x0800d4f8, 0x0800d5c0, [
            (UC_ARM_REG_R4, 0), (UC_ARM_REG_R5, 0x200000b8),
            (UC_ARM_REG_R6, 0x2000019a), (UC_ARM_REG_R7, 0x20000086)])
        # 无亚音普通 FM 的开门要在下一次主循环分派状态 3，第 2 次调用仍在同一节拍。
        self.run(0x0800d790)

    def result(self):
        return (10 * (self.radio[0x38] | self.radio[0x39] << 16), self.uc.mem_read(0x20002ac8, 1)[0],
                self.gate, bool(self.radio[0x33] & 16))


class RadioPanel(PanelStartup):
    def __init__(self, elf, nor):
        super().__init__(elf)
        self.event = 0
        self.start(nor)

    def rf_serial_in(self, uc, access, addr, size, value, user):
        if self.rf_bits == 9:
            reg = self.rf_command & 127
            if reg == 0x0c:
                self.rf_register[reg] = int(bool(self.event))
            elif reg == 2:
                self.rf_register[reg] = self.event
                self.event = 0
        super().rf_serial_in(uc, access, addr, size, value, user)

    def result(self):
        return (self.freq, self.uc.mem_read(self.symbol['listen_side'], 1)[0],
                bool(self.call('bk4829_receiving')), bool(self.rf_register[0x33] & 16))


def timeline(raw, elf, mode, hold, sides, wx, ticks, events=None, silence=None, main_side=0, acknowledge=None):
    nor = fixture()
    # 本专项只运行原厂的守候/天气调度；开启省电时由 replay_rx_saver 测相互作用。
    nor[0x1300b] = 0
    nor[0x13000], nor[0x13003], nor[0x1300c], nor[0x13022] = main_side, wx, mode, hold
    nor[0x20000:0x200a8] = bytes([8, 3]) * 84
    struct.pack_into('<2H', nor, 0x15000, *sides)
    if silence:  # 给指定的普通侧装合法模拟亚音；仅载波时应在一秒后换侧。
        index = sides[silence - 1]
        nor[64 * index + 0x0a] = 1
        struct.pack_into('<I', nor, 64 * index + 0x28, 1000)
    stock = FactoryWatch(raw, nor)
    panel = RadioPanel(elf, nor)
    assert panel.result() == stock.result()
    previous = stock.result()
    changes = []
    for tick in range(1, ticks + 1):
        event = (events or {}).get(tick, 0)
        if tick == acknowledge:
            # 原厂已收到矩阵确认键，按相同的接收侧与状态执行其取消分支。
            stock.run(0x0800857c, 0x080085ec, [(UC_ARM_REG_R4, 18), (UC_ARM_REG_R5, 0)])
            panel.call('panel_key', 18, tick * 10)
        stock.poll(event)
        expected = stock.result()
        # 190 秒告警的持有区间只需稀疏服务 v7；原厂在每个 10 ms 节拍实际执行。
        if ticks > 19000 and 100 < tick < 19000 and tick % 100 and not event and expected == previous:
            continue
        panel.event = event
        panel.call('panel_poll', tick * 10)
        actual = panel.result()
        assert expected == actual, (mode, hold, sides, tick, expected, actual)
        if previous != expected:
            changes.append([tick * 10, *expected])
        previous = expected
    return changes


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('stock', type=Path)
    parser.add_argument('elf', type=Path)
    args = parser.parse_args()
    raw = unpack_firmware(args.stock.read_bytes()).raw
    if hashlib.sha256(raw).hexdigest() != STOCK_HASH:
        parser.error('指令地址仅对应中文 8.01.49')
    elf = args.elf
    cases = {}
    for mode in (0, 1, 2, 255):
        for main_side in (0, 1):
            key = f'mode_{mode}_main_{main_side}'
            cases[key] = timeline(raw, elf, mode, 5, (0, 15), 0, 25, main_side=main_side)
    resume = {}
    for hold in (0, 1, 2, 5, 10, 11, 255):
        value = hold if 1 <= hold <= 10 else 5
        changes = timeline(raw, elf, 1, hold, (0, 15), 0, 40 + 100 * value, {13: 4, 30: 8})
        first = next(ms for ms, *_ in changes if ms > 300)
        assert first == 300 + 1000 * value
        resume[str(hold)] = first
    assert timeline(raw, elf, 1, 1, (0, 15), 0, 210, {6: 4, 191: 8})[1][0] == 60
    unmatched = timeline(raw, elf, 1, 1, (0, 15), 0, 120, {7: 4}, silence=2)
    assert any(row[0] == 1070 for row in unmatched) and all(not row[3] for row in unmatched)
    arrows = {}
    for name, index in [('memory', 5), ('vfo', 1001), ('skip_disabled_band', 9)]:
        nor = fixture()
        nor[0x1300c] = nor[0x13000] = 0
        struct.pack_into('<HH', nor, 0x15000, index, 15)
        if name == 'skip_disabled_band':
            nor[0x1c010 + 2] = 0
        # 两个按键各连续使用，辨别上一项和下一项，避免只有两个频道时的对称结果。
        replay = WeatherReplay(raw, elf, panel_layout(elf), nor)
        arrows[name] = [replay.arrow(key)['tuned_hz'] for key in (12, 13, 13, 12)]
    wx_result = {}
    if 'channels_weather' in RadioPanel(elf, fixture()).symbol:
        for name, mode, sides, enabled, ticks in [
                ('single', 0, (1014, 15), 1, 160), ('dual_mixed', 1, (1013, 15), 1, 240),
                ('dual_both', 2, (1011, 1015), 1, 120), ('wx_scan_off', 1, (1009, 0), 0, 60)]:
            wx_result[name] = [r[:3] for r in timeline(raw, elf, mode, 2, sides, enabled, ticks)]
        short = timeline(raw, elf, 0, 1, (1006, 0), 1, 100, {55: 4, 65: 8})
        assert all(not row[3] for row in short)
        alert = timeline(raw, elf, 0, 1, (1006, 0), 1, 19600, {55: 4, 92: 8})
        assert next(r[0] for r in alert if r[3]) == 850
        assert next(r[0] for r in alert if r[0] > 920 and not r[3]) == 190850
        wx_result['carrier_alert'] = [r for r in alert if r[0] in (550, 850, 920, 190850, 195850)]
        wx_result['short_carrier_silent'] = True
        ack = timeline(raw, elf, 0, 1, (1006, 0), 1, 600, {55: 4, 92: 8}, acknowledge=94)
        assert any(row[0] == 940 and not row[3] for row in ack)
        assert next(row[0] for row in ack if row[0] > 940) == 5940
        wx_result['exit_key_closes_gate_ms'] = 940
        wx_result['next_station_after_exit_ms'] = 5940
    # 用户正在编辑的侧与守候侧分离，调谐故障不会改动保存的信道。
    nor = fixture()
    nor[0x1300c] = 1
    panel = RadioPanel(elf, nor)
    before = panel.state()
    panel.frequency_read_fault = True
    panel.call('panel_poll', 10)
    assert not panel.call('bk4829_rx_hz') and not panel.call('bk4829_receiving')
    panel.frequency_read_fault = False
    panel.call('panel_poll', 110)
    assert panel.result()[1] == 1 and panel.freq == before['hz'][1]
    panel.call('panel_key', 17, 115)
    panel.call('panel_poll', 620)
    assert panel.result()[1] == 0 and panel.freq == before['hz'][0]
    panel.call('panel_key', 18, 625)
    panel.call('panel_poll', 725)
    assert panel.result()[1] == 1 and panel.state()['active'] == before['active']
    print(json.dumps({'stock_sha256': STOCK_HASH, 'mode_main_replays': cases, 'arrow_12_13_13_12_hz': arrows, 'unmatched_tone_hop_ms': 1070, 'carrier_close_ms': 300,
                      'first_retune_ms_by_reply_setting': resume, 'weather': wx_result,
                      'failed_tune_recovery_and_menu_focus': True, 'physical_radio': False}, indent=2))


if __name__ == '__main__':
    main()
