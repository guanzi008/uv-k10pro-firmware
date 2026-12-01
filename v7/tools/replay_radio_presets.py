#!/usr/bin/env python3
"""用原厂启动装载和 Si4732 指令验证 LW/MW/SW 台位、模式、BFO 与同扇区保存。"""
import argparse
import hashlib
import json
import struct
from pathlib import Path

from compare_stock import STOCK_HASH
from fwtool import unpack_firmware
from replay_broadcast import Original, PATCH, SIZE, PATCH_HASH
from replay_fm_radio import WritableRadio
from replay_startup_channels import fixture

RECORD = struct.Struct('<IBBh')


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
        d.keys(group+1)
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
    d.keys(group+1)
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
    reboot.keys(group+1)
    assert reboot.freq_word == freq
    return {'band': name, 'bounds_in_10Hz': bounds, 'factory_tuning': cases,
            'last_slot_saved': count, 'sector_preserved': True, 'stock_reboot_khz': state[0]}


if __name__ == '__main__':
    p = argparse.ArgumentParser(description=__doc__)
    for name in ('stock','elf','nor'):
        p.add_argument(name,type=Path)
    a = p.parse_args()
    raw = unpack_firmware(a.stock.read_bytes()).raw
    patch = a.nor.read_bytes()[PATCH:PATCH+SIZE]
    assert hashlib.sha256(raw).hexdigest() == STOCK_HASH and hashlib.sha256(patch).hexdigest() == PATCH_HASH
    print(json.dumps([group_cases(raw,a.elf,patch,*spec) for spec in
                      ((1,'LW',(15000,51999)), (2,'MW',(52000,179990)), (3,'SW',(180000,3000000)))], indent=2))
