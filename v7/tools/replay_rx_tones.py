#!/usr/bin/env python3
"""中文 8.01.49 接收亚音字段、BK4829 寄存器、载波指示与 PA6 门控对照。"""
import argparse
import hashlib
import json
from pathlib import Path
import struct

from unicorn import UC_HOOK_CODE, UC_HOOK_MEM_WRITE
from unicorn.arm_const import UC_ARM_REG_LR, UC_ARM_REG_PC, UC_ARM_REG_R0, UC_ARM_REG_R1, UC_ARM_REG_R4, UC_ARM_REG_R6, UC_ARM_REG_R7
from compare_stock import STOCK_HASH
from fwtool import unpack_firmware
from replay_squelch import PanelSquelch, StockSquelch
from replay_startup_channels import fixture


def channel_input(kind, value, reverse=False, offset=0, mode=0, vfo=False, tail=0, level=0):
    nor = fixture()
    index = 1004 if vfo else 0
    struct.pack_into('<2H', nor, 0x15000, index, index)
    nor[0x13000] = nor[0x1300c] = 0
    nor[0x1301b] = tail
    base = 0x10280 if vfo else 0
    nor[base + 0x12] = int(reverse)
    nor[0x20000:0x200a8] = bytes([2] * 168)
    nor[base + 0x17] = level
    nor[base + 0x15] = mode
    nor[base + 0x0c] = 0 if not offset else (1 if offset > 0 else 2)
    struct.pack_into('<I', nor, base + 4, abs(offset))
    # 给另一组赋不同的有效码，以便发现反向对应关系错误。
    nor[base + 0x0a:base + 0x0c] = bytes((4, kind) if reverse else (kind, 4))
    struct.pack_into('<2I', nor, base + 0x28, *((0x24680, value) if reverse else (value, 0x24680)))
    return nor


class Original(StockSquelch):
    def __init__(self, raw, nor):
        super().__init__(raw)
        for addr, length in ((0x40000000, 0x30000), (0x50000000, 0x2000), (0xe000e000, 0x1000)):
            self.uc.mem_map(addr, length)
        self.uc.hook_add(UC_HOOK_CODE, self.delay, begin=0x0801d6fc, end=0x0801d6fc)
        self.gate = False
        self.uc.hook_add(UC_HOOK_MEM_WRITE, self.audio, begin=0x50000018, end=0x50000028)
        self.radio = dict.fromkeys(range(128), 0)
        self.start(nor)
        ptr, = struct.unpack('<I', self.uc.mem_read(0x20000184, 4))
        self.uc.mem_write(0x20000188, struct.pack('<I', ptr))
        self.uc.mem_write(0x20000198, bytes(3))
        self.uc.mem_write(0x20000172, b'\xff')  # 使用本信道，不覆盖解码类型
        self.writes.clear()
        self.run(0x080067e8, 0x080068d0, ((UC_ARM_REG_R4, ptr + 96), (UC_ARM_REG_R6, ptr),
                                           (UC_ARM_REG_R7, ptr + 64)))
        self.tone_writes = list(self.writes)
        self.run(0x08010274, 0x08010294)
        self.tone_type = self.uc.mem_read(0x200001b6, 1)[0]
        self.run(0x08006774, 0x080067c2, ((UC_ARM_REG_R6, ptr), (UC_ARM_REG_R4, ptr + 96)))
        self.hz = ((self.radio[0x39] << 16) | self.radio[0x38]) * 10

    def audio(self, _uc, _op, addr, _width, value, _user):
        if value & 64 and addr in (0x50000018, 0x50000028):
            self.gate = addr == 0x50000018

    def service(self):
        # 空闲、载波锁定、接收这三种调度状态在不同的主循环轮次处理。
        for _ in range(2):
            self.run(0x0800d790)
        return bool(self.radio[0x33] & 16), self.gate


class Candidate(PanelSquelch):
    def gate(self):
        # 载波存在时 REG33 可亮，同时 PA6 仍等待正确亚音。
        return bool(self.rf_register[0x33] & 16), self.pa6[-1]


def compare_profile(raw, elf, kind, value, **options):
    nor = channel_input(kind, value, **options)
    stock = Original(raw, nor)
    panel = Candidate(elf, nor)
    end = max(i for i, pair in enumerate(panel.rf_writes) if pair[0] == 0x3f) + 1
    actual = panel.rf_writes[end - len(stock.tone_writes):end]
    assert actual == stock.tone_writes, (kind, value, options, actual, stock.tone_writes)
    assert panel.freq == stock.hz, (kind, value, options, stock.hz, panel.freq)
    return stock, panel


def compare_events(stock, panel, split=False):
    now = 100
    found, lost = (0x40, 0x80) if stock.tone_type == 1 else (0x100, 0x200)
    def event(bits, expected, quality=1):
        nonlocal now
        now += 10
        statuses = [1] + ([quality << 14] if bits & 0x100 else [])
        stock.irq(statuses + [0], [bits])
        original = stock.service()
        actual = panel.irq(statuses, [bits], [now])
        assert expected == original == actual, (now, hex(bits), expected, original, actual)

    event(4, (True, False))
    if found == 0x100:
        for polarity in (0, 2, 3):
            event(found, (True, False), polarity)
    event(found, (True, True))
    event(lost, (not split, not split))
    if split:
        return
    # 同频丢码至 99 个 SysTick 仍保持。及时收回正确码会取消超时。
    for _ in range(99):
        stock.run(0x0801c15c)
    now += 990
    assert stock.service() == panel.irq([0], [], [now]) == (True, True)
    event(found, (True, True))
    event(lost, (True, True))
    for _ in range(100):
        stock.run(0x0801c15c)
    now += 1000
    assert stock.service() == panel.irq([0], [], [now]) == (False, False)
    event(found, (False, False))
    event(4, (True, True))
    event(8, (False, False))
    event(4 | found | lost, (True, False))
    # 手动监听放行当前信道，解除后继续执行亚音条件。
    assert panel.monitor() == (True, True)
    assert panel.monitor() == (True, False)


def compare_tail(raw, elf, kind, setting, level):
    stock, panel = compare_profile(raw, elf, kind, 1000 if kind == 1 else 0o23, tail=setting, level=level)
    now = 0
    def event(bits, expected):
        nonlocal now
        now += 10
        statuses = [1] + ([0x4000] if bits & 0x100 else [])
        stock.irq(statuses + [0], [bits])
        assert stock.service() == panel.irq(statuses, [bits], [now]) == expected

    event(4, (True, kind == 0))
    if kind:
        event(0x40 if kind == 1 else 0x100, (True, True))
    armed = setting != 0 and (kind != 0 or level != 0)
    event(0x400 if kind == 1 else 0x40, (True, not armed))
    for ticks in (39, 1):
        for _ in range(ticks):
            stock.run(0x0801c15c)
        now += ticks * 10
        expected = (True, True) if not armed else (ticks == 39, False)
        assert stock.service() == panel.irq([0], [], [now]) == expected


def digital_codes(raw, elf):
    """全部 512 个普通码和反码均核对有序的两次 REG08 写入。"""
    nor = channel_input(2, 0)
    stock, panel = Original(raw, nor), Candidate(elf, nor)
    writes = []
    # 已在正常信道流程逐位核对三线总线。穷举校验位时截取实际驱动写寄存器入口。
    def write(uc, _addr, _size, _user):
        writes.append((uc.reg_read(UC_ARM_REG_R0), uc.reg_read(UC_ARM_REG_R1)))
        uc.reg_write(UC_ARM_REG_PC, uc.reg_read(UC_ARM_REG_LR))
    addr = panel.symbol['write_register'] & ~1
    panel.uc.hook_add(UC_HOOK_CODE, write, begin=addr, end=addr)
    for kind in (2, 3):
        for value in range(512):
            stock.writes.clear()
            stock.run(0x0800680c, 0x08006832, ((UC_ARM_REG_R0, kind), (UC_ARM_REG_R1, value)))
            writes.clear()
            panel.call('bk4829_squelch_start', 435000000, 0, (kind << 24) | value, 0)
            assert writes[:4] == stock.writes, (kind, value, writes[:4], stock.writes)
    return 1024


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('stock', type=Path)
    parser.add_argument('elf', type=Path)
    args = parser.parse_args()
    raw = unpack_firmware(args.stock.read_bytes()).raw
    if hashlib.sha256(raw).hexdigest() != STOCK_HASH:
        parser.error('需要中文 8.01.49 的归档应用')
    samples = {
        0: [0, 999], 1: [599, 600, 670, 1000, 2541, 2600, 2601, 0xffffffff],
        2: [0, 0o23, 0o754, 511, 512], 3: [0, 0o23, 511, 512],
        4: [0, 0x123456, 0x7fffff, 0x800000],
        5: [0, 0xabcdef, 0xffffff, 0x1000000], 6: [0], 255: [0xffffffff]}
    cases = 0
    for kind, values in samples.items():
        for value in values:
            compare_profile(raw, args.elf, kind, value)
            cases += 1
    for vfo in (False, True):
        for offset in (60000, -60000, 0):
            for mode in range(4):
                compare_profile(raw, args.elf, 2, 0o23, reverse=True, offset=offset, vfo=vfo, mode=mode)
                cases += 1
    for kind, value in ((1, 1000), (2, 0o23), (3, 0o23), (4, 0x123456), (5, 0xabcdef)):
        for offset in (0, 60000):
            stock, panel = compare_profile(raw, args.elf, kind, value, offset=offset)
            compare_events(stock, panel, bool(offset))
    tail_cases = 0
    for kind in range(6):
        for setting in (0, 1, 0xff):
            for level in (0, 4):
                compare_tail(raw, args.elf, kind, setting, level)
                tail_cases += 1
    codes = digital_codes(raw, args.elf)
    print(json.dumps({'stock_sha256': STOCK_HASH, 'channel_and_vfo_profiles': cases,
                      'exhaustive_normal_and_inverted_dcs_codes': codes,
                      'carrier_audio_state_machine_sequences': 10,
                      'same_frequency_loss_ticks': 100, 'split_frequency_loss_ticks': 0,
                      'tail_suppression_sequences': tail_cases, 'tail_mute_ticks': 40,
                      'dcs_status_values': [0, 1, 2, 3], 'hardware_capture': False}, indent=2))


if __name__ == '__main__':
    main()
