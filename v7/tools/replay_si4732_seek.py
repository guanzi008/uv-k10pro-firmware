#!/usr/bin/env python3
"""普通 FM 搜台的原厂指令、Si4732 命令及 v7 面板差分。"""

import argparse
import hashlib
import json
from pathlib import Path
import struct

from unicorn import UC_HOOK_CODE
from unicorn.arm_const import (UC_ARM_REG_PC, UC_ARM_REG_LR, UC_ARM_REG_R0, UC_ARM_REG_R1,
                             UC_ARM_REG_R2, UC_ARM_REG_R4, UC_ARM_REG_R7)

from compare_stock import STOCK_HASH
from fwtool import unpack_firmware
from replay_fm_priority import Factory, Radio, codeplug


class Candidate(Radio):
    def __init__(self, elf, nor):
        self.seeking = False
        self.result = None
        super().__init__(elf, nor)

    def write_packet(self, uc, *_):
        command = bytes(uc.mem_read(uc.reg_read(UC_ARM_REG_R0), uc.reg_read(UC_ARM_REG_R1)))
        if command[0] == 0x21:
            self.seeking = True
            self.result = None
        if command == b'\x22\x03' or command == b'\x11':
            self.seeking = False
            self.result = None
        super().write_packet(uc)

    def read_packet(self, uc, *_):
        if self.seeking:
            size = uc.reg_read(UC_ARM_REG_R1)
            assert size in (1, 8)
            output = bytearray(size)
            output[0] = 0x80 | (1 if self.result is not None else 0)
            if size == 8:
                assert self.result is not None and self.last_cmd == 0x22
                self.freq_word, output[1] = self.result
                output[2:4] = self.freq_word.to_bytes(2, 'big')
                self.seeking = False
            uc.mem_write(uc.reg_read(UC_ARM_REG_R0), bytes(output))
            uc.reg_write(UC_ARM_REG_R0, 1)
            self.skip_delay(uc, 0, 0, None)
        else:
            super().read_packet(uc)


def effects(commands):
    return [c[:4] if c[0] == 0x20 else c for c in commands
            if c[0] in (0x20, 0x21) or (c[0] == 0x12 and c[2] == 0x14)]


def compare(raw, elf, *, stations, batch, region=1):
    nor = codeplug(1)
    nor[0x13030] = region
    low, high = (7600, 8800) if not region else (8600, 10800)
    initial = (low + high) // 20 * 10
    struct.pack_into('<I', nor, 0x12108, initial * 1000)
    stock, dev = Factory(raw, nor[:]), Candidate(elf, nor)
    # Factory 用选择位进入 Si4732 路径。此处将保存组设回普通 FM。
    stock.uc.mem_write(0x200025b0, b'\x00')
    stock.uc.mem_write(0x2000006e, struct.pack('<H', 1000))
    saved = []
    pending = None

    def status(uc, *_):
        frequency, flags = pending
        uc.mem_write(uc.reg_read(UC_ARM_REG_R0), bytes((0x81, flags)) + frequency.to_bytes(2, 'big'))
        uc.reg_write(UC_ARM_REG_PC, uc.reg_read(UC_ARM_REG_LR))

    def write(uc, *_):
        assert (uc.reg_read(UC_ARM_REG_R0), uc.reg_read(UC_ARM_REG_R2)) == (0x12100, 272)
        saved.append(bytes(uc.mem_read(uc.reg_read(UC_ARM_REG_R1), 272)))
        uc.reg_write(UC_ARM_REG_PC, uc.reg_read(UC_ARM_REG_LR))

    for address, handler in ((0x0801a458, status), (0x08019d80, write)):
        stock.uc.hook_add(UC_HOOK_CODE, handler, begin=address, end=address)
    stock.commands.clear()
    dev.commands.clear()
    stock.run(0x0800e3a8, registers=[(UC_ARM_REG_R0, int(batch))], max_instructions=200000)
    if batch:
        dev.keys(4, 17)
    else:
        dev.keys(3)
    assert not stock.gate and not dev.gate()
    expected = low if batch else initial + 10
    assert dev.freq_word == expected and effects(stock.commands) == effects(dev.commands)
    start = [c.hex() for c in effects(stock.commands)]

    rows = []
    for i, station in enumerate(stations):
        now = 400 + 100 * i
        pending = station
        dev.advance(0, now - 1)
        assert dev.seeking and not dev.commands and not dev.gate()
        dev.result = pending
        dev.advance(0, now)
        stock.commands.clear()
        stock.uc.mem_write(0x2000001c, b'\x01')
        stock.run(0x0800d5c0, 0x0800d5dc, registers=[
            (UC_ARM_REG_R4, 0), (UC_ARM_REG_R7, 0x20000086)], max_instructions=240000)
        assert b'\x22\x01' in dev.commands and b'\x22' in stock.commands
        assert stock.gate == dev.gate(), (batch, station, stock.gate, dev.gate())
        # 原厂命令省去 FM_TUNE_FREQ 的零 ANTCAP 和状态确认位。
        original = effects(stock.commands)
        if original:
            assert original == effects(dev.commands), (original, effects(dev.commands))
        rows.append(dict(result=station, commands=[c.hex() for c in original], speaker=dev.gate()))
    assert dev.gate()
    if batch:
        assert len(saved) == 1
        actual = bytes(nor[0x12100:0x12210])
        compared = saved[0][:4] + actual[4:8] + saved[0][8:13] + actual[13:16] + saved[0][16:]
        assert actual == compared
        boot = Candidate(elf, nor)
        assert boot.freq_word == dev.freq_word
    else:
        assert not saved and not dev.changes
    return dict(batch=batch, band=[low, high], original_start=start, stations=rows, listening=dev.freq_word)


def interruptions(elf):
    for case in ('exit', 'direction', 'timeout', 'bus_error', 'out_of_range', 'call'):
        nor = codeplug(0 if case == 'call' else 1)
        prior = bytes(nor)
        dev = Candidate(elf, nor)
        dev.keys(4, 17)
        if case == 'direction':
            assert dev.seeking
            dev.keys(18, 3, 12)
            assert b'\x22\x03' in dev.commands and dev.commands[-1] == b'\x21\x00'
            assert dev.freq_word == 9650
            dev.result = (9600, 1)
            dev.advance(0, 400)
            assert dev.freq_word == 9600 and not dev.seeking and dev.gate()
            assert not dev.changes
            dev.keys(18)
            assert Candidate(elf, nor).freq_word == 9600
            continue
        if case == 'exit':
            dev.commands.clear()
            dev.keys(18)
        elif case == 'timeout':
            dev.advance(0, 40099)
            assert dev.seeking and not dev.gate()
            dev.advance(0, 40100)
        elif case in ('out_of_range','bus_error'):
            if case == 'bus_error':
                dev.fault_cmd = 0x21
                dev.keys(18, 3)
            else:
                dev.result = (10900, 1)
                dev.advance(0, 400)
        else:
            dev.advance(4, 120)
            assert not dev.seeking and dev.gate()
            assert dev.commands.index(b'\x22\x03') < dev.commands.index(b'\x11')
            dev.advance(8, 300)
            dev.advance(0, 5300)
            assert dev.seeking and not dev.gate() and dev.freq_word == 8600
            continue
        assert b'\x22\x03' in dev.commands
        assert dev.freq_word == 9650 and not dev.seeking and dev.gate(), case
        assert dev.call('receiver_current') == 8 and not dev.changes and prior == bytes(nor)
    return ['exit', 'direction', 'timeout', 'bus_error', 'out_of_range', 'call']


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('stock', type=Path)
    parser.add_argument('elf', type=Path)
    args = parser.parse_args()
    raw = unpack_firmware(args.stock.read_bytes()).raw
    assert hashlib.sha256(raw).hexdigest() == STOCK_HASH
    trials = [
        compare(raw, args.elf, stations=[(9800, 1)], batch=False),
        compare(raw, args.elf, stations=[(10800, 0x80)], batch=False),
        compare(raw, args.elf, stations=[(8700, 1), (9500, 1), (10800, 0x81)], batch=True),
        compare(raw, args.elf, stations=[(8800, 0x80)], batch=True, region=0),
        compare(raw, args.elf, stations=[(8700 + 50 * i, 1) for i in range(32)], batch=True),
    ]
    print(json.dumps(dict(stock_sha256=STOCK_HASH, trials=trials, interruptions=interruptions(args.elf),
                         physical_radio=False), indent=2))


if __name__ == '__main__':
    main()
