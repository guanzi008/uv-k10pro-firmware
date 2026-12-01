#!/usr/bin/env python3
"""从 SK1 进入原厂与 v7 的本地/射频手动告警，逐拍比对 BK 音调和切换。"""
import argparse
import hashlib
import json
from pathlib import Path

from unicorn.arm_const import (UC_ARM_REG_R0, UC_ARM_REG_R1, UC_ARM_REG_R2,
                               UC_ARM_REG_R4, UC_ARM_REG_R5, UC_ARM_REG_R7)
from compare_stock import STOCK_HASH
from fwtool import unpack_firmware
from replay_tx_signals import TimedStock
from replay_voice_tx import DeviceTx, codeplug


def setup(elf, mode, locked=False):
    nor = codeplug()
    nor[0x13018], nor[0x13011] = mode, 5
    if locked:
        nor[0x1c018+5] = 0
    d = DeviceTx(elf, nor)
    d.call('side_keys_init')
    d.rf_writes.clear()
    d.call('side_key_event', 24, 1, 0, 0)
    d.call('side_key_event', 24, 0, 0, 10)
    return d, nor


def compare(raw, elf, mode):
    d, nor = setup(elf, mode)
    s = TimedStock(raw, nor)
    s.run(0x0800c678, registers=[(UC_ARM_REG_R0,24), (UC_ARM_REG_R1,0), (UC_ARM_REG_R2,0)])
    s.run(0x08008a2c, 0x08008a3c, [(UC_ARM_REG_R5,0)])
    if mode == 0:
        d.call('panel_poll', 30)
        d.call('panel_poll', 92)
    assert s.radio[0x71] == d.rf_register[0x71] == 5162
    assert bool(s.radio[0x33]&32) == bool(d.rf_register[0x33]&32) == bool(mode)
    now = 97 if mode else 102
    transitions = []
    pa = bool(mode)
    for beat in range(1, 1027):
        s.events.clear()
        s.run(0x0800cb80, 0x0800cc6c, [(UC_ARM_REG_R5,0), (UC_ARM_REG_R4,1),
                                         (UC_ARM_REG_R7,0x200023f8)])
        d.rf_writes.clear()
        d.call('panel_poll', now)
        pitch = [(r,v) for r,v in d.rf_writes if r == 0x71]
        expected = [(r,v) for _,r,v in s.events if r == 0x71]
        assert pitch and pitch[0] == expected[0], (mode, beat, expected, pitch)
        if mode and beat == 512:
            assert (0x07, 0x046f) in d.rf_writes and (0x51, 0x9040) in d.rf_writes
            assert d.rf_register[0x33] & 32
            d.call('panel_poll', now+349)
            assert d.rf_register[0x33] & 32
            d.call('panel_poll', now+350)
            now += 380
        elif mode and beat == 1024:
            assert not d.rf_register[0x33] & 32
            d.call('panel_poll', now+20)
            now += 107
        else:
            now += 10
        current = bool(d.rf_register[0x33]&32)
        assert current == bool(s.radio[0x33]&32), (mode, beat, current)
        if current != pa:
            transitions.append([beat, current])
            pa = current
    if mode:
        assert transitions == [[512, False], [1024, True]]
    else:
        assert not transitions
    d.call('side_key_event', 14, 1, 0, now)
    d.call('side_key_event', 14, 0, 0, now+50)
    assert not d.rf_register[0x33]&32 and d.freq == 435550000
    return {'matched_pitch_ticks': 1026, 'pa_transitions': transitions, 'returned_rx_hz': d.freq}


def interlocks(elf):
    d, _ = setup(elf, 1, True)
    assert not d.rf_register[0x33]&32
    d, _ = setup(elf, 1)
    d.ptt(True, 0, 120)
    d.ptt(True, 4, 170)
    assert not d.rf_register[0x33]&32
    d, _ = setup(elf, 1)
    for beat in range(512):
        d.call('panel_poll', 97+beat*10)
    d.call('panel_poll', 97+511*10+350)
    assert not d.rf_register[0x33]&32
    d.nor[0x1c018+5] = 0
    start = 97+511*10+380
    for beat in range(512):
        d.call('panel_poll', start+beat*10)
    d.call('panel_poll', start+511*10+20)
    assert not d.rf_register[0x33]&32
    d, _ = setup(elf, 1)
    d.call('panel_poll', 60000)
    assert not d.rf_register[0x33]&32
    return ['locked_band', 'ptt_abort_requires_release', 'band_rechecked_after_silent_phase', 'timeout']


if __name__ == '__main__':
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('stock',type=Path)
    p.add_argument('elf',type=Path)
    a = p.parse_args()
    raw = unpack_firmware(a.stock.read_bytes()).raw
    assert hashlib.sha256(raw).hexdigest() == STOCK_HASH
    print(json.dumps({'local': compare(raw,a.elf,0), 'radio': compare(raw,a.elf,1),
                      'guards': interlocks(a.elf), 'physical_transmission': False}, indent=2))
