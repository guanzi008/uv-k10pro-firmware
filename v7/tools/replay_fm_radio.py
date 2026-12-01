#!/usr/bin/env python3
"""执行广播收音机原厂装载、Si4732 调谐，以及 v7 面板输入和 NOR 保存。"""
import argparse
import ctypes as ct
import hashlib
import json
from pathlib import Path
import struct
import tempfile

from unicorn import UC_HOOK_CODE
from unicorn.arm_const import UC_ARM_REG_R0
from fwtool import unpack_firmware
from replay_broadcast import Original, Radio
from replay_settings import ArmSettings, Storage
from replay_startup_channels import STOCK_HASH, fixture


class WritableRadio(Radio):
    def __init__(self, elf, nor):
        super().__init__(elf, nor)
        self.changes = []
        for name, fn in (('nor_settings_program', ArmSettings.program), ('nor_settings_erase', ArmSettings.erase)):
            a = self.symbol[name] & ~1
            self.uc.hook_add(UC_HOOK_CODE, lambda uc, *_, f=fn: f(self, uc), begin=a, end=a)


def compare(raw, elf, nor):
    stock = Original(raw, nor)
    stock.start(nor)
    stock.uc.mem_write(0x2000006c, b'\x01')
    stock.run(0x0800f49c, max_instructions=150000)
    def rd(addr, size):
        return int.from_bytes(stock.uc.mem_read(addr, size), 'little')
    tuned = rd(0x200001e4, 4) // 1000
    step = rd(0x200001ee, 2) // 1000
    saved = rd(0x200025b9, 1) + 1 if rd(0x200025b8, 1) else None
    candidate = WritableRadio(elf, nor)
    stock.settings(32768)
    original = stock.start_mode(0, tuned * 10)
    candidate.commands.clear()
    candidate.keys(1)
    assert candidate.call('receiver_current') == 8
    cmds = [c for c in candidate.commands if c[0] in (1, 0x12, 0x20)]
    cmds = cmds[cmds.index(bytes.fromhex('011005')):]
    assert cmds[:-1] == original[:-1] and cmds[-1] == original[-1] + b'\0'
    assert candidate.freq_word == tuned and candidate.gate()
    assert bool(saved) == any(s.startswith('PRESET ') for s in candidate.screen())
    if saved:
        assert f'PRESET {saved}' in candidate.screen()
    return candidate, {'frequency_10kHz': tuned, 'step_10kHz': step, 'preset': saved}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('stock', type=Path)
    parser.add_argument('elf', type=Path)
    parser.add_argument('nor', type=Path, nargs='?')
    args = parser.parse_args()
    raw = unpack_firmware(args.stock.read_bytes()).raw
    assert hashlib.sha256(raw).hexdigest() == STOCK_HASH
    cases = []
    for region in (0, 1, 255):
        for memory in (0, 1):
            nor = fixture()
            low = 7600 if region == 0 else 8600
            nor[0x13030] = region
            nor[0x12000] = 0   # 在原厂和 v7 都明确选择广播 FM。
            nor[0x12100:0x12104] = bytes((memory, 7, 0, region))
            struct.pack_into('<I', nor, 0x12108, (low + 29) * 1000 + 971)
            for i in (5, 9):
                struct.pack_into('<I', nor, 0x12110 + 8*i, (low + i*12) * 1000 + 333)
            cand, case = compare(raw, args.elf, nor)
            cases.append(case)
            cand.keys(13)
            expected = low + 5 * 12 if memory else case['frequency_10kHz'] + case['step_10kHz']
            assert cand.freq_word == expected
            cand.keys(12)
            assert cand.freq_word == case['frequency_10kHz']
    if args.nor:
        nor = bytearray(args.nor.read_bytes())
        nor[0x12000] = 0
        _, snap = compare(raw, args.elf, nor)
    else:
        snap = None
    # 经面板输入、存台、退出保存、重新上电，检查同扇区所有非目标字节。
    before = bytes(nor[0x12000:0x13000])
    cand = WritableRadio(args.elf, nor)
    cand.keys(1, 0, 8, 7, 5, 0, 17)
    assert cand.freq_word == 8750 and cand.gate()
    cand.keys(0, 2, 0, 0, 0, 0, 17)
    assert cand.freq_word == 8750 and 'FREQ OUT OF RANGE' in cand.screen()
    cand.keys(2, 3, 2, 17)
    assert 'PRESET SAVED' in cand.screen()
    cand.keys(18)
    changed = set(i for i, (a,b) in enumerate(zip(before, nor[0x12000:0x13000])) if a != b)
    assert changed <= {0x100, 0x101, *range(0x108,0x10d), *range(0x208,0x210)}
    assert struct.unpack_from('<I', nor, 0x12208)[0] == 8750000
    reboot = WritableRadio(args.elf, nor)
    reboot.keys(1)
    assert reboot.freq_word == 8750 and '87.50 MHz' in reboot.screen()
    # 原切台、无改动重复保存和不同扇区的字节保护也在 SPI 模型重放。
    with tempfile.TemporaryDirectory(prefix='k10-fm-nor-') as tmp:
        model = Storage(Path(tmp))
        model.start(nor)
        model.lib.settings_fm_preset.restype = model.lib.settings_fm_state.restype = ct.c_bool
        assert model.lib.settings_fm_preset(31, 8760) and model.lib.settings_fm_state(1, 31, 8760)
        ops = model.ops()
        assert model.lib.settings_fm_preset(31, 8760) and model.lib.settings_fm_state(1, 31, 8760)
        assert model.ops() == ops and not model.lib.settings_fm_preset(32, 8760)
        assert not model.lib.settings_fm_state(0, 0, 0)
    print(json.dumps({'stock_sha256': STOCK_HASH, 'regions_and_modes': cases, 'archived_nor_fm': snap,
                      'reboot_MHz': 87.50, 'preset_save_slot': 32, 'physical_radio': False}, indent=2))


if __name__ == '__main__':
    main()
