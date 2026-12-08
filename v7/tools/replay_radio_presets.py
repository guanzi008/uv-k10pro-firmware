#!/usr/bin/env python3
"""用原厂启动装载和 Si4732 指令验证 LW/MW/SW 台位、模式、BFO 与同扇区保存。"""
import argparse
import ctypes as ct
import hashlib
import json
import struct
from tempfile import TemporaryDirectory
from pathlib import Path

from unicorn import UC_HOOK_CODE
from unicorn.arm_const import UC_ARM_REG_R0, UC_ARM_REG_R1, UC_ARM_REG_R2

from compare_stock import STOCK_HASH
from fwtool import unpack_firmware
from replay_bk1080 import Bus
from replay_broadcast import Original, PATCH, SIZE, PATCH_HASH
from replay_fm_priority import Radio as PriorityRadio, codeplug
from replay_fm_radio import WritableRadio
from replay_settings import Storage
from replay_startup_channels import fixture

RECORD = struct.Struct('<IBBh')
BAND, SELECTOR = 16, 0x12000
ARGS = (UC_ARM_REG_R0, UC_ARM_REG_R1, UC_ARM_REG_R2)


class StockBands(Original):
    def __init__(self, raw, nor):
        super().__init__(raw, bytearray(nor))
        self.commands, self.selectors = [], []
        self.start(self.nor)
        self.uc.mem_map(0x50000000, 0x2000)
        self.bus = Bus(self.uc)
        for addr, hook in ((0x8019d80, self.save_selector), (0x80190b8, self.leave)):
            self.uc.hook_add(UC_HOOK_CODE, hook, begin=addr, end=addr)
        self.uc.mem_write(0x2000006c, b'\1')
        self.run(0x0800f49c, max_instructions=150000)
        self.run(0x0800e750, max_instructions=400000)

    def save_selector(self, uc, *_):
        addr, src, count = (uc.reg_read(reg) for reg in ARGS)
        assert (addr, count) == (SELECTOR, 8)
        data = bytes(uc.mem_read(src, count))
        self.nor[addr:addr + count] = data
        self.selectors.append(data[0])
        self.leave(uc)

    def key(self, down=1, held=0):
        # 原厂收音页本身派发键码 16，随后执行波段写回、装载、调谐和音频切换。
        self.run(0x08008e3c, registers=zip(ARGS, (BAND, down, held)), max_instructions=400000)
        return RECORD.unpack(self.uc.mem_read(0x200001e4, 8))[0]


class BothFrontends(PriorityRadio):
    def __init__(self, elf, nor):
        super().__init__(elf, nor, open_page=False)
        self.bus = Bus(self.uc)
        self.keys(17, 5)


def band_cycle(raw, elf, patch):
    nor = codeplug(0)
    nor[PATCH:PATCH + SIZE] = patch
    nor[SELECTOR + 1:SELECTOR + 8] = b'\xaa\x55\x42\xfe\x00\x12\x34'
    for group, khz in enumerate((200, 1000, 7100), 1):
        base = 0x12100 + group * 512
        nor[base:base + 8] = bytes((0, 0, 0, 0, 0, 0, 0, 0))
        RECORD.pack_into(nor, base + 8, khz * 100, 1, 0x55, 0)
    old = bytes(nor[SELECTOR:SELECTOR + 4096])
    stock = StockBands(raw, nor)
    dual = 'bk1080_tune' in WritableRadio(elf, nor, open_page=False).symbol
    dev = BothFrontends(elf, nor) if dual else PriorityRadio(elf, nor)
    assert dev.gate() and 'FM RADIO' in dev.screen()
    if dual:
        assert dev.bus.frequency == stock.bus.frequency == 9650
        assert dev.rf_register[0x33] & 4
    observed = []
    for index, label in ((1, 'LW AM'), (2, 'MW AM'), (3, 'SW AM'), (0, 'FM RADIO')):
        word = stock.key()
        dev.call('panel_matrix_key', BAND, 1, 100)
        assert nor[SELECTOR] == stock.selectors[-1] == index
        assert dev.gate() and label in dev.screen()
        if index:
            assert dev.freq_word == word // 100
            if dual:
                assert dev.bus.writes()[-1] == (2, 0x0241)
                assert not (dev.rf_register[0x33] & 4)
        elif dual:
            assert dev.bus.frequency == stock.bus.frequency == word // 1000
            assert dev.commands[-1] == b'\x11' and dev.rf_register[0x33] & 4
        else:
            assert dev.freq_word == word // 1000
        observed.append({'band': label, 'factory_frequency_10Hz': word})
    assert bytes(nor[SELECTOR:SELECTOR + 4096]) == old
    stock.key(down=0)
    stock.key(held=1)
    dev.call('panel_matrix_key', BAND, 16, 100)
    assert stock.selectors == [1, 2, 3, 0] and nor[SELECTOR] == 0

    dev.keys(BAND, BAND, BAND, 0, 7, 2, 1, 5, 17, 5)
    assert not dev.gate()
    WritableRadio.advance(dev, (SIZE + 127) // 128 + SIZE // 8)
    assert dev.gate() and 'SW LSB' in dev.screen() and dev.freq_word == 7215
    assert sum(c[0] in (0x15, 0x16) for c in dev.commands) == SIZE // 8
    dev.keys(6)
    assert dev.gate() and 'SW USB' in dev.screen() and dev.freq_word == 7215
    dev.keys(4)
    assert dev.gate() and 'SW AM' in dev.screen()
    dev.advance(4, 110)
    assert b'\x11' in dev.commands and dev.gate() and 'SW AM' not in dev.screen()
    dev.advance(8, 300)
    assert not dev.gate()
    dev.advance(0, 5299)
    assert not dev.gate()
    dev.advance(0, 5300)
    assert dev.gate() and dev.freq_word == 7215 and 'SW AM' in dev.screen()
    dev.keys(18)
    reboot = BothFrontends(elf, nor) if dual else WritableRadio(elf, nor)
    assert 'SW AM' in reboot.screen() and reboot.freq_word == 7215

    if dual:
        # 关 FM 失败时 PA6 保持关闭，重试成功后才允许 Si4732 和切换波段。
        nor[SELECTOR] = 0
        retry = BothFrontends(elf, nor)
        retry.bus.reject_data = True
        retry.keys(BAND)
        assert not retry.gate() and 'FM STOP FAILED' in retry.screen() and nor[SELECTOR] == 0
        retry.bus.reject_data = False
        retry.keys(BAND)
        assert retry.gate() and 'LW AM' in retry.screen() and nor[SELECTOR] == 1
    return {'cycle': observed, 'fm_on_bk1080_when_present': dual, 'bank_reserved_bytes_preserved': True,
            'single_press_per_band': True, 'restored_sw_khz': 7215,
            'sw_lsb_usb_patch_frames': SIZE // 8, 'am_call_resume_ms': 5000}


def original(raw, nor):
    s = Original(raw, nor)
    s.start(nor)
    s.uc.mem_write(0x2000006c, b'\1')
    s.run(0x0800f49c, max_instructions=150000)
    word, mode, _, bfo = RECORD.unpack(s.uc.mem_read(0x200001e4, 8))
    low, high = struct.unpack('<II', s.uc.mem_read(0x200001f8, 8))
    memory, index = s.uc.mem_read(0x200025b8, 2)
    return (word//100, mode, bfo), (low, high), (memory, index)


def tune(d, mode):
    if mode in (2, 3):
        d.advance((SIZE+127)//128 + SIZE//8)
    assert d.gate()
    cmd = next(c for c in reversed(d.commands) if c[0] == 0x40)
    return cmd


def selector_recovery():
    nor = fixture()
    nor[SELECTOR:SELECTOR + 4096] = bytes(range(256)) * 16
    old = bytes(nor[SELECTOR:SELECTOR + 4096])
    new = b'\x03' + old[1:]
    with TemporaryDirectory(prefix='k10-radio-band-') as tmp:
        model = Storage(Path(tmp))
        select = model.lib.settings_radio_band
        select.argtypes, select.restype = [ct.c_uint8], ct.c_bool
        model.start(nor)
        assert not select(4) and not model.ops()
        assert select(3) and bytes(model.data[SELECTOR:SELECTOR + 4096]) == new
        total = len(model.ops())
        for point in range(1, total + 1):
            for tear in range(3):
                model.start(nor)
                model.var('trip').value = point
                model.var('tear').value = tear
                assert not select(3) and model.lib.simulate_boot()
                assert bytes(model.data[SELECTOR:SELECTOR + 4096]) in (old, new), (point, tear)
    return total * 3


def archived_selection(raw, elf, snapshot):
    # 同一份实机备份分别交给原厂装载器与程序包中的正常收音机页面。
    nor = bytearray(snapshot)
    expected, _, selection = original(raw, nor)
    group = nor[SELECTOR] if nor[SELECTOR] <= 3 else 0
    dev = WritableRadio(elf, nor)
    if group:
        tune(dev, expected[1])
    assert dev.gate() and dev.freq_word == (expected[0] if group else expected[0] // 10)
    assert bytes(nor) == snapshot and not dev.changes
    return {'group': group, 'frequency_khz': expected[0], 'demod': expected[1],
            'memory': selection[0], 'original_nor_unchanged_on_open': True}


def group_cases(raw, elf, patch, group, name, bounds):
    base = 0x12100 + group*512
    count = 128 if group == 3 else 32
    cases = []
    for idx, word, mode, bfo in ((count-1, bounds[1], 1, 0), (0, bounds[0], 2, -317),
                                  (7, (bounds[0]+bounds[1])//2, 3, 1237)):
        nor = fixture()
        nor[PATCH:PATCH+SIZE] = patch
        nor[0x12000] = group
        nor[base:base+8] = bytes((1,idx,0,0,2,1,0,4))
        RECORD.pack_into(nor, base+8, bounds[0]+2791, 1, 0x55, 0)
        RECORD.pack_into(nor, base+16+idx*8, word, mode, 0xab, bfo)
        expected, limits, selector = original(raw, nor)
        assert limits == bounds and selector == (1, idx)
        d = WritableRadio(elf, nor)
        cmd = tune(d, mode)
        assert d.freq_word == expected[0] and cmd[1] == {1:1,2:0x40,3:0x80}[expected[1]]
        if mode != 1:
            assert d.commands[-1] == b'\x12\x00\x01\x00' + struct.pack('>h', expected[2])
        # A/B 回 VFO 时要按相对下边界和该组步进对齐；再次按 A/B 回到此前台位。
        d.keys(10)
        assert d.freq_word == bounds[0]//100 + 20
        d.keys(10)
        tune(d, mode)
        assert d.freq_word == expected[0]
        cases.append({'slot': idx+1, 'khz': d.freq_word, 'mode': expected[1], 'bfo': expected[2]})

    # 一个波段只写入末台及本组表头，其他三个广播表、空槽、保留字节均逐字节保留。
    nor = fixture()
    nor[PATCH:PATCH+SIZE] = patch
    nor[0x12000] = group
    nor[base:base+8] = bytes((0,0,0,0,1,1,0,4))
    RECORD.pack_into(nor, base+8, bounds[0]+10000, 1, 0x56, 0)
    slot = base+16+(count-1)*8
    nor[slot+5] = 0x93
    old = bytes(nor[0x12000:0x13000])
    d = WritableRadio(elf,nor)
    freq = bounds[0]//100 + 30
    d.keys(0, *map(int,str(freq)), 17, 7, *map(int,str(count)), 17)
    assert 'PRESET SAVED' in d.screen()
    d.keys(10, 18)
    assert bytes(nor[slot:slot+8]) == RECORD.pack(freq*100, 1, 0x93, 0)
    exp = bytearray(old)
    rel = base - 0x12000
    exp[rel:rel+2] = bytes((1,count-1))
    struct.pack_into('<I',exp,rel+8,freq*100)
    off = slot - 0x12000
    exp[off:off+8] = RECORD.pack(freq*100, 1, 0x93, 0)
    assert bytes(nor[0x12000:0x13000]) == exp
    state, _, selection = original(raw, nor)
    assert state == (freq, 1, 0) and selection == (1, count-1)
    reboot = WritableRadio(elf,nor)
    assert reboot.freq_word == freq
    return {'band': name, 'bounds_in_10Hz': bounds, 'factory_tuning': cases,
            'last_slot_saved': count, 'sector_preserved': True, 'stock_reboot_khz': state[0]}


if __name__ == '__main__':
    p = argparse.ArgumentParser(description=__doc__)
    for name in ('stock','elf','nor'):
        p.add_argument(name,type=Path)
    a = p.parse_args()
    raw = unpack_firmware(a.stock.read_bytes()).raw
    snapshot = a.nor.read_bytes()
    patch = snapshot[PATCH:PATCH+SIZE]
    assert hashlib.sha256(raw).hexdigest() == STOCK_HASH and hashlib.sha256(patch).hexdigest() == PATCH_HASH
    result = {'band_key': band_cycle(raw, a.elf, patch),
              'selector_power_cuts': selector_recovery(),
              'archived_nor_selection': archived_selection(raw, a.elf, snapshot),
              'presets': [group_cases(raw, a.elf, patch, *spec) for spec in
                          ((1, 'LW', (15000, 51999)), (2, 'MW', (52000, 179990)), (3, 'SW', (180000, 3000000)))]}
    print(json.dumps(result, indent=2))
