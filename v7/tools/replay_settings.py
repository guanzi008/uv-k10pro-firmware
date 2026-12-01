#!/usr/bin/env python3
"""回放原厂书签保存、v7 面板重启与 SPI NOR 擦写中的断电。"""
import argparse
import ctypes as ct
import hashlib
import json
from pathlib import Path
import struct
import subprocess
import tempfile

from unicorn import UC_HOOK_CODE
from unicorn.arm_const import (UC_ARM_REG_LR, UC_ARM_REG_PC, UC_ARM_REG_R0, UC_ARM_REG_R1, UC_ARM_REG_R2,
                               UC_ARM_REG_R3, UC_ARM_REG_R5, UC_ARM_REG_R6, UC_ARM_REG_R7)
from compare_stock import STOCK_HASH
from fwtool import unpack_firmware
from replay_startup_channels import NOR_HASH, PanelStartup, StockStartup, fixture

ROOT = Path(__file__).resolve().parents[1]
OWNER, MANIFEST, IMAGE, MEMORY, END = 0xc0000, 0xc1000, 0xc2000, 0xc3000, 0xc4000
VFO, GENERAL, BOOK = 0x10000, 0x13000, 0x15000
R = (UC_ARM_REG_R0, UC_ARM_REG_R1, UC_ARM_REG_R2, UC_ARM_REG_R3)


class Original(StockStartup):
    def __init__(self, raw, data):
        super().__init__(raw)
        self.log = []
        self.sectors = []
        self.start(bytearray(data))
        self.uc.mem_write(0x20000048, b'\xff' * 4)
        for addr, callback in ((0x08019d80, self.write_request), (0x08019c74, self.erase),
                               (0x08019ed8, self.program_page)):
            self.uc.hook_add(UC_HOOK_CODE, callback, begin=addr, end=addr)

    def write_request(self, uc, *unused):
        address, src, count, trim = (uc.reg_read(r) for r in R)
        self.log.append((address, count, trim))

    def erase(self, uc, *unused):
        address = uc.reg_read(R[0])
        assert address % 4096 == 0
        self.nor[address:address + 4096] = b'\xff' * 4096
        self.sectors.append(address)
        uc.reg_write(UC_ARM_REG_PC, uc.reg_read(UC_ARM_REG_LR))

    def program_page(self, uc, *unused):
        src, address, count = (uc.reg_read(r) for r in R[:3])
        assert 0 < count <= 256 - address % 256
        data = uc.mem_read(src, count)
        for i, b in enumerate(data):
            self.nor[address+i] &= b
        uc.reg_write(UC_ARM_REG_PC, uc.reg_read(UC_ARM_REG_LR))

    def key(self, number):
        self.run(0x0800a04c, registers=zip(R, (number, 1, 0)))
        # 原厂将按下所积累的请求转成释放时处理的几个标志。
        self.run(0x080088e4, 0x0800898c,
                 ((UC_ARM_REG_R5, 0), (UC_ARM_REG_R6, 0x200003e0), (UC_ARM_REG_R7, 1)))
        assert not self.log, self.log
        self.run(0x080083d0, 0x08008498, zip(R, (number, 0, 0)), max_instructions=150000)


class Storage:
    def __init__(self, directory, *, bk1080=False):
        bsp = ROOT / 'third_party/k10pro'
        so = directory / 'settings.so'
        cmd = ['cc', '-std=c11', '-O2', '-shared', '-fPIC', '-Wall', '-Wextra', '-Werror',
               '-DK10_FEATURE_WX=1', f'-DK10_FEATURE_BK1080={int(bk1080)}',
               '-I' + str(bsp/'tests/mocks'), '-I' + str(bsp/'firmware/include'),
               '-I' + str(ROOT/'include'), '-I' + str(ROOT/'board'), str(ROOT/'src/settings.c'), str(ROOT/'board/cps_layout.c'), str(ROOT/'board/cps_picture.c'), str(ROOT/'board/checksum.c'),
               str(bsp/'firmware/src/spi_nor.c'), str(ROOT/'tests/settings_nor.c'), '-o', str(so)]
        subprocess.run(cmd, check=True)
        self.lib = ct.CDLL(str(so))
        for symbol in ('simulate_boot', 'settings_flush', 'nor_settings_erase', 'nor_settings_program'):
            getattr(self.lib, symbol).restype = ct.c_bool
        self.data = (ct.c_uint8 * END).in_dll(self.lib, 'flash_model')
        self.addrs = (ct.c_uint32 * 256).in_dll(self.lib, 'op_addresses')
        self.cmds = (ct.c_uint32 * 256).in_dll(self.lib, 'op_commands')

    def start(self, data):
        ct.memmove(self.data, bytes(data[:END]), END)
        assert self.lib.simulate_boot()

    def var(self, name):
        return ct.c_uint.in_dll(self.lib, name)

    def ops(self):
        count = self.var('op_count').value
        return list(zip(self.cmds[:count], self.addrs[:count]))

    def choose(self, side, index, hz=0):
        self.lib.settings_choose(side, index, hz)


def book_check(raw, elf, model, initial):
    results = []
    wx = 'channels_weather' in PanelStartup(elf).symbol
    cases = [(15, 13), (1004, 13)]
    if wx:
        cases.extend([(1007, 13), (1007, 12)])
    for starting, key in cases:
        data = bytearray(initial)
        struct.pack_into('<2H', data, BOOK, 22, starting)
        data[GENERAL + 12] = 2
        stock = Original(raw, data)
        stock.key(key)
        model.start(data)
        if starting == 1004:
            addr = VFO + 5 * 128 + 64
            hz = struct.unpack_from('<I', stock.nor, addr)[0] * 10
            assert (addr, 64, 0) in stock.log, stock.log
            model.choose(1, 65535, hz)
        else:
            addr = BOOK
            assert stock.log == [(BOOK, 16, 1)], stock.log
            model.choose(1, struct.unpack_from('<H', stock.nor, BOOK + 2)[0])
        assert model.lib.settings_flush()
        stock_state = StockStartup(raw).start(stock.nor)
        # 两边输入相同键码，实际执行 v7 ARM 的静噪、翻台和释放保存，再从同一 NOR 冷启动。
        arm_data = bytearray(data)
        arm = ArmSettings(elf, arm_data)
        arm.call('panel_key', key, 100)
        assert not arm.changes and arm.call('settings_flush') and arm.changes
        assert ArmSettings(elf, arm_data).state() == stock_state
        panel_state = PanelStartup(elf).start(bytes(model.data))
        assert panel_state == stock_state, (panel_state, stock_state)
        if addr == BOOK:
            assert bytes(model.data[BOOK:BOOK+16]) == stock.nor[BOOK:BOOK+16]
        else:
            assert bytes(model.data[addr:addr+4]) == stock.nor[addr:addr+4]
        results.append(dict(key=key, initial_index=starting, stock_requested_write=stock.log,
                            reboot_indices=stock_state['sides'], reboot_hz=stock_state['tuned_hz']))
    for watch in (0, 1, 2):
        data = bytearray(initial)
        data[GENERAL] = 1
        data[GENERAL+12] = watch
        stock = Original(raw, data)
        # A/B 在不同的面板键位映射上使用同一动作函数。
        stock.run(0x0800a2a4, registers=zip(R, (1, 0)))
        stock.run(0x080088e4, 0x0800898c,
                  ((UC_ARM_REG_R5, 0), (UC_ARM_REG_R6, 0x200003e0), (UC_ARM_REG_R7, 1)))
        assert not stock.log
        stock.run(0x08008442, 0x08008498, ((UC_ARM_REG_R5, 0),), max_instructions=150000)
        assert stock.log == [(GENERAL, 296, 1)]
        model.start(data)
        model.lib.settings_main_side(stock.nor[GENERAL])
        assert model.lib.settings_flush()
        for ofs in (0, 12):
            assert model.data[GENERAL + ofs] == stock.nor[GENERAL + ofs]
        results.append(dict(initial_dual_watch=watch, main=stock.nor[GENERAL], watch=stock.nor[GENERAL+12],
                            stock_requested_write=stock.log))
    return results


class ArmSettings(PanelStartup):
    def __init__(self, elf, nor):
        super().__init__(elf)
        self.nor = nor
        self.changes = []
        for name, hook in (('nor_settings_erase', self.erase), ('nor_settings_program', self.program)):
            addr = self.symbol[name] & ~1
            self.uc.hook_add(UC_HOOK_CODE, hook, begin=addr, end=addr)
        self.write32(self.symbol['capacity'], 0x400000)
        self.start(nor)

    def erase(self, uc, *unused):
        addr = uc.reg_read(R[0])
        assert addr % 4096 == 0 and (addr < VFO or 0x22000 <= addr < 0x2e000 or addr in (0x11000, 0x12000, 0x16000, 0x1a000, 0x1e000,
                                                            BOOK, GENERAL, VFO, IMAGE, MANIFEST, MEMORY))
        self.nor[addr:addr+4096] = b'\xff' * 4096
        self.changes.append(addr)
        uc.reg_write(R[0], 1)
        self.skip_delay(uc, 0, 0, None)

    def program(self, uc, *unused):
        addr, src, length = (uc.reg_read(r) for r in R[:3])
        assert addr < VFO or addr - addr % 4096 in (0x11000, 0x12000, 0x16000, 0x1a000, 0x1e000, OWNER, BOOK,
                                                   GENERAL, VFO, IMAGE, MANIFEST, MEMORY)
        assert 0 < length <= 256 - addr % 256
        for i, b in enumerate(uc.mem_read(src, length)):
            self.nor[addr+i] &= b
        self.changes.append(addr)
        uc.reg_write(R[0], 1)
        self.skip_delay(uc, 0, 0, None)


def arm_key_reboot(elf, data):
    nor = bytearray(data)
    lab = ArmSettings(elf, nor)
    steps = [[10], [17, 6, 0, 1, 6, 17], [17, 7, 4, 3, 5, 1, 5, 0, 17]]
    if 'channels_weather' in lab.symbol:
        steps.append([17, 0, 0, 9])
    result = []
    for keys in steps:
        for i, key in enumerate(keys):
            lab.call('panel_key', key, 10 + i * 8)
        desired = lab.state()
        assert not lab.changes, '按下阶段提前修改了 NOR'
        assert lab.call('settings_flush') and lab.changes
        lab = ArmSettings(elf, nor)
        assert lab.state() == desired and not lab.changes
        result.append(dict(keys=keys, side=desired['active'], display=desired['sides'], hz=desired['tuned_hz']))
    return result


def damage_tests(model, initial):
    # 为每页放入非 FF 数据，使整个原厂设置扇区都必须在断电后逐字节保留。
    source = bytearray(initial[:END])
    for i in range(16, 4096):
        source[BOOK+i] = (i * 13 + 31) & 255
    wanted = bytearray(source)
    struct.pack_into('<H', wanted, BOOK, 998)
    struct.pack_into('<H', wanted, BOOK+8, 998)
    model.start(source)
    model.choose(0, 998)
    assert model.lib.settings_flush()
    ops = model.ops()
    assert bytes(model.data[:OWNER]) == wanted[:OWNER]
    first_commit = bytes(model.data)
    for addr in (0x1, 0x14000, 0x19000, OWNER, 0x20000, 0x50000, 0xb0000, END):
        assert not model.lib.nor_settings_erase(addr)
    assert not model.lib.nor_settings_program(0x20000, b'A', 1)
    assert not model.lib.nor_settings_program(BOOK + 255, b'AB', 2)
    assert model.ops() == ops
    model.choose(0, 998)
    assert model.lib.settings_flush() and model.ops() == ops
    count = 0
    for stage in (0, 1):
        base = source if stage == 0 else first_commit
        index = 998 if stage == 0 else 15
        expected = bytearray(base[:OWNER])
        for at in (BOOK, BOOK + 8):
            struct.pack_into('<H', expected, at, index)
        model.start(base)
        model.choose(0, index)
        assert model.lib.settings_flush()
        total = len(model.ops())
        for point in range(1, total + 1):
            for tear in range(3):
                model.start(base)
                model.choose(0, index)
                model.var('trip').value = point
                model.var('tear').value = tear
                assert not model.lib.settings_flush()
                assert model.lib.simulate_boot(), (stage, point, tear)
                actual = bytes(model.data[:OWNER])
                assert actual == base[:OWNER] or actual == expected, (stage, point, tear)
                model.choose(0, index)
                if stage == 0 and point == 1 and tear == 1:
                    # 首次签名残缺时保护第三方数据并保留原厂设置。
                    assert not model.lib.settings_flush() and not model.ops()
                else:
                    assert model.lib.settings_flush(), (stage, point, tear)
                    assert bytes(model.data[:OWNER]) == expected
                count += 1
    for address in (OWNER, OWNER + 33, MANIFEST + 1, IMAGE + 4095):
        data = bytearray(source)
        data[address] = 0x51
        model.start(data)
        model.choose(0, 998)
        assert not model.lib.settings_flush() and not model.ops() and bytes(model.data) == data
    # 单独锁键保留主侧，与 A/B 同时提交时，通用设置只擦一次。
    model.start(source)
    model.lib.settings_key_lock(True)
    assert model.lib.settings_flush() and model.data[GENERAL+4] == 1
    assert (model.data[GENERAL], model.data[GENERAL+12]) == (source[GENERAL], source[GENERAL+12])
    model.start(bytes(model.data))
    model.lib.settings_key_lock(False)
    model.lib.settings_main_side(0)
    assert model.lib.settings_flush() and model.data[GENERAL+4] == 0
    assert model.ops().count((0x20, GENERAL)) == 1
    model.lib.settings_key_lock(True)
    assert model.lib.simulate_boot() and model.lib.settings_flush() and model.data[GENERAL+4] == 0
    # 机身侧键的三个公共开关和锁键/活动侧合并为一次写入。
    model.start(source)
    expected_general = bytearray(source[GENERAL:GENERAL+4096])
    for pos in (5,28,39):
        on = expected_general[pos] == 0
        assert model.lib.settings_general_switch(pos,on)
        expected_general[pos] = int(on)
    model.lib.settings_main_side(0)
    expected_general[0] = 0
    expected_general[12] = 1 if expected_general[12] in (1,2) else 0
    model.lib.settings_key_lock(True)
    expected_general[4] = 1
    assert not model.lib.settings_general_switch(42,True)
    assert model.lib.settings_flush()
    assert bytes(model.data[GENERAL:GENERAL+4096]) == expected_general
    assert model.ops().count((0x20,GENERAL)) == 1
    for side,index,address in ((0,15,15*64+16),(1,1001,VFO+2*128+64+16)):
        data = bytearray(source)
        data[0x11000+index] = 2
        data[0x1b000] = 1
        model.start(data)
        assert model.lib.settings_channel_power(side,index,2) and bytes(model.data[:OWNER]) == data[:OWNER]
        assert model.lib.settings_flush()
        data[address] = 2
        assert bytes(model.data[:OWNER]) == data[:OWNER]
        data[0x1b000] = 0
        model.start(data)
        assert not model.lib.settings_channel_power(side,index,2)
    for cut in (1, 3, 10, 100):
        model.start(source)
        model.var('read_fail').value = cut + model.var('reads').value
        model.choose(0, 998)
        assert not model.lib.settings_flush() and bytes(model.data[:OWNER]) == source[:OWNER]
    model.start(source)
    ct.c_bool.in_dll(model.lib, 'protect').value = True
    model.choose(0, 998)
    assert not model.lib.settings_flush() and not model.ops() and bytes(model.data) == source
    # 正常提交后原厂修改同一扇区，下次上电禁止重放旧副本。
    changed = bytearray(first_commit)
    changed[BOOK+2] ^= 5
    model.start(changed)
    assert bytes(model.data) == changed and not model.ops()
    # 提交项尚未开始擦目标，此时另一程序写入的内容应优先。
    model.start(source)
    model.choose(0, 998)
    model.var('trip').value = next(i for i, (_, addr) in enumerate(ops, 1) if addr == MANIFEST+41)
    model.var('tear').value = 0
    assert not model.lib.settings_flush()
    model.data[BOOK+2] ^= 5
    foreign = bytes(model.data[:OWNER])
    assert model.lib.simulate_boot() and bytes(model.data[:OWNER]) == foreign
    return dict(cut_and_reboot_cases=count, busy_erase_ms=160, full_sector_neighbor_bytes=4080,
                foreign_areas_rejected=4, read_faults=4, write_protected=True,
                later_factory_changes_preserved=True, torn_first_owner_read_only=True, key_lock_and_side_single_commit=True, radio_switches_single_commit=True, channel_and_vfo_power_verified=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('stock', type=Path)
    parser.add_argument('elf', type=Path)
    parser.add_argument('nor', type=Path, nargs='?')
    args = parser.parse_args()
    raw = unpack_firmware(args.stock.read_bytes()).raw
    assert hashlib.sha256(raw).hexdigest() == STOCK_HASH
    with tempfile.TemporaryDirectory(prefix='k10-settings-host-') as tmp:
        storage = Storage(Path(tmp))
        initial = fixture()
        report = {'stock_sha256': STOCK_HASH, 'register_and_sector_replay': book_check(raw, args.elf, storage, initial)}
        if args.nor:
            snapshot = args.nor.read_bytes()
            assert hashlib.sha256(snapshot).hexdigest() == NOR_HASH
            report['snapshot_sha256'] = NOR_HASH
            report['factory_backup_replay'] = book_check(raw, args.elf, storage, snapshot)
        report['v7_arm_keys_and_cold_boot'] = arm_key_reboot(args.elf, initial)
        report['spi_fault_replay'] = damage_tests(storage, initial)
    print(json.dumps(report, indent=2))


if __name__ == '__main__':
    main()
