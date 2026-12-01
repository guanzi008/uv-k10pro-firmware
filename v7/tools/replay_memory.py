#!/usr/bin/env python3
"""原厂机身存储、删除与 v7 信道管理在模拟 NOR 的对照。"""
import argparse
import ctypes as ct
import hashlib
import json
from pathlib import Path
import struct
import tempfile

from compare_stock import STOCK_HASH
from fwtool import unpack_firmware
from replay_settings import END, OWNER, MEMORY, ArmSettings, Original, Storage, R
from replay_startup_channels import NOR_HASH, fixture, RUNTIME


def source_at(data, source):
    return data[64*source:64*(source+1)]


def sample(raw, elf, model, initial):
    # 在实际机器快照的副本上准备三个空目标槽。源使用该侧真实的 64 B 记录。
    source = 22
    src = source_at(initial, source)
    hz = struct.unpack_from('<I', src)[0] * 10
    band = initial[0x11000 + source] & 15
    output = []
    for dst in (0, 512, 998):
        data = bytearray(initial)
        data[0x11000+dst] = 0xff
        old = Original(raw, data)
        state = bytearray(124)
        state[:64] = src
        state[64:68] = src[:4]
        state[0x71] = band
        old.uc.mem_write(RUNTIME, bytes(state))
        old.run(0x080105ac, registers=zip(R, (dst, 0, RUNTIME, 2)), max_instructions=150000)
        model.start(data)
        assert model.lib.simulate_save(0, source, hz, 0, dst, src[0x15])
        assert bytes(model.data[:OWNER]) == old.nor[:OWNER]
        assert source_at(bytes(model.data), dst) == src and model.data[0x11000+dst] == band
        old.run(0x08010754, registers=zip(R, (dst, 0, 0)), max_instructions=150000)
        assert model.lib.settings_delete_memory(dst)
        assert bytes(model.data[:OWNER]) == old.nor[:OWNER]
        assert source_at(old.nor, dst) == src and old.nor[0x11000+dst] == 255
        output.append({'target': dst+1, 'saved_hz': hz, 'stock_programs': old.log,
                       'record_bytes_kept_after_delete': 64})

    # 由实际按键进入新页面；确认前退出应完全保留每个 NOR 字节。
    nor = bytearray(initial)
    panel = ArmSettings(elf, nor)
    before = panel.state()
    keys = (17,17,1,9,9,9)
    for i, key in enumerate((*keys,18)):
        panel.call('panel_key',key, 40+8*i)
    assert nor == initial and not panel.changes
    for i, key in enumerate((*keys,17,18)):
        panel.call('panel_key',key, 120+8*i)
    assert panel.changes and (nor[0x11000+998] & 15) < 7 and panel.state() == before
    # 在同一个 ELF 的面板里查 CH999，再从管理页删除，验证属性缓存立即失效。
    for i,key in enumerate((9,9,9,17)):
        panel.call('panel_key', key, 200+8*i)
    assert panel.state()['sides']['AB'.index(before['active'])] == 999
    for i,key in enumerate((17,17,2,9,9,9,17,18)):
        panel.call('panel_key', key, 300+8*i)
    assert nor[0x11000+998] == 255 and not panel.call('channels_read', 998, 0x21000000)
    return output


def faults(model, initial):
    source, dst = 22, 998
    data = bytearray(initial[:END])
    hz = struct.unpack_from('<I', data, 64*source)[0] * 10
    put = lambda: model.lib.simulate_save(0, source, hz, 0, dst, 0)
    model.lib.simulate_save.restype = ct.c_bool
    model.lib.settings_delete_memory.restype = ct.c_bool
    model.start(data)
    model.choose(0, 18)
    assert model.lib.settings_flush()  # 三扇区旧版已经登记，第四个扇区仍可归他用。
    data = bytearray(bytes(model.data))
    for address in (OWNER+16, MEMORY, MEMORY+2000):
        blocked = bytearray(data)
        blocked[address] = 0x7e
        model.start(blocked)
        assert not put() and not model.ops()
        model.choose(0,19)
        assert model.lib.settings_flush() and model.data[address] == 0x7e
    model.start(data)
    assert put()
    assert model.lib.settings_delete_memory(dst)
    # 保留有效扩展归属和完结的旧事务，让下一轮经过日志重用分支。
    data = bytearray(bytes(model.data))
    for pos in range(4096):
        if pos // 64 != dst % 64:
            data[0xf000+pos] = 0x3d ^ (pos % 256)
    data[64*dst:64*(dst+1)] = b'\xff'*64
    model.start(data)
    assert put()
    expected = bytes(model.data[:OWNER])
    ops = model.ops()
    assert expected != data[:OWNER]
    cases = 0
    for stop in range(1, len(ops)+1):
        for torn in range(3):
            model.start(data)
            model.var('trip').value = stop
            model.var('tear').value = torn
            assert not put()
            assert model.lib.simulate_boot(), (stop,torn,ops[stop-1])
            actual = bytes(model.data[:OWNER])
            assert actual in (data[:OWNER], expected), (stop,torn,ops[stop-1])
            assert put() and bytes(model.data[:OWNER]) == expected, (stop,torn,ops[stop-1])
            cases += 1
    # 对现有不同信道覆盖时保留上行、方向、亚音等原始字段；删除仅标记属性。
    model.start(initial)
    original = source_at(initial, 15)
    assert model.lib.simulate_save(0, source, hz, 0, 15, 1)
    current = bytes(model.data[64*15:64*16])
    updated = {0,1,2,3,0x0d,0x0e,0x15,0x17,*range(0x18,0x28)}
    assert all(b == original[i] for i,b in enumerate(current) if i not in updated)
    assert model.lib.settings_delete_memory(15) and bytes(model.data[64*15:64*16]) == current
    assert not model.lib.settings_delete_memory(999)
    assert not model.lib.simulate_save(0, 1006, hz, 0, dst, 0)
    return {'paired_power_cut_cases':cases,'existing_rx_fields_only':True,'foreign_extension_regions':3}


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('stock',type=Path)
    parser.add_argument('elf',type=Path)
    parser.add_argument('nor',type=Path,nargs='?')
    args=parser.parse_args()
    raw=unpack_firmware(args.stock.read_bytes()).raw
    assert hashlib.sha256(raw).hexdigest() == STOCK_HASH
    with tempfile.TemporaryDirectory(prefix='k10-channel-store-') as tmp:
        model=Storage(Path(tmp))
        model.lib.simulate_save.restype = model.lib.settings_delete_memory.restype = ct.c_bool
        synthetic=fixture()
        report={'stock_sha256':STOCK_HASH,'synthetic':sample(raw,args.elf,model,synthetic)}
        if args.nor:
            data=args.nor.read_bytes()
            assert hashlib.sha256(data).hexdigest() == NOR_HASH
            report['factory_backup']=sample(raw,args.elf,model,data)
        report['fault_injection']=faults(model,synthetic)
    print(json.dumps(report,indent=2))


if __name__ == '__main__':
    main()
