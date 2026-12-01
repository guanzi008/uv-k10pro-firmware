#!/usr/bin/env python3
"""从矩阵列和独立 PC13 引脚到长按、连发、锁键保存及半秒定时的 Thumb 回放。"""
import argparse
import hashlib
import json
from pathlib import Path

from unicorn import UC_HOOK_CODE, UC_HOOK_MEM_READ, UC_HOOK_MEM_WRITE
from unicorn.arm_const import (UC_ARM_REG_LR, UC_ARM_REG_PC, UC_ARM_REG_R0, UC_ARM_REG_R1,
                               UC_ARM_REG_R2, UC_ARM_REG_R4, UC_ARM_REG_R5, UC_ARM_REG_R7)

from compare_stock import STOCK_HASH, Stock
from fwtool import unpack_firmware
from replay_arm import FRAME, Lab
from replay_startup_channels import StockStartup, fixture, supply_nor

ARGS = (UC_ARM_REG_R0, UC_ARM_REG_R1, UC_ARM_REG_R2)
ROWS = ((0x50001400, 8), (0x50000400, 4), (0x50000400, 3), (0x50000000, 14))
MATRIX = ((17, 1, 4, 7, 10), (12, 2, 5, 8, 11), (13, 3, 6, 9, 255), (18, 14, 0, 15, 16))
BUFFER = FRAME
NONE = 255


class OriginalKeys(Stock):
    def __init__(self, raw):
        super().__init__(raw)
        self.events = []
        self.uc.mem_write(0x200000d2, bytes((NONE, NONE)))
        for addr, fn in ((0x08019340, self.key), (0x0801b808, self.pc13), (0x080083d0, self.dispatch)):
            self.uc.hook_add(UC_HOOK_CODE, fn, begin=addr, end=addr)

    def key(self, uc, *_):
        uc.reg_write(UC_ARM_REG_R0, self.raw)
        uc.reg_write(UC_ARM_REG_PC, uc.reg_read(UC_ARM_REG_LR))

    def pc13(self, uc, *_):
        uc.reg_write(UC_ARM_REG_R0, int(not self.ptt))
        uc.reg_write(UC_ARM_REG_PC, uc.reg_read(UC_ARM_REG_LR))

    def dispatch(self, uc, *_):
        self.events.append(tuple(uc.reg_read(r) for r in ARGS))
        uc.reg_write(UC_ARM_REG_PC, uc.reg_read(UC_ARM_REG_LR))

    def sample(self, raw, ptt):
        self.raw, self.ptt, self.events = raw, ptt, []
        self.run(0x08008ae8)
        return self.events


class FirmwareKeys(Lab):
    def __init__(self, elf):
        super().__init__(elf)
        self.rows = set()
        for port in set(port for port, _ in ROWS):
            for offset in (0x18, 0x28):
                self.uc.hook_add(UC_HOOK_MEM_WRITE, self.row, begin=port + offset, end=port + offset)
        for port in (0x50000000, 0x50000400, 0x50000800):
            self.uc.hook_add(UC_HOOK_MEM_READ, self.columns, begin=port + 0x10, end=port + 0x10)

    def row(self, _uc, _event, addr, _size, bits, _ctx):
        for idx, (port, pin) in enumerate(ROWS):
            if addr - port in (0x18, 0x28) and bits & (1 << pin):
                if addr == port + 0x28:
                    self.rows.add(idx)
                else:
                    self.rows.discard(idx)

    def columns(self, _uc, _event, addr, _size, _value, _ctx):
        value = 0xffff
        if addr == 0x50000810:
            if self.ptt:
                value ^= 1 << 13
        elif 23 <= self.raw <= 25 and addr == 0x50000410:
            value ^= 1 << {23: 14, 24: 15, 25: 13}[self.raw]
        elif self.raw != NONE and len(self.rows) == 1:
            row = MATRIX[next(iter(self.rows))]
            if self.raw in row:
                col = row.index(self.raw)
                if col < 4 and addr == 0x50000410:
                    value ^= 1 << (15 - col)
                if col == 4 and addr == 0x50000010:
                    value ^= 1 << 8
        self.write32(addr, value)

    def read_nor(self, uc, *_):
        supply_nor(uc, self.nor)
        uc.reg_write(UC_ARM_REG_R0, 1)

    def sample(self, key, ptt):
        self.raw, self.ptt = key, ptt
        assert self.call('keypad_poll', 0, BUFFER) == 1
        raw, stable, previous, flags, raw_ptt, _ = self.uc.mem_read(BUFFER, 6)
        assert (raw, bool(raw_ptt)) == (key, ptt)
        events = []
        if flags & (4 | 8):
            events.append((21, int(bool(flags & 4)), 0))
        if flags & 2:
            events.append((previous, 0, int(bool(flags & 64))))
        if flags & (1 | 16 | 32):
            events.append((stable, 1, int(bool(flags & (16 | 32)))))
        return events


def physical(raw, elf):
    stock, v7 = OriginalKeys(raw), FirmwareKeys(elf)
    if not v7.call('keypad_init'):
        return {'keyboard_enabled': False}
    keys = list(range(19)) + [23, 24, 25]
    changes, ticks = [], 0

    def advance(key, ptt, count):
        nonlocal ticks
        for _ in range(count):
            ticks += 1
            expected = stock.sample(key, ptt)
            actual = v7.sample(key, ptt)
            assert actual == expected, (ticks, key, ptt, expected, actual)
            changes.extend([[ticks, *event] for event in actual])

    for key in keys:
        advance(key, False, 162)
        advance(NONE, False, 6)
    # 抖动、直接换键、同时触及矩阵和 PTT、尚未释放的长按。
    for key, ptt, n in ((3, False, 2), (NONE, False, 1), (5, False, 6), (17, True, 6),
                        (14, False, 2), (14, True, 3), (14, False, 130), (2, True, 6),
                        (NONE, False, 7)):
        advance(key, ptt, n)
    return {'keyboard_enabled': True, 'physical_keys': len(keys), 'ticks': ticks,
            'matching_events': len(changes),
            'long_up_timeline': [event for event in changes if event[1] == 12][:5]}


def lock_tests(raw, elf):
    candidate = FirmwareKeys(elf)
    nor = candidate.nor = fixture()
    modes = []
    for manual, auto in ((0, 0), (1, 0), (2, 1), (255, 255), (0, 1)):
        nor[0x13004], nor[0x13016] = manual, auto
        stock = StockStartup(raw)
        stock.start(nor)
        stock.run(0x0800e0a4, 0x0800e0b0, ((UC_ARM_REG_R4, 0x200023f8),))
        candidate.call('key_lock_init')
        remaining = 0x2000008b
        changed = []

        def verify():
            assert candidate.call('key_lock_active') == stock.uc.mem_read(0x200023ec, 1)[0]
            assert candidate.uc.mem_read(candidate.symbol['remaining'], 1) == stock.uc.mem_read(remaining, 1)

        verify()
        for tick in range(70):
            if tick == 15:
                # 原厂任意一次按下或释放会重新装载计数。
                stock.run(0x08008406, 0x08008412, ((UC_ARM_REG_R0, 0x200023f8),))
                candidate.call('key_lock_activity')
            idle = not 20 <= tick < 24
            stock.uc.mem_write(0x200000fa, bytes([int(not idle)]))
            stock.run(0x0800cf6a, 0x0800cf9e, ((UC_ARM_REG_R0, 0), (UC_ARM_REG_R5, 1),
                                               (UC_ARM_REG_R7, 0x200023d8)))
            before = candidate.call('key_lock_active')
            candidate.call('key_lock_half_second', idle)
            verify()
            if before != candidate.call('key_lock_active'):
                changed.append(tick)
        for addr in (0x0800e8ce, 0x08006d20):
            stock.uc.hook_add(UC_HOOK_CODE, lambda uc, *_: uc.reg_write(UC_ARM_REG_PC, uc.reg_read(UC_ARM_REG_LR)),
                              begin=addr, end=addr)
        stock.uc.mem_write(0x200000fa, b'\0')
        for _ in range(2):
            stock.run(0x080083d0, registers=zip(ARGS, (15, 1, 1)), max_instructions=40000)
            candidate.call('key_lock_activity')
            assert not candidate.call('key_lock_accept', 15, 16)
            verify()
        modes.append({'manual': manual, 'auto': auto, 'half_second_transitions': changed})
    for key in (*range(19), 21, 23, 24, 25):
        assert bool(candidate.call('key_lock_accept', key, 1)) == (key in (21, 23, 24, 25))
    return modes


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('stock', type=Path)
    ap.add_argument('elf', type=Path)
    args = ap.parse_args()
    raw = unpack_firmware(args.stock.read_bytes()).raw
    assert hashlib.sha256(raw).hexdigest() == STOCK_HASH
    print(json.dumps({'stock_app_sha256': STOCK_HASH, 'matrix_and_ptt': physical(raw, args.elf),
                      'key_lock_modes': lock_tests(raw, args.elf), 'physical_radio': False}, indent=2))


if __name__ == '__main__':
    main()
