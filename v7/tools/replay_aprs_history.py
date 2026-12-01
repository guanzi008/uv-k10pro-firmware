#!/usr/bin/env python3
"""回放原厂 APRS 历史页、启动环索引、机身浏览和 SPI 页提交的模拟断电。"""
import argparse
import hashlib
import json
from pathlib import Path
import struct
import tempfile

from unicorn import UC_HOOK_CODE
from unicorn.arm_const import UC_ARM_REG_PC, UC_ARM_REG_LR, UC_ARM_REG_SP

from replay_aprs import CFG, DATA, DEST, OUT, R, DeviceTx, Official, candidate_message, render_text, sample_nor
from replay_arm import FRAME
from replay_settings import Storage, OWNER
from replay_startup_channels import NOR_HASH
from compare_stock import STOCK_HASH
from fwtool import unpack_firmware

BASE, SIZE = 0x22000, 0x4000


def framed(raw):
    value = 0xffff
    for byte in raw:
        value ^= byte
        for _ in range(8):
            value = (value >> 1) ^ (0x8408 if value & 1 else 0)
    return raw + struct.pack('<H', value ^ 0xffff)


class OriginalHistory(Official):
    def __init__(self, raw, nor):
        super().__init__(raw, nor)
        self.uc.mem_map(0x50000000, 0x2000)
        self.radio[12] = 0
        self.pages = []
        for addr in (0x8019d80, 0x800542c, 0x8005370, 0x8011df8, 0x8006d20):
            self.uc.hook_add(UC_HOOK_CODE, self.observe, begin=addr, end=addr)

    def observe(self, uc, address, *_):
        if address == 0x8019d80:
            slot, ptr, count = (uc.reg_read(r) for r in R[:3])
            assert count == 256 and BASE <= slot < BASE + 3 * SIZE
            self.pages.append((slot, bytes(uc.mem_read(ptr, count))))
        uc.reg_write(UC_ARM_REG_PC, uc.reg_read(UC_ARM_REG_LR))

    def receive(self, frame):
        self.uc.mem_write(0x2000383c, frame[:-2])
        self.uc.mem_write(0x20000330, struct.pack('<H', len(frame) - 2))
        self.execute(0x08004ca0)


def comparisons(raw, elf, storage):
    nor = sample_nor(b'')
    nor[0x1e007] = 255
    stock = OriginalHistory(raw, nor)
    dev = DeviceTx(elf, nor)
    storage.start(nor)
    saves = []
    def commit(uc, *_):
        address, ptr = (uc.reg_read(r) for r in R[:2])
        data = bytes(uc.mem_read(ptr, 256))
        ok = storage.lib.settings_aprs_history_page(address, data)
        assert ok
        nor[address:address+256] = bytes(storage.data[address:address+256])
        saves.append((address, data))
        uc.reg_write(R[0], 1)
        uc.reg_write(UC_ARM_REG_PC, uc.reg_read(UC_ARM_REG_LR))
    addr = dev.symbol['settings_aprs_history_page'] & ~1
    dev.uc.hook_add(UC_HOOK_CODE, commit, begin=addr, end=addr)
    dev.write32(0x4002105c, 0x8103)
    for u in (dev.uc, stock.uc):
        u.mem_write(0x40002818, struct.pack('<II', 0x6b04, 0x3063))
    header = bytes.fromhex('82a0a88aa6a866848ea88aa6a87903f0')
    prefixes = (b'!', b'=', b'/', b'@', b"'", b'`', b';', b')', b'!!', b'#', b'*', b'_', b'$W',
                b'$G', b'$B', b'>', b'?', b'T', b'~')
    messages = (b':AA1ABC-12:hello', b':AA1ABC-12:hello{1234', b':AA1ABC-12:ack1', b':AA1ABC-12:rej4',
                b':AA1ABC-12:ACK4', b':UNKNOWN  :hello', b':ALL      :hello')
    count = 0
    for mask in (255, 0, 0x55, 0xaa):
        stock.uc.mem_write(0x200029b8 + 23, bytes([mask]))
        nor[0x1e007] = mask
        for data in (*(p + b'4512.00N/12015.00E>' for p in prefixes), *messages):
            frame = framed(header + data)
            stock.pages.clear()
            saves.clear()
            stock.receive(frame)
            dev.uc.mem_write(DATA, frame)
            assert dev.call('aprs_unpack', OUT, DATA, len(frame))
            assert dev.call('aprs_history_receive', OUT, DATA, len(frame))
            assert len(stock.pages) == len(saves), (mask, data, stock.pages, saves)
            if saves:
                sa, sp = stock.pages[0]
                va, vp = saves[0]
                end = 24 + len(frame) - 2 + 1
                assert (sa, sp[:end]) == (va, vp[:end]), (data, sa, va, sp[:end], vp[:end])
                assert not any(vp[end:])  # 不将原厂临时栈的尾部垃圾数据复制到记录。
            count += 1
    # 发件从真实机身按键和 TIM16 完成分支触发，历史的标题是对方的呼号。
    dev.call('side_keys_init')
    dev.call('side_key_event', 25, 1, 1, 0)
    for t, key in enumerate((2, 2, 12, 2, 1, 17, 4, 4, 12, 4, 4, 4, 17, 17)):
        dev.call('panel_key', key, t * 30)
    dev.call('panel_poll', 500)
    assert dev.read32(0x40014400) and dev.rf_register[0x33] & 32
    for _ in range(2000):
        dev.write32(0x40014410, 1)
        dev.call('TIM16_IRQHandler')
        if not dev.read32(0x40014400):
            break
    dev.call('panel_poll', 1800)
    assert saves[-1][0] == BASE + 2 * SIZE
    assert saves[-1][1][8:12] == b'AA1\0'
    assert saves[-1][1][24:24+len(stock.message(b'AA1', b'HI', 0))-2] == stock.message(b'AA1', b'HI', 0)[:-2]
    for key, title in ((3, 'REPORTS'), (4, 'RECEIVED'), (5, 'SENT')):
        dev.call('panel_key', key, 1810)
        assert title in render_text(dev)
        dev.call('panel_key', 13, 1820)
        dev.call('panel_key', 12, 1830)
        dev.call('panel_key', 17, 1840)
    return count


def power_cuts(store):
    addr = BASE + 63 * 256
    data = bytearray(b'\xff' * (0xc4000))
    # 同一扇区的相邻槽带独立历史，便于检查读改写后的原文。
    for j in range(addr - 0xf00, addr):
        data[j] = j % 239
    new = struct.pack('<I', 91) + bytes(i % 251 for i in range(252))
    result = {}
    for name in ('empty', 'occupied'):
        if name == 'occupied':
            data[addr:addr + 256] = struct.pack('<I', 27) + b'z' * 252
            data[OWNER:OWNER+16] = b'K10V7-SETTINGS2\0'
        store.start(data)
        assert store.lib.settings_aprs_history_page(addr, new)
        ops = list(store.ops())
        if name == 'empty':
            assert len(ops) == 3 and not any(cmd == 0x20 for cmd, _ in ops)
        for i in range(1, len(ops)+1):
            for tear in range(3):
                store.start(data)
                store.var('trip').value = i
                store.var('tear').value = tear
                assert not store.lib.settings_aprs_history_page(addr, new)
                assert store.lib.simulate_boot(), (name, i, tear)
                observed = bytes(store.data[addr:addr+256])
                assert observed == new or (name == 'occupied' and observed == data[addr:addr+256]) or \
                       (name == 'empty' and observed[3] & 128), (name, i, tear)
                assert bytes(store.data[addr-0xf00:addr]) == data[addr-0xf00:addr]
                assert store.lib.settings_aprs_history_page(addr, new)
                assert bytes(store.data[addr:addr+256]) == new
        result[name] = 3 * len(ops)
    for invalid in (BASE-256, BASE+1, BASE+3*SIZE):
        assert not store.lib.settings_aprs_history_page(invalid, new)
    return result


def retained(elf, raw, nor):
    dev = DeviceTx(elf, sample_nor(b''))
    dev.nor[BASE:BASE+3*SIZE] = nor[BASE:BASE+3*SIZE]
    stock = OriginalHistory(raw, dev.nor)
    count = 0
    for ring in range(3):
        base = BASE + ring * SIZE
        stock.execute(0x080070d8, base, 0x20001300, 0x20001304, 0x20001308)
        used, = struct.unpack('<H', stock.uc.mem_read(0x20001300, 2))
        last = stock.uc.mem_read(0x20001308, 1)[0]
        for age in range(used):
            hdr = base + (last - age) % 64 * 256
            assert dev.call('aprs_history_read', ring, age, OUT)
            assert bytes(dev.uc.mem_read(OUT, 10)).partition(b'\0')[0] == nor[hdr+8:hdr+20].partition(b'\0')[0]
            count += 1
        assert not dev.call('aprs_history_read', ring, used, OUT)
    # 在槽边界及有符号序号溢出附近分别绕环，读取 64 条历史。
    template = bytearray(nor[BASE:BASE+256])
    for biggest, newest in ((63, 63), (86, 22), (17, 42)):
        for age in range(64):
            seq = (biggest - age) & 0x7fffffff
            slot = (newest - age) % 64
            struct.pack_into('<I', template, 0, seq)
            template[8:14] = f'AA{age:04d}'.encode()
            dev.nor[BASE+2*SIZE+slot*256:BASE+2*SIZE+(slot+1)*256] = template
        for age in range(64):
            assert dev.call('aprs_history_read', 2, age, OUT)
            assert bytes(dev.uc.mem_read(OUT, 6)) == f'AA{age:04d}'.encode()
    return count


def clear_power_cuts(store):
    data = bytearray(b'\xff' * 0xc4000)
    data[OWNER:OWNER+16] = b'K10V7-SETTINGS2\0'
    # 用非空的相邻两张表和预置短信作哨兵，目标每个扇区也都含不同的历史数据。
    for i in range(4*SIZE):
        data[BASE+i] = (i+13*(i//4096)) % 251
    addr = BASE+SIZE
    original, cleared = data[addr:addr+SIZE], b'\xff'*SIZE
    store.start(data)
    assert store.lib.settings_clear_aprs_ring(1)
    ops = store.ops()
    assert [a for op,a in ops if op == 0x20] == list(range(addr,addr+SIZE,4096))
    for trip in range(1,len(ops)+1):
        for tear in range(3):
            store.start(data)
            store.var('trip').value = trip
            store.var('tear').value = tear
            assert not store.lib.settings_clear_aprs_ring(1)
            assert store.lib.simulate_boot(), (trip,tear)
            observed = bytes(store.data[addr:addr+SIZE])
            assert observed == original or observed == cleared, (trip,tear)
            assert bytes(store.data[:addr]) == data[:addr]
            assert bytes(store.data[addr+SIZE:OWNER]) == data[addr+SIZE:OWNER]
            assert store.lib.settings_clear_aprs_ring(1)
            assert bytes(store.data[addr:addr+SIZE]) == cleared
    # 第一扇区擦除时掉电，关机期间若别的固件更新第二扇区，启动时保留该扇区及其后续内容。
    first_erase = ops.index((0x20, addr)) + 1
    for tear in range(3):
        store.start(data)
        store.var('trip').value, store.var('tear').value = first_erase, tear
        assert not store.lib.settings_clear_aprs_ring(1)
        store.data[addr + 4096] ^= 0x80
        updated = bytes(store.data[addr + 4096:addr + SIZE])
        assert store.lib.simulate_boot()
        assert bytes(store.data[addr:addr + 4096]) == cleared[:4096]
        assert bytes(store.data[addr + 4096:addr + SIZE]) == updated
        assert store.lib.simulate_boot()
        assert bytes(store.data[addr + 4096:addr + SIZE]) == updated
    # 清理旧日志时掉电，已经清空后新收到的内容须能在重启后保留。
    store.start(data)
    assert store.lib.settings_clear_aprs_ring(1)
    store.data[addr] = 0
    completed = bytes(store.data)
    store.start(completed)
    assert store.lib.settings_clear_aprs_ring(0)
    reuse = store.ops()
    header_erase = next(i for i,op in enumerate(reuse,1) if op == (0x20,OWNER+4096))
    for trip in range(1,header_erase+1):
        for tear in range(3):
            store.start(completed)
            store.var('trip').value,store.var('tear').value = trip,tear
            assert not store.lib.settings_clear_aprs_ring(0)
            assert store.lib.simulate_boot() and store.data[addr] == 0
            assert bytes(store.data[BASE:BASE+SIZE]) == data[BASE:BASE+SIZE]
    store.start(data)
    assert not store.lib.settings_clear_aprs_ring(3) and not store.ops()
    data[OWNER:OWNER+16] = b'?FOREIGN STORAGE'
    store.start(data)
    assert not store.lib.settings_clear_aprs_ring(1) and not store.ops()
    return dict(clear_interruption_cases=3*len(ops),journal_reuse_cases=3*header_erase,
                external_update_preserved_cases=3, foreign_journal_preserved=True,invalid_ring_rejected=True)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('stock', type=Path)
    p.add_argument('elf', type=Path)
    p.add_argument('--nor', type=Path)
    a = p.parse_args()
    raw = unpack_firmware(a.stock.read_bytes()).raw
    assert hashlib.sha256(raw).hexdigest() == STOCK_HASH
    with tempfile.TemporaryDirectory() as d:
        storage = Storage(Path(d))
        formats = comparisons(raw, a.elf, storage)
        cuts = power_cuts(storage)
        clear = clear_power_cuts(storage)
    report = {'factory_type_filter_and_storage_cases': formats, 'archive_page_interruption_cases': cuts,
              'clear_history': clear,
              'operator_history_pages': 3}
    if a.nor:
        saved = a.nor.read_bytes()
        assert hashlib.sha256(saved).hexdigest() == NOR_HASH
        report.update(existing_factory_records=retained(a.elf, raw, saved), ring_wrap_reads=192, nor_sha256=NOR_HASH)
    print(json.dumps(report, indent=2))


if __name__ == '__main__':
    main()
