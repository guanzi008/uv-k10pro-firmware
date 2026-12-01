#!/usr/bin/env python3
"""将 PB0 的 ADC 值送进 v7，与原厂四点环形平均、显示电压滞回和六个门限逐拍比较。"""
import argparse
from collections import deque
import hashlib
import json
from pathlib import Path
import struct

from unicorn import UC_HOOK_CODE, UC_HOOK_MEM_WRITE
from unicorn.arm_const import UC_ARM_REG_R0, UC_ARM_REG_R1, UC_ARM_REG_R3
from fwtool import unpack_firmware
from compare_stock import STOCK_HASH
from replay_arm import FRAME
from replay_startup_channels import PanelStartup, StockStartup, fixture

ADC = 0x40012400


class Gauge(PanelStartup):
    def __init__(self, elf, nor):
        super().__init__(elf)
        self.nor = nor
        self.values = deque()
        self.label = None
        self.fault = False
        self.uc.hook_add(UC_HOOK_MEM_WRITE, self.convert, begin=ADC + 8, end=ADC + 8)
        a = self.symbol['frontpanel_draw_text_at'] & ~1
        self.uc.hook_add(UC_HOOK_CODE, self.draw_label, begin=a, end=a)

    def convert(self, uc, _access, _addr, _size, value, _user):
        if value & (1 << 22):
            assert self.read32(ADC + 0x38) == 8
            if not self.fault:
                self.write32(ADC + 0x50, self.values.popleft())
                self.write32(ADC, 2)

    def draw_label(self, uc, *_):
        self.label = bytes(uc.mem_read(uc.reg_read(UC_ARM_REG_R3), 8)).split(b'\0')[0].decode()

    def update(self, values):
        self.values.extend(values)
        self.call('battery_poll')
        assert not self.values and not self.read32(ADC + 8)
        self.label = None
        self.call('battery_draw', FRAME)
        return self.label


def compare(raw, elf, levels):
    nor = fixture()
    struct.pack_into('<6H', nor, 0x20118, *levels)
    orig, cand = StockStartup(raw), Gauge(elf, nor)
    orig.nor = nor
    orig.run(0x0800ed5a, 0x0800ed7c)
    samples = list(range(levels[3] - 2, levels[3] + 2))
    orig.uc.mem_write(0x200001c2, struct.pack('<4H', *samples))
    index = 0
    events = []
    def check(values):
        orig.run(0x08005630, registers=[(UC_ARM_REG_R0, index), (UC_ARM_REG_R1, 1)])
        bar = orig.uc.mem_read(0x200000b3, 1)[0]
        cv, = struct.unpack('<H', orig.uc.mem_read(0x200001c0, 2))
        expected = 'LOW' if bar == 0 else 'HIGH' if bar == 6 else f'{cv//100}.{cv%100:02}V'
        actual = cand.update(values)
        assert actual == expected, (values, bar, cv, expected, actual)
        events.append([bar, cv, actual])
    check(samples)
    for v in ([levels[3] + d for d in (3, 9, 27, 34, 39, 45, -12)] +
              [t + delta for t in levels for delta in (-1, 0, 1)]):
        for _ in range(4):
            orig.uc.mem_write(0x200001c2 + 2 * index, struct.pack('<H', v))
            check([v])
            index = (index + 1) % 4
    cand.fault = True
    assert cand.update([]) is None
    cand.fault = False
    assert cand.update(samples) is not None
    return {'ticks_compared': len(events), 'levels': sorted({e[0] for e in events}),
            'thresholds': levels, 'sample_voltage': events[0][2]}


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('stock', type=Path)
    ap.add_argument('elf', type=Path)
    ap.add_argument('nor', type=Path, nargs='?')
    args = ap.parse_args()
    raw = unpack_firmware(args.stock.read_bytes()).raw
    assert hashlib.sha256(raw).hexdigest() == STOCK_HASH
    report = [compare(raw, args.elf, (1100, 1400, 1600, 1950, 2285, 2600))]
    if args.nor:
        report.append(compare(raw, args.elf, struct.unpack_from('<6H', args.nor.read_bytes(), 0x20118)))
    assert Gauge(args.elf, fixture()).update([]) is None
    print(json.dumps({'stock_sha256': STOCK_HASH, 'models': report,
                      'adc_timeout_recovery': True, 'physical_voltage_measured': False}, indent=2))


if __name__ == '__main__':
    main()
