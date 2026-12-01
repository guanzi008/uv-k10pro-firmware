#!/usr/bin/env python3
"""用中文原厂实际 SysTick、VOX IRQ、状态分派和 v7 的 BK 三线交换对照语音起落沿。"""
import argparse
import hashlib
import json
import struct
from pathlib import Path

from compare_stock import STOCK_HASH
from fwtool import unpack_firmware
from replay_tx_signals import TimedStock
from replay_voice_tx import DeviceTx, codeplug


def setup(enabled=True, policy=0):
    nor = codeplug()
    nor[0x13005:0x13007] = bytes([enabled, 5])
    nor[0x19002] = policy
    struct.pack_into('<H', nor, 0x20132, 50)
    struct.pack_into('<H', nor, 0x2014a, 90)
    return nor


def differential(raw, elf, events, enabled=True, policy=0, watch=False):
    nor = setup(enabled, policy)
    if watch:
        nor[0x1300c] = 1
    original = TimedStock(raw, nor)
    device = DeviceTx(elf, nor)
    device.call('side_keys_init')
    old_expected = old_actual = False
    edges = []
    tail_off = 0
    for now in range(10, 3600, 10):
        original.run(0x0801c15c)
        original.run(0x0800cb68, 0x0800cb80)
        event = events.get(now, 0)
        if event:
            original.irq([1, 0], [event])
        original.ms = now
        original.events.clear()
        # 原厂主循环仅在“声控开”时调用本段；RF IRQ 独立于此条件。
        if enabled:
            original.run(0x08012e50, max_instructions=180000)
        state = original.uc.mem_read(0x2000019a, 1)[0] == 1
        if old_expected and not state:
            tail_off = next(t for t, reg, word in original.events if reg == 0x36)
        expected = state or now < tail_off
        device.event = event
        device.call('panel_poll', now)
        actual = bool(device.rf_register[0x33] & 32)
        assert expected == actual, (now, state, tail_off, device.notice(), device.rf_writes[-5:])
        if old_actual != actual:
            edges.append([now, actual])
        old_actual, old_expected = actual, state
    return edges


def safety(elf):
    result = {}
    for case in ('pc13', 'menu', 'carrier', 'invalid_irq', 'timeout', 'receiver', 'no_boot_release', 'bad_battery'):
        nor = setup()
        # 本项跨越 60 秒检验语音联锁，接收机连续工作。省电窗口的 VOX IRQ 另有逐拍对照。
        nor[0x1300b] = 0
        dev = DeviceTx(elf, nor, initial_release=case != 'no_boot_release')
        dev.call('side_keys_init')
        if case == 'menu':
            dev.call('panel_key', 17, 5)
        if case == 'receiver':
            dev.call('panel_key', 17, 1)
            dev.call('panel_key', 13, 2)
        if case == 'bad_battery':
            dev.voltages = [1499] * 4
        dev.event = 20 if case == 'carrier' else 16
        dev.call('panel_poll', 10)
        dev.call('panel_poll', 210)
        if case in ('invalid_irq', 'timeout', 'pc13'):
            assert dev.on()
            if case == 'invalid_irq':
                dev.event = 0xffff
                dev.call('panel_poll', 220)
            elif case == 'timeout':
                dev.call('panel_poll', 60000)
            else:
                dev.ptt(True, 4, 220)
                dev.ptt(False, 0, 230)
            # 持续开门、重复高沿都不能复发。必须先出现独立低沿。
            dev.event = 16
            dev.call('panel_poll', 61000)
            dev.call('panel_poll', 61200)
            assert not dev.on()
            dev.event = 32
            dev.call('panel_poll', 61300)
            dev.event = 16
            dev.call('panel_poll', 61400)
            dev.call('panel_poll', 61600)
            assert dev.on()
            result[case] = 'cut_and_requires_new_voice'
        else:
            assert not dev.on() and not any(r == 0x36 and v > 255 for r, v in dev.rf_writes)
            result[case] = 'no_pa'
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('stock', type=Path)
    parser.add_argument('elf', type=Path)
    args = parser.parse_args()
    raw = unpack_firmware(args.stock.read_bytes()).raw
    assert hashlib.sha256(raw).hexdigest() == STOCK_HASH
    cases = {
        'one_syllable': ({10: 16, 510: 32},),
        'pulse_190ms': ({10: 16, 200: 32},),
        'restart_open_debounce': ({10: 16, 150: 16, 800: 32},),
        'short_voice_during_hang': ({10: 16, 410: 32, 610: 16, 800: 32},),
        'qualified_voice_during_hang': ({10: 16, 410: 32, 610: 16, 820: 32},),
        'disabled': ({10: 16, 510: 32}, False),
        'machine_inhibits': ({10: 16, 510: 32}, True, 1),
        'dual_watch_voice': ({10: 16, 510: 32}, True, 0, True),
        'both_irq_bits': ({10: 48, 510: 32},),
    }
    result = {name: differential(raw, args.elf, *args_) for name, args_ in cases.items()}
    print(json.dumps({'physical_transmission': False, 'time_unit': 'ms',
                      'tick_comparisons': len(cases) * 359, 'pa_edges': result,
                      'interlocks': safety(args.elf)}, indent=2))


if __name__ == '__main__':
    main()
