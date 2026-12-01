#!/usr/bin/env python3
"""在原厂 Thumb 与 v7 ELF 之间逐寄存器、逐字符核对 DTMF 和五音接收。"""
import argparse
import hashlib
import json
from pathlib import Path
import struct

from unicorn import UC_HOOK_CODE
from unicorn.arm_const import UC_ARM_REG_R0, UC_ARM_REG_R1, UC_ARM_REG_R2, UC_ARM_REG_R4
from compare_stock import STOCK_HASH
from fwtool import unpack_firmware
from replay_arm import FRAME
from replay_rx_tones import Candidate, Original, channel_input


class Stock(Original):
    def start(self, nor):
        result = super().start(nor)
        # 原厂开机在读完设置之后，独立计算当前五音系统的 15 个余弦系数。
        self.run(0x0800dfb4, 0x0800dfd0, max_instructions=800000)
        return result

    def characters(self):
        count = self.uc.mem_read(0x20000203, 1)[0]
        return bytes(self.uc.mem_read(0x20002ea8, count))

    def half_second(self):
        self.run(0x0800d15e, 0x0800d180, ((UC_ARM_REG_R4, 0),))


def displayed(panel):
    return bytes(panel.uc.mem_read(panel.call('bk4829_received_digits'), 17)).split(b'\0')[0]


def check_display(panel, expected):
    rows = {}
    def capture(uc, _address, _size, _user):
        page = uc.reg_read(UC_ARM_REG_R1)
        address = uc.reg_read(UC_ARM_REG_R2)
        rows[page] = bytes(uc.mem_read(address, 17)).split(b'\0')[0]
    address = panel.symbol['display_channel_name'] & ~1
    hook = panel.uc.hook_add(UC_HOOK_CODE, capture, begin=address, end=address)
    panel.call('panel_draw', FRAME, 120)
    panel.uc.hook_del(hook)
    assert rows[1] == expected and rows[5] != expected, rows


def check_profile(raw, elf, enabled=1, five=0, force=0, profile=0, custom=None, audio=0, tone=0,
                  vfo=False, config=None):
    nor = channel_input(tone, 1000 if tone == 1 else 0o23, mode=audio, vfo=vfo)
    base = 0x10280 if vfo else 0
    nor[base + 0x13], nor[base + 0x3c] = enabled, five
    nor[0x19002], nor[0x13052] = force, profile
    if config:
        config(nor)
    if custom:
        struct.pack_into('<15H', nor, 0x130d8, *custom)
    stock, panel = Stock(raw, nor), Candidate(elf, nor)
    end = max(i for i, wr in enumerate(panel.rf_writes) if wr[0] == 0x3f) + 1
    ordered = panel.rf_writes[end - len(stock.tone_writes):end]
    assert ordered == stock.tone_writes, (enabled, five, force, profile, audio, ordered, stock.tone_writes)
    return stock, panel


def five_rx_coefficients(panel):
    start = len(panel.rf_writes)
    panel.call('bk4829_squelch_start', panel.freq, 0, 0, 3)
    words = [word for register, word in panel.rf_writes[start:] if register == 9]
    assert [word >> 12 for word in words] == list(range(15)), words
    return bytes(word & 255 for word in words)


def exhaustive_frequencies(raw, elf):
    nor = channel_input(0, 0)
    nor[0x13052] = 5
    stock, panel = Stock(raw, nor), Candidate(elf, nor)
    for start in range(350, 3501, 15):
        freqs = [min(3500, start + i) for i in range(15)]
        packed = struct.pack('<15H', *freqs)
        stock.uc.mem_write(0x20001000, packed)
        stock.run(0x080189fc, registers=((UC_ARM_REG_R0, 0x20001000),), max_instructions=800000)
        panel.nor[0x130d8:0x130d8 + 30] = packed
        panel.call('signaling_reload')
        coefficients = five_rx_coefficients(panel)
        assert coefficients == stock.uc.mem_read(0x20001d78, 15), (freqs, coefficients)
    return 3151


def check_stream(raw, elf, five, sequence, repeat=None):
    def configure(nor):
        if repeat:
            nor[0x13050] = ord(repeat)
    stock, panel = check_profile(raw, elf, five=five, config=configure)
    for i, code in enumerate(sequence):
        stock.radio[0xb] = panel.rf_register[0xb] = (code << 8) | 0xf0
        stock.irq([1, 0], [0x800])
        panel.irq([1], [0x800], [(i + 1) * 10])
        assert displayed(panel) == stock.characters(), (i, five, stock.characters(), displayed(panel))
    for tick in range(1, 6):
        stock.half_second()
        panel.irq([0], [], [tick * 500])
        assert displayed(panel) == stock.characters()
    assert not displayed(panel)
    return len(sequence)


def check_call(raw, elf, five=0, separator='*', dest='123', first='123', caller='456', name=b'',
               expected=True, tone=0, force=0, hold=0, prefix=''):
    def configure(nor):
        nor[0x13040] = ord(separator) if separator else 0
        nor[0x13060 + 2 * five] = ord('D')
        nor[0x13064 + five] = hold
        nor[0x13078 + 8 * five:0x1307b + 8 * five] = dest.encode()
        if name:
            slot = 0x1a000 + 0x800 * five + 15 * 24
            nor[slot:slot + len(name)] = name
            nor[slot + 16:slot + 19] = caller.encode()
    stock, panel = check_profile(raw, elf, five=five, force=force, tone=tone, config=configure)
    stock.irq([1, 0], [4])
    assert stock.service() == panel.irq([1], [4], [10]) == (True, False)
    alphabet = '0123456789ABCDE' if five else '0123456789ABCD*#'
    sep = '' if five else (separator if separator in 'ABCD*#' else '*')
    sequence = prefix + first + sep + caller
    now = 10
    # 未通过亚音时先收集号码，在亚音到达后才允许选呼放开音频。
    previous = ''
    for c in sequence:
        if five and c == previous:
            c = 'E'
        previous = c
        now += 10
        stock.radio[0xb] = panel.rf_register[0xb] = alphabet.index(c) << 8
        stock.irq([1, 0], [0x800])
        assert stock.service() == panel.irq([1], [0x800], [now]), (sequence, c, tone)
    if tone:
        now += 10
        found = 0x40 if tone == 1 else 0x100
        statuses = [1, 0x4000] if tone != 1 else [1]
        stock.irq(statuses + [0], [found])
        assert stock.service() == panel.irq(statuses, [found], [now])
    assert panel.gate() == (True, expected), (sequence, panel.gate(), tone)
    assert stock.uc.mem_read(0x200000fd, 1)[0] == (2 if expected else 0)
    if expected:
        number = bytes(stock.uc.mem_read(0x2000020b, 3))
        assert number == caller.encode()
        if name:
            stock.uc.mem_write(0x20001400, number)
            stock.run(0x08006f1c, registers=((UC_ARM_REG_R0, five), (UC_ARM_REG_R1, 0x20001400),
                                            (UC_ARM_REG_R2, 0x20001410)), max_instructions=80000)
            assert bytes(stock.uc.mem_read(0x20001410, len(name))) == name
        assert displayed(panel) == b'CALL ' + (name or number)
        check_display(panel, displayed(panel))
    else:
        assert displayed(panel) == stock.characters()
    now += 10
    stock.irq([1, 0], [8])
    assert stock.service() == panel.irq([1], [8], [now]) == (False, False)
    if expected:
        assert bool(stock.uc.mem_read(0x200000fd, 1)[0]) == bool(hold)
        if hold:
            assert displayed(panel).startswith(b'CALL ')
            for ticks in range(1, hold * 2 + 2):
                stock.half_second()
                # 独立重放无 RX 状态下的来电保持倒计时，末次连同原厂的界面更新入口运行。
                stock.run(0x0800d100, 0x0800d140, ((UC_ARM_REG_R4, 0),), max_instructions=30000)
                panel.irq([0], [], [ticks * 500])
                active = stock.uc.mem_read(0x200000fd, 1)[0] != 0
                assert displayed(panel).startswith(b'CALL ') == active == (ticks <= hold * 2)
    panel.call('bk4829_squelch_stop')
    assert not displayed(panel)


def check_scan(raw, elf, tone):
    stock, panel = check_profile(raw, elf, tone=tone)
    stock.uc.mem_write(0x200000b8, b'\x01')
    panel.call('bk4829_scan_audio', 1)
    stock.irq([1, 0], [4])
    assert stock.service() == panel.irq([1], [4], [10]) == (True, False)
    # 普通扫描的载波确认延时由面板管理，这里检查亚音到达后的信令旁路。
    for _ in range(30):
        stock.run(0x0801c15c)
    statuses = [1] if tone == 1 else [1, 0x4000]
    found = 0x40 if tone == 1 else 0x100
    stock.irq(statuses + [0], [found])
    assert panel.irq(statuses, [found], [310]) == (True, False)
    assert panel.call('bk4829_scan_rx_qualified')
    panel.call('bk4829_scan_audio', 2)
    assert stock.service() == panel.gate() == (True, True)
    for index, digit in enumerate('123*456'):
        code = '0123456789ABCD*#'.index(digit)
        stock.radio[0x0b] = panel.rf_register[0x0b] = code << 8
        stock.irq([1, 0], [0x800])
        assert stock.service() == panel.irq([1], [0x800], [320 + index * 10])
    assert stock.uc.mem_read(0x200000fd, 1)[0] == 0
    assert displayed(panel) == stock.characters() == b'123*456'
    panel.call('bk4829_scan_audio', 0)
    assert panel.gate() == (True, False)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('stock', type=Path)
    parser.add_argument('elf', type=Path)
    args = parser.parse_args()
    raw = unpack_firmware(args.stock.read_bytes()).raw
    if hashlib.sha256(raw).hexdigest() != STOCK_HASH:
        parser.error('需要归档的中文 8.01.49 应用')
    profiles = 0
    for vfo in (False, True):
        for enable, five, force in ((0, 0, 0), (0, 1, 0), (1, 0, 0), (1, 1, 0),
                                    (0, 1, 1), (2, 2, 2), (1, 255, 255)):
            for audio in range(4):
                check_profile(raw, args.elf, enable, five, force, audio=audio, vfo=vfo)
                profiles += 1
    custom = [350, 3500] + list(range(800, 813))
    for i in range(8):
        check_profile(raw, args.elf, five=1, profile=i, custom=custom)
        profiles += 1
    for invalid in (349, 3501, 65535):
        check_profile(raw, args.elf, five=1, profile=5, custom=custom[:-1] + [invalid])
        profiles += 1
    count = exhaustive_frequencies(raw, args.elf)
    codes = list(range(16)) + list(range(15, -1, -1)) + [14, 14, 6, 14, 6]
    characters = sum(check_stream(raw, args.elf, f, codes, repeat) for f, repeat in
                     ((0, None), (1, None), (1, 'B'), (1, '#')))
    calls = [{}, {'five': 1}, {'separator': ''}, {'separator': '#', 'first': '1D3'},
             {'first': 'DD3', 'five': 1}, {'first': 'DD3', 'name': b'REPEATER'},
             {'first': '321', 'expected': False}, {'first': '12D', 'dest': '987', 'expected': False},
             {'expected': False, 'force': 1}, {'dest': '321', 'first': '321', 'tone': 1},
             {'five': 1, 'tone': 2, 'name': b'\xd6\xd0\xce\xc4'}, {'hold': 2},
             {'separator': '2', 'dest': 'ZZZ', 'first': '123'}, {'prefix': '987659'},
             {'caller': '4AB', 'expected': False}, {'caller': '4AB', 'expected': False, 'five': 1}]
    for case in calls:
        check_call(raw, args.elf, **case)
    for kind in (1, 2):
        check_scan(raw, args.elf, kind)
    print(json.dumps({'stock_sha256': STOCK_HASH, 'ordered_radio_profiles': profiles,
                      'custom_frequencies_hz_exhaustive': count, 'irq_characters_compared': characters,
                      'selective_call_sequences': len(calls), 'scan_call_bypass_sequences': 2, 'register_irq_bit': 11,
                      'digit_window': 16, 'clear_after_half_second_ticks': 5,
                      'hardware_capture': False}, indent=2))


if __name__ == '__main__':
    main()
