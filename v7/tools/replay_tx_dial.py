#!/usr/bin/env python3
"""中文 8.01.49 的实际按键分派与 v7 的手拨 DTMF / 五音逐寄存器、逐时刻比较。"""
import argparse
import hashlib
import json
import struct
from pathlib import Path

from unicorn import UC_HOOK_CODE, UC_HOOK_MEM_READ, UC_HOOK_MEM_WRITE
from unicorn.arm_const import UC_ARM_REG_R0, UC_ARM_REG_R1, UC_ARM_REG_R2, UC_ARM_REG_LR
from compare_stock import STOCK_HASH
from fwtool import unpack_firmware
from replay_tx_signals import TimedStock
from replay_voice_tx import DeviceTx, codeplug
from replay_keypad import FirmwareKeys, ROWS, NONE


def physical(elf):
    """让真实 main 读取矩阵 GPIO 和 PC13，以发往 BK 的音调字判断复合按键。"""
    dev = DeviceTx(elf, codeplug(), initial_release=False)
    if not dev.call('keypad_init'):
        return {'keypad_enabled': False}
    class Matrix:
        rows, raw, ptt, write32 = set(), NONE, False, dev.write32
    matrix = Matrix()
    for port, _pin in set(ROWS):
        for offset in (0x18, 0x28):
            def row(*args):
                FirmwareKeys.row(matrix, *args)
            dev.uc.hook_add(UC_HOOK_MEM_WRITE, row, begin=port + offset, end=port + offset)
    matrix_active = False
    has_return = False
    def enter(uc, *_):
        nonlocal matrix_active, has_return
        matrix_active = True
        if not has_return:
            addr = uc.reg_read(UC_ARM_REG_LR) & ~1
            uc.hook_add(UC_HOOK_CODE, leave, begin=addr, end=addr)
            has_return = True
    def leave(*_):
        nonlocal matrix_active
        matrix_active = False
    def columns(uc, kind, addr, size, value, ctx):
        if matrix_active or addr == 0x50000810:
            FirmwareKeys.columns(matrix, uc, kind, addr, size, value, ctx)
    addr = dev.symbol['keypad_poll'] & ~1
    dev.uc.hook_add(UC_HOOK_CODE, enter, begin=addr, end=addr)
    for port in (0x50000000, 0x50000400, 0x50000800):
        dev.uc.hook_add(UC_HOOK_MEM_READ, columns, begin=port+16, end=port+16)
    def stub(name, fn):
        def run(uc, *args):
            uc.reg_write(UC_ARM_REG_R0, fn())
            dev.skip_delay(uc, *args)
        addr = dev.symbol[name] & ~1
        dev.uc.hook_add(UC_HOOK_CODE, run, begin=addr, end=addr)
    for name, result in [('spi_nor_init', 0), ('display_init', 1), ('startup_screen_draw', 1),
                         ('display_present', 1), ('display_set_backlight', 1)]:
        stub(name, lambda result=result: result)
    now = 0
    states = []
    def tick():
        nonlocal now
        pa = bool(dev.rf_register[0x33] & 32)
        tone = pa and dev.rf_register[0x30] == 0xc3fa and dev.rf_register[0x50] == 0x3b18
        state = (pa, (dev.rf_register[0x71], dev.rf_register[0x72]) if tone else None)
        if not states or states[-1][1:] != state:
            states.append((now, *state))
        if now >= 1600:
            dev.uc.emu_stop()
            return 0
        now += 10
        matrix.ptt = 100 <= now < 220 or 350 <= now < 1150
        matrix.raw = 5 if 100 <= now < 220 or 350 <= now < 510 else 3 if 650 <= now < 910 else NONE
        dev.write32(dev.symbol['milliseconds'], now)
        return 0
    stub('hal_idle', tick)
    dev.uc.emu_start(dev.symbol['main'] | 1, 0, timeout=15000000, count=20000000)
    assert states == [(0,False,None), (390,True,None), (740,True,(7196,15249)),
                      (950,True,None), (1500,False,None)], states
    return {'keypad_enabled': True, 'pa_and_tone_transitions_ms': states}


def keys(raw, elf, five, sidetone, profile=0, *, cw=False):
    nor = codeplug()
    nor[22 * 64 + 0x15] = 3 if cw else 0
    nor[22 * 64 + 0x3c] = five
    nor[22 * 64 + 0x0f] = 5
    nor[0x19003], nor[0x1302b], nor[0x13052] = 1, sidetone, profile
    struct.pack_into('<15H', nor, 0x130d8, *range(351, 3352, 211))
    stock = TimedStock(raw, nor)
    stock.run(0x0800dfb4, 0x0800dfd0, max_instructions=800000)
    assert stock.press()
    dev = DeviceTx(elf, nor)
    dev.ptt(True, 4, 50)
    assert dev.on()
    total = 0
    for key in range(17):
        for down in (1, 0):
            stock.ms = 0
            stock.events.clear()
            stock.run(0x080083d0, registers=((UC_ARM_REG_R0, key), (UC_ARM_REG_R1, down),
                      (UC_ARM_REG_R2, 0)), max_instructions=200000)
            dev.rf_writes.clear()
            now = 100 + 200 * key + (0 if down else 100)
            dev.call('panel_ptt_digit', key, down, now)
            actual = [(0, r, w) for r, w in dev.rf_writes]
            if down:
                for dt in (49, 50):
                    dev.rf_writes.clear()
                    dev.call('panel_poll', now + dt)
                    actual.extend((dt, r, w) for r, w in dev.rf_writes)
            assert actual == stock.events, (five, sidetone, profile, key, down, stock.events, actual)
            assert bool(dev.call('bk4829_receiving')) == stock.gate
            total += len(actual)
    return total


def interruptions(elf):
    result = {}
    for scenario in ('no_ptt', 'releasing_during_prepare', 'timeout', 'end_while_digit', 'other_release'):
        dev = DeviceTx(elf, codeplug())
        if scenario != 'no_ptt':
            dev.ptt(True, 4, 50)
        dev.call('panel_ptt_digit', 3, True, 100)
        if scenario == 'no_ptt':
            assert not dev.on() and dev.rf_register[0x70] == 0
        elif scenario == 'releasing_during_prepare':
            dev.call('panel_ptt_digit', 3, False, 119)
            dev.call('panel_poll', 151)
            assert dev.rf_register[0x70] == 0 and dev.on()
        elif scenario == 'other_release':
            dev.call('panel_ptt_digit', 2, False, 119)
            dev.call('panel_poll', 150)
            assert dev.rf_register[0x71] == 7196 and dev.rf_register[0x72] == 15249
        elif scenario == 'timeout':
            dev.call('panel_poll', 60000)
            assert not dev.rf_register[0x33] & 32 and dev.rf_register[0x70] == 0
        else:
            dev.call('panel_poll', 150)
            dev.ptt(False, 0, 180)
            dev.call('panel_poll', 530)
            assert not dev.rf_register[0x33] & 32 and dev.rf_register[0x70] == 0
        result[scenario] = True
    nor = codeplug()
    nor[22 * 64 + 0x15] = 3
    dev = DeviceTx(elf, nor)
    dev.ptt(True, 4, 50)
    dev.call('panel_ptt_digit', 3, True, 100)
    dev.call('panel_poll', 150)
    assert dev.rf_register[0x33] & 32 and dev.rf_register[0x70]
    dev.rf_writes.clear()
    dev.ptt(False, 0, 180)
    assert dev.rf_writes[0] == (0x36, 0)
    assert not dev.rf_register[0x33] & 32 and not dev.rf_register[0x70]
    result['cw_end_during_digit_removes_pa_first'] = True
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('stock', type=Path)
    parser.add_argument('elf', type=Path)
    args = parser.parse_args()
    raw = unpack_firmware(args.stock.read_bytes()).raw
    assert hashlib.sha256(raw).hexdigest() == STOCK_HASH
    cases = {f'dtmf_sidetone_{side}': keys(raw, args.elf, 0, side) for side in (0, 1)}
    for profile in range(6):
        for side in (0, 1):
            cases[f'five_{profile}_sidetone_{side}'] = keys(raw, args.elf, 1, side, profile)
    cw = {f'{signal}_sidetone_{side}': keys(raw, args.elf, five, side, cw=True)
          for five, signal in enumerate(('dtmf', 'five')) for side in (0, 1)}
    print(json.dumps({'physical_transmission': False, 'key_edges': len(cases) * 34,
          'register_writes': cases, 'cw_key_edges': len(cw) * 34, 'cw_register_writes': cw,
          'interruption': interruptions(args.elf),
          'main_gpio': physical(args.elf)}, indent=2))


if __name__ == '__main__':
    main()
