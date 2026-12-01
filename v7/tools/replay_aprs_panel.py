#!/usr/bin/env python3
"""模拟从 SK3、固定位置、TIM16、BK4829 至回到接收；检查附件线、占用和超时。"""
import argparse
import json
from pathlib import Path
import struct

from replay_voice_tx import DeviceTx, codeplug


def setup(elf, mode):
    nor = codeplug()
    address = 0x1e000
    nor[address:address + 160] = bytes(160)
    nor[address+5] = 1
    struct.pack_into('<H', nor, address + 12, 60)
    struct.pack_into('<3I', nor, address + 20, 47, 45231234, 104452220)
    nor[address+32:address+34] = b'NE'
    nor[address+40:address+46] = b'TEST42'
    nor[address+48:address+54] = b'APTEST'
    nor[0xa4b00:0xa4b02] = b'/>'
    if mode.startswith('preset'):
        nor[22 * 64 + 9] = 2
        if mode != 'preset_empty':
            struct.pack_into('<I', nor, address + 0xa8 + 4, 43150000 if mode != 'preset_outside' else 44900000)
            nor[address+9:address+12] = bytes((1, 1, 1))
            struct.pack_into('<I', nor, address+16, 885 if mode != 'preset_tone_invalid' else 599)

    if mode == 'busy':
        nor[22 * 64 + 17] = 1
    if mode == 'locked_band':
        nor[0x1c018 + 5] = 0
    if mode == 'rx_only':
        nor[0x1900a] = 2
    if mode == 'inbox':
        nor[0x1302e] = 9
    d = DeviceTx(elf, nor)
    d.call('side_keys_init')
    d.call('side_key_event', 25, 1, 0, 10)
    assert d.call('receiver_current') == 0
    d.call('side_key_event', 25, 0, 0, 20)
    assert d.call('receiver_current') == 9 and not d.rf_register[0x33] & 32
    if mode == 'cable_before':
        d.write32(0x50000810, 0)
    if mode == 'busy':
        d.event = 4
    d.call('panel_poll', 30)
    return d


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('elf', type=Path)
    args = parser.parse_args()
    results = {}
    for mode in ('complete', 'cable_during', 'timeout', 'exit', 'preset_valid', 'preset_empty', 'preset_outside', 'preset_tone_invalid', 'busy', 'locked_band',
                 'rx_only', 'cable_before', 'inbox'):
        d = setup(args.elf, mode)
        if mode in ('preset_empty', 'preset_outside', 'preset_tone_invalid', 'busy', 'locked_band', 'rx_only', 'cable_before', 'inbox'):
            assert not d.rf_register[0x33] & 32 and not d.read32(0x40014400)
            assert d.read32(0x40012438) == 9
            results[mode] = 'RX'
            continue
        assert d.rf_register[0x33] & 32 and d.rf_register[0x30] == 0xc3fa
        assert d.read32(0x40014400) and d.freq == (431500000 if mode == 'preset_valid' else 435550000)
        if mode == 'preset_valid':
            assert d.rf_register[0x43] == 0x4048
        if mode in ('complete', 'preset_valid'):
            for bit in range(4000):
                d.write32(0x40014410, 1)
                d.call('TIM16_IRQHandler')
                if not d.read32(0x40014400):
                    break
            else:
                raise AssertionError('TIM16 did not terminate the frame')
            d.call('panel_poll', 40 + bit * 10 // 12)
            words = {v for reg, v in d.rf_writes if reg == 0x71}
            assert {12389, 22714, 0} <= words
            results[mode] = {'tim16_ticks': bit + 1, 'words': sorted(words), 'rx_hz': d.freq}
        elif mode == 'cable_during':
            d.ptt(True, 0, 300)
            d.ptt(True, 4, 350)
            d.call('panel_poll', 355)
            results[mode] = 'RX, same closure cannot start voice'
        elif mode == 'timeout':
            d.call('panel_poll', 8029)
            assert d.rf_register[0x33] & 32
            d.call('panel_poll', 8030)
            results[mode] = 'RX, stalled TIM16 after 8000 ms'
        else:
            d.call('panel_key', 18, 300)
            results[mode] = 'main'
        assert d.freq == 435550000 and not d.rf_register[0x33] & 32 and not d.read32(0x40014400)
        assert d.call('receiver_current') == (0 if mode == 'exit' else 9)
        if mode != 'exit':
            assert d.read32(0x40012438) == 9
    print(json.dumps({'physical_transmission': False, 'cases': results}, indent=2))


if __name__ == '__main__':
    main()
