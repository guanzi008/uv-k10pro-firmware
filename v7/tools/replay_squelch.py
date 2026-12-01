#!/usr/bin/env python3
"""比较中文 8.01.49 与 v7 的接收静噪校准、事件和手动监听。"""
import argparse
from collections import deque
import hashlib
import json
from pathlib import Path
import struct

from unicorn import UC_HOOK_CODE, UC_HOOK_MEM_WRITE
from unicorn.arm_const import (
    UC_ARM_REG_LR, UC_ARM_REG_PC, UC_ARM_REG_R0, UC_ARM_REG_R1, UC_ARM_REG_R2,
    UC_ARM_REG_R4,
)

from compare_stock import POINTER, STACK, STATE, STOCK_HASH
from fwtool import unpack_firmware
from replay_arm import Lab
from replay_startup_channels import StockStartup, fixture

# 各固定校准段的段内样例，最后一项在表外且仍可由 BK 接收。
FREQUENCIES = [55000000, 119000000, 145000000, 245000000, 360000000, 435000000, 490000000, 900000000]
THRESHOLD_REGS = (0x70, 0x4d, 0x4e, 0x4f, 0x78, 0x37, 0x30, 0x30)


class StockSquelch(StockStartup):
    def __init__(self, raw):
        super().__init__(raw)
        self.uc.hook_add(UC_HOOK_CODE, self.delay, begin=0x0801d6ec, end=0x0801d6ec)
        self.delays = []
        self.reads = []
        self.pending = {}

    def delay(self, uc, _addr, _size, _context):
        self.delays.append(uc.reg_read(UC_ARM_REG_R0))
        uc.reg_write(UC_ARM_REG_PC, uc.reg_read(UC_ARM_REG_LR))

    def read(self, uc, address, size, context):
        reg = uc.reg_read(UC_ARM_REG_R0)
        if reg in self.pending:
            uc.reg_write(UC_ARM_REG_R0, self.pending[reg].popleft())
            uc.reg_write(UC_ARM_REG_PC, uc.reg_read(UC_ARM_REG_LR))
        else:
            super().read(uc, address, size, context)

    def read_settings(self, uc, _address, _size, _context):
        addr, dest, size = (uc.reg_read(r) for r in (UC_ARM_REG_R0, UC_ARM_REG_R1, UC_ARM_REG_R2))
        self.reads.append((addr, size))
        uc.mem_write(dest, bytes(self.nor[addr:addr + size]))
        uc.reg_write(UC_ARM_REG_PC, uc.reg_read(UC_ARM_REG_LR))

    def profile(self, hz, raw_level):
        self.uc.mem_write(STACK + 27, bytes([raw_level]))
        self.run(0x0800f0a6, 0x0800f0b2, ((UC_ARM_REG_R4, STATE),))
        self.uc.mem_write(STATE + 0x58, struct.pack('<I', POINTER))
        self.uc.mem_write(POINTER, struct.pack('<I', hz // 10))
        self.reads.clear()
        self.run(0x0800572c, 0x080057b2, ((UC_ARM_REG_R0, STATE),))
        self.writes.clear()
        self.run(0x080068d0, 0x080068e4, ((UC_ARM_REG_R4, STATE + 0x60),))
        assert tuple(r for r, _ in self.writes) == THRESHOLD_REGS
        return list(self.writes)

    def irq(self, statuses, events):
        self.pending = {0x0c: deque(statuses), 2: deque(events)}
        self.run(0x08008108)
        assert not any(self.pending.values())
        self.pending.clear()
        return bool(self.radio[0x33] & 0x10)


class PanelSquelch(Lab):
    def __init__(self, elf, nor=None):
        super().__init__(elf)
        if nor is None:
            nor = fixture()
            struct.pack_into('<2H', nor, 0x15000, 0, 0)
            nor[0x13000] = nor[0x1300c] = 0  # 静噪专项固定 A 侧，关闭双守候轮询。
        self.nor = nor
        self.pending = {}
        self.read_error = False
        self.pa6 = []
        self.uc.hook_add(UC_HOOK_MEM_WRITE, self.gate_write, begin=0x50000018, end=0x50000028)
        self.call('panel_init')

    def gate_write(self, _uc, _kind, address, _width, value, _context):
        if address in (0x50000018, 0x50000028) and value & 64:
            self.pa6.append(address == 0x50000018)

    def gate(self):
        state = bool(self.rf_register[0x33] & 0x10)
        assert self.pa6[-1] == state
        return state

    def read_nor(self, uc, address, size, context):
        addr, dest, count = (uc.reg_read(r) for r in (UC_ARM_REG_R0, UC_ARM_REG_R1, UC_ARM_REG_R2))
        self.nor_reads.append((addr, count))
        ok = not (self.read_error and 0x20000 <= addr < 0x200a8)
        if ok:
            uc.mem_write(dest, bytes(self.nor[addr:addr + count]))
        uc.reg_write(UC_ARM_REG_R0, int(ok))
        self.skip_delay(uc, address, size, context)

    def rf_serial_in(self, uc, access, addr, size, value, user):
        reg = self.rf_command & 0x7f
        if self.rf_bits == 9 and reg in self.pending:
            self.rf_register[reg] = self.pending[reg].popleft()
        super().rf_serial_in(uc, access, addr, size, value, user)

    def select(self, hz, level):
        struct.pack_into('<I', self.nor, 0, hz // 10)
        self.nor[0x17] = level
        self.rf_writes.clear()
        self.nor_reads.clear()
        self.call('panel_key', 1, 0)
        self.call('panel_key', 17, 0)
        if not self.frequency_read_fault:
            assert self.freq == hz
        return list(self.rf_writes)

    def irq(self, statuses, events, times):
        self.pending = {0x0c: deque(statuses), 2: deque(events)}
        for now in times:
            self.call('panel_poll', now)
        assert not any(self.pending.values())
        self.pending.clear()
        self.rf_register[0x0c] = 0
        return self.gate()

    def monitor(self):
        self.call('panel_key', 17, 0)
        self.call('panel_key', 8, 0)
        return self.gate()


def check_receive_state(raw, panel):
    stock = StockSquelch(raw)
    for addr, length in ((0x40000000, 0x30000), (0x50000000, 0x2000), (0xe000e000, 0x1000)):
        stock.uc.mem_map(addr, length)
    stock.uc.hook_add(UC_HOOK_CODE, stock.delay, begin=0x0801d6fc, end=0x0801d6fc)
    writes = []

    def pa6(_uc, _kind, address, _size, value, _ctx):
        if address in (0x50000018, 0x50000028) and value & 64:
            writes.append(address == 0x50000018)

    stock.uc.hook_add(UC_HOOK_MEM_WRITE, pa6, begin=0x50000018, end=0x50000028)
    stock.run(0x08019280)
    for offset, shift, mask, expected in ((0, 12, 3, 1), (4, 6, 1, 0), (8, 12, 3, 3), (12, 12, 3, 1)):
        addr = 0x50000000 + offset
        assert struct.unpack('<I', stock.uc.mem_read(addr, 4))[0] >> shift & mask == expected
        assert panel.read32(addr) >> shift & mask == expected
    assert not writes and panel.pa6 == [False]
    panel.select(FREQUENCIES[5], 3)
    assert stock.start(panel.nor)['tuned_hz'] == panel.freq
    stock.radio.update(dict.fromkeys(range(128), 0))
    # 使用开机加载的活动侧，进入无扫描、无亚音的静候状态。
    stock.uc.mem_write(0x20000188, bytes(stock.uc.mem_read(0x20000184, 4)))
    stock.uc.mem_write(0x20000198, bytes(3))
    stock.uc.mem_write(0x200001b6, bytes(1))
    states = [0]
    for now, event, expected, turns in ((10, 4, True, 2), (20, 8, False, 1)):
        assert stock.irq([1, 0], [event]) == expected
        for _ in range(turns):
            stock.run(0x0800d790)
            states.append(stock.uc.mem_read(0x2000019a, 1)[0])
        assert panel.irq([1], [event], [now]) == expected
    assert states == [0, 3, 4, 0] and writes == panel.pa6[-2:] == [True, False]
    return states


def check_profiles(stock, panel, calibration):
    stock.nor = panel.nor
    panel.nor[0x20000:0x200a8] = calibration
    for band, hz in enumerate(FREQUENCIES):
        addr = 0x20000 + 24 * (5 if band == 7 else band)
        for level in (*range(10), 10, 255):
            expected = stock.profile(hz, level)
            assert stock.reads == [(addr, 24)]
            writes = panel.select(hz, level)
            assert writes[-8:] == expected, (hz, level, expected, writes)
            if level:
                assert (addr, 12) in panel.nor_reads
            assert panel.rf_register[0x3f] & 12 == 12


def check_events(stock, panel):
    # 建立普通接收、无额外信令业务的原厂运行上下文。状态机的 REG02 读取在
    # “写零取锁存”后由队列送出，不能用普通可读写 RAM 替代该寄存器。
    stock.uc.mem_write(0x20000188, struct.pack('<I', STATE))
    stock.uc.mem_write(STATE + 0x74, b'\0')
    shadow = panel.rf_register[0x33] & ~0x10
    stock.uc.mem_write(0x20000050, struct.pack('<H', shadow))
    stock.radio[0x33] = shadow
    for i, (status, event, expected) in enumerate(((0, 0, False), (1, 4, True), (3, 8, True),
                                                  (1, 8, False), (1, 12, False), (3, 12, True))):
        assert stock.irq([status, 0] if status else [0], [event] if status else []) == expected
        assert panel.irq([status], [event] if status else [], [10 * (i + 1)]) == expected
        assert panel.rf_register[0x33] & ~0x10 == shadow
    # REG02 第一次为空时，原厂等 180 ms。v7 在等待期间仍可服务主屏。
    assert stock.irq([1, 1, 0], [0, 8]) is False
    assert 180 in stock.delays
    assert panel.irq([1], [0], [70, 249]) is True
    assert panel.irq([1], [8], [250]) is False
    assert panel.monitor() is True
    assert panel.irq([1], [4], [260]) is True
    assert panel.monitor() is True   # 放开手动监听时仍保留本频道的开启状态。
    assert panel.irq([1], [8], [270]) is False
    # 通信故障闭合自动输出。先从有效事件重新打开，再分别断开状态或事件读取。
    for status, events in ((0xffff, []), (1, [0xffff])):
        assert panel.irq([1], [4], [280]) is True
        assert panel.irq([status], events, [290]) is False
        panel.select(FREQUENCIES[2], 3)
    # 换台时还锁存着上个频率的开门事件；确认重新使能前已屏蔽、清空。
    panel.pending = {0x0c: deque((1, 0))}
    writes = panel.select(FREQUENCIES[5], 4)
    assert not panel.pending[0x0c]
    panel.pending.clear()
    assert writes.index((0x3f, 0)) < writes.index((2, 0)) < writes.index((0x3f, 0xcc))
    assert not panel.rf_register[0x33] & 0x10
    if 'bk4829_begin_sweep' in panel.symbol:
        assert panel.irq([1], [4], [295])
        panel.call('panel_key', 17, 300)
        panel.call('panel_key', 1, 308)
        assert panel.call('receiver_active') and panel.rf_register[0x3f] == 0 and not panel.gate()
        panel.call('panel_key', 18, 316)
        assert panel.freq == FREQUENCIES[5] and panel.rf_register[0x3f] == 0xcc
    for failure in ('nor_io', 'erased', 'irq_stuck'):
        panel.read_error = failure == 'nor_io'
        panel.nor[0x20078:0x20084] = bytes([255 if failure == 'erased' else 7] * 12)
        if failure == 'irq_stuck':
            panel.pending = {0x0c: deque([1] * 9)}
        panel.select(FREQUENCIES[5], 4)
        assert panel.rf_register[0x3f] == 0 and not panel.rf_register[0x33] & 0x10
        assert panel.monitor() and not panel.monitor()
        assert all(not q for q in panel.pending.values())
        panel.pending.clear()
    panel.rf_register[0x0c] = 0  # 锁存恢复，换台后重新允许普通接收。
    panel.select(FREQUENCIES[5], 4)
    assert panel.irq([1], [4], [300])
    panel.frequency_read_fault = True
    panel.select(FREQUENCIES[2], 4)
    assert panel.call('bk4829_rx_hz') == 0 and panel.rf_register[0x3f] == 0
    assert not panel.gate() and not panel.monitor()
    assert not panel.irq([], [], [310])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('stock', type=Path)
    parser.add_argument('elf', type=Path)
    parser.add_argument('nor', type=Path, nargs='?', help='可选，含设备静噪校准的 NOR 原始备份')
    args = parser.parse_args()
    raw = unpack_firmware(args.stock.read_bytes()).raw
    if hashlib.sha256(raw).hexdigest() != STOCK_HASH:
        parser.error('需要中文 8.01.49 的原厂应用')
    stock, panel = StockSquelch(raw), PanelSquelch(args.elf)
    # 每个频段和基数/步长均不同，覆盖加法截断和噪声阈值 127 的上限。
    synthetic = bytes((3 + i * 19) & 255 for i in range(168))
    panel.nor[0x20000:0x200a8] = synthetic
    states = check_receive_state(raw, panel)
    check_profiles(stock, panel, synthetic)
    samples = {'synthetic': 96}
    if args.nor:
        with args.nor.open('rb') as stream:
            stream.seek(0x20000)
            calibration = stream.read(168)
        if len(calibration) != 168:
            parser.error('快照缺少 0x20000 起的 168 字节校准表')
        check_profiles(stock, panel, calibration)
        samples['device_snapshot'] = 96
    check_events(stock, panel)
    print(json.dumps({'stock_sha256': STOCK_HASH, 'frequency_cases_hz': FREQUENCIES,
                      'profile_comparisons': samples, 'event_transitions': 6,
                      'stock_rx_states': states, 'pa6_open_close': [True, False],
                      'empty_latch_retry_ms': 180, 'switch_discards_old_latch': True,
                      'feature_exit_restores_irq': True if 'bk4829_begin_sweep' in panel.symbol else None,
                      'failed_retune_closes_outputs': True,
                      'manual_monitor_on_calibration_failure': True, 'physical_radio': False}, indent=2))


if __name__ == '__main__':
    main()
