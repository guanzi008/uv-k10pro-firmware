#!/usr/bin/env python3
"""核对中文原厂和 v7 从 PTT 松手至撤功放的毫秒级 BK 写序列，以及 1750 Hz 侧键。"""
import argparse
import hashlib
import json
from pathlib import Path
import struct

from unicorn.arm_const import UC_ARM_REG_R0, UC_ARM_REG_R1, UC_ARM_REG_R2, UC_ARM_REG_R5

from compare_stock import STOCK_HASH
from fwtool import unpack_firmware
from replay_voice_tx import FactoryTx, DeviceTx, codeplug


class TimedStock(FactoryTx):
    def __init__(self, raw, nor):
        self.ms = 0
        self.events = []
        super().__init__(raw, nor, [2100] * 4)

    def delay(self, uc, address, size, ctx):
        if address == 0x0801d6ec:
            self.ms += uc.reg_read(UC_ARM_REG_R0)
        super().delay(uc, address, size, ctx)

    def write(self, uc, address, size, ctx):
        self.events.append((self.ms, uc.reg_read(UC_ARM_REG_R0), uc.reg_read(UC_ARM_REG_R1)))
        super().write(uc, address, size, ctx)


def endings(raw, elf):
    results = []
    pos = 22 * 64
    for roger in range(3):
        for tail in (0, 1, 2, 3, 4, 10, 11, 255):
            for split in (False, True):
                nor = codeplug()
                nor[0x13019], nor[0x1301a] = roger, tail
                if split:
                    nor[pos + 12] = 1
                    struct.pack_into('<I', nor, pos + 4, 60000)
                kind = (roger + tail) % 6
                nor[pos + 11] = kind
                struct.pack_into('<I', nor, pos + 44, [0, 1000, 23, 23, 0x4abcde, 0x8fde2d][kind])
                stock = TimedStock(raw, nor)
                assert stock.press()
                dev = DeviceTx(elf, nor)
                dev.ptt(True, 4, 50)
                stock.ms = 0
                stock.events.clear()
                stock.release()
                end = next(i for i, row in enumerate(stock.events) if row[1] == 0x36)
                stop_at = stock.events[end][0]
                expected = stock.events[:end]
                dev.rf_writes.clear()
                dev.ptt(False, 0, 100)
                written = []
                for ms in range(701):
                    if ms:
                        dev.call('panel_poll', ms + 100)
                    for reg, value in dev.rf_writes:
                        if reg == 0x36:
                            break
                        written.append((ms, reg, value))
                    dev.rf_writes.clear()
                    if not dev.rf_register[0x33] & 32:
                        break
                else:
                    raise AssertionError('ending remained on air')
                assert written == expected and ms == stop_at, (roger, tail, split, written, expected, ms, stop_at)
                results.append({'roger': roger, 'tail': tail, 'split': split, 'tone': kind,
                                'stock_ms_until_pa_off': stop_at, 'v7_ms_until_pa_off': ms,
                                'v7_writes_before_pa_off': len(written)})
    return results


def bursts(raw, elf):
    results = {}
    for mode in ('cancel_matrix', 'cancel_side', 'cancel_ptt', 'timeout', 'frequency_lock', 'busy_lock'):
        nor = codeplug()
        nor[0x13011] = 7
        if mode == 'frequency_lock':
            nor[0x1900a] = 2
        if mode == 'busy_lock':
            nor[22*64 + 17] = 1
        stock = TimedStock(raw, nor)
        dev = DeviceTx(elf, nor)
        dev.call('side_keys_init')
        if mode == 'busy_lock':
            stock.poll(4)
            dev.event = 4
            dev.call('panel_poll', 10)
        stock.run(0x0800c678, registers=[(UC_ARM_REG_R0, 24), (UC_ARM_REG_R1, 0), (UC_ARM_REG_R2, 0)])
        assert stock.uc.mem_read(0x200000ba, 1)[0] == 3
        stock.writes.clear()
        stock.run(0x08008a2c, 0x08008a3c, [(UC_ARM_REG_R5, 0)], max_instructions=150000)
        dev.rf_writes.clear()
        dev.call('side_key_event', 24, 1, 0, 20)
        assert not dev.rf_register[0x33] & 32
        dev.call('side_key_event', 24, 0, 0, 80)
        started = bool(dev.rf_register[0x33] & 32)
        assert started == bool(stock.radio[0x33] & 32)
        if not started:
            assert mode.endswith('_lock')
            results[mode] = 'RX'
            continue
        def from_bandwidth(writes):
            return writes[next(i for i, pair in enumerate(writes) if pair[0] == 0x43):]
        assert from_bandwidth(dev.rf_writes) == from_bandwidth(stock.writes), (dev.rf_writes, stock.writes)
        matched = len(from_bandwidth(stock.writes))
        assert stock.gate and dev.call('bk4829_receiving')
        assert dev.rf_register[0x71] == stock.radio[0x71] == 18067
        if mode == 'timeout':
            dev.call('panel_poll', 60000)
        elif mode == 'cancel_ptt':
            dev.ptt(True, 0, 120)
            dev.ptt(True, 4, 170)
        else:
            key = 14 if mode == 'cancel_matrix' else 24
            stock.run(0x080083d0, registers=[(UC_ARM_REG_R0, key), (UC_ARM_REG_R1, 1), (UC_ARM_REG_R2, 0)])
            assert not stock.radio[0x33] & 32
            assert dev.call('side_key_event', key, 1, 0, 120)
            assert dev.call('side_key_event', key, 0, 0, 180)
        assert not dev.rf_register[0x33] & 32 and dev.freq == 435550000 and not dev.call('bk4829_receiving')
        results[mode] = {'tone_word': 18067, 'matched_tx_writes': matched,
                         'returns_to_rx': True}
    return results


def interruptions(elf):
    results = {}
    for name in ('ptt_during_analog', 'matrix_during_digital', 'tot_during_tail', 'late_foreground'):
        nor = codeplug()
        nor[0x13019] = 2 if name == 'matrix_during_digital' else 1
        dev = DeviceTx(elf, nor)
        dev.ptt(True, 4, 50)
        release = 59900 if name == 'tot_during_tail' else 100
        dev.ptt(False, 0, release)
        assert dev.rf_register[0x33] & 32
        if name == 'ptt_during_analog':
            dev.ptt(True, 0, 110)
            dev.ptt(True, 4, 150)
        elif name == 'matrix_during_digital':
            assert dev.call('side_key_event', 17, 1, 0, 110)
            assert dev.call('side_key_event', 17, 0, 0, 150)
        elif name == 'tot_during_tail':
            dev.call('panel_poll', 60000)
        else:
            dev.call('panel_poll', 700)
        assert not dev.rf_register[0x33] & 32 and dev.freq == 435550000
        results[name] = 'RX'
    return results


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('stock', type=Path)
    parser.add_argument('elf', type=Path)
    args = parser.parse_args()
    raw = unpack_firmware(args.stock.read_bytes()).raw
    assert hashlib.sha256(raw).hexdigest() == STOCK_HASH
    print(json.dumps({'physical_transmission': False, 'endings': endings(raw, args.elf),
                      'burst': bursts(raw, args.elf), 'interruption': interruptions(args.elf)}, indent=2))


if __name__ == '__main__':
    main()
