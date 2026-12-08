#!/usr/bin/env python3
"""中文 8.01.49 的 Si4732 初始化、补丁与调谐对照，仅模拟 I²C、引脚电平和外置 NOR。"""

import argparse
import hashlib
import json
from pathlib import Path
import struct

from unicorn import UC_HOOK_CODE
from unicorn.arm_const import UC_ARM_REG_LR, UC_ARM_REG_PC, UC_ARM_REG_R0, UC_ARM_REG_R1, UC_ARM_REG_R2
from compare_stock import STACK, STOCK_HASH
from fwtool import unpack_firmware
from replay_startup_channels import StockStartup, PanelStartup, fixture

PATCH = 0xa0000
SIZE = 0x3dd8
PATCH_HASH = '343076b9e4726056e8db469834f2610e5683095bf19b41674eb5d5bf0fa3dc9f'


class Original(StockStartup):
    def __init__(self, raw, nor):
        super().__init__(raw)
        self.nor = nor
        for addr in (0x801a86c, 0x801d6ec, 0x801d6fc):
            self.uc.hook_add(UC_HOOK_CODE, self.leave, begin=addr, end=addr)
        self.uc.hook_add(UC_HOOK_CODE, self.command, begin=0x801a8a4, end=0x801a8a4)

    def leave(self, uc, *_):
        uc.reg_write(UC_ARM_REG_PC, uc.reg_read(UC_ARM_REG_LR))

    def command(self, uc, *_):
        self.commands.append(bytes(uc.mem_read(uc.reg_read(UC_ARM_REG_R0), uc.reg_read(UC_ARM_REG_R1))))
        self.leave(uc)

    def settings(self, value):
        self.uc.mem_write(STACK + 6, struct.pack('<H', value))
        self.run(0x800edf4, 0x800ee0a, [(UC_ARM_REG_R0, 0x20002ad8)])
        return struct.unpack('<H', self.uc.mem_read(0x20002af6, 2))[0]

    def start_mode(self, demod, khz):
        self.commands = []
        self.run(0x801a398 if demod <= 1 else 0x801a74c,
                 registers=[(UC_ARM_REG_R0, demod), (UC_ARM_REG_R1, khz * 100)],
                 max_instructions=150000)
        return self.commands


class Radio(PanelStartup):
    def __init__(self, elf, nor, *, open_page=True, spectrum=False):
        super().__init__(elf)
        self.commands = []
        self.freq_word = 0
        self.last_cmd = None
        self.fault_cmd = None
        self.labels = []
        self.nor = nor
        self.uc.mem_write(0x50000410, struct.pack('<I', 0x300))  # PB8/PB9 高电平空闲
        for name, action in [('write_packet', self.write_packet), ('read_packet', self.read_packet),
                             ('frontpanel_draw_text', self.text)]:
            address = self.symbol[name] & ~1
            self.uc.hook_add(UC_HOOK_CODE, action, begin=address, end=address)
        self.start(nor)
        if open_page:
            self.keys(17, 5)
        if spectrum:
            self.keys(8)

    def keys(self, *keys):
        for key in keys:
            self.call('panel_key', key, 100)

    def write_packet(self, uc, *_):
        cmd = bytes(uc.mem_read(uc.reg_read(UC_ARM_REG_R0), uc.reg_read(UC_ARM_REG_R1)))
        self.commands.append(cmd)
        self.last_cmd = cmd[0]
        if self.last_cmd in (0x20, 0x40):
            self.freq_word = int.from_bytes(cmd[2:4], 'big')
        uc.reg_write(UC_ARM_REG_R0, int(self.last_cmd != self.fault_cmd))
        self.skip_delay(uc, 0, 0, None)

    def read_packet(self, uc, *_):
        size = uc.reg_read(UC_ARM_REG_R1)
        response = bytearray(size)
        response[0] = 0x81
        if size >= 4 and self.last_cmd == 0x10:
            response[1] = 0x20
        if size >= 4 and self.last_cmd in (0x22, 0x42):
            response[2:4] = self.freq_word.to_bytes(2, 'big')
        uc.mem_write(uc.reg_read(UC_ARM_REG_R0), bytes(response))
        uc.reg_write(UC_ARM_REG_R0, 1)
        self.skip_delay(uc, 0, 0, None)

    def text(self, uc, *_):
        self.labels.append(bytes(uc.mem_read(uc.reg_read(UC_ARM_REG_R2), 24)).split(b'\0')[0].decode('ascii'))

    def screen(self):
        from replay_arm import FRAME
        self.labels = []
        self.call('panel_draw', FRAME, 1000)
        return self.labels

    def advance(self, n):
        for _ in range(n):
            self.call('receiver_poll', 1000)

    def gate(self):
        return bool(self.uc.mem_read(self.symbol['audio_gate'], 1)[0])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('stock', type=Path)
    parser.add_argument('elf', type=Path)
    parser.add_argument('nor', nargs='?', type=Path)
    args = parser.parse_args()
    raw = unpack_firmware(args.stock.read_bytes()).raw
    assert hashlib.sha256(raw).hexdigest() == STOCK_HASH
    nor = fixture()
    if args.nor:
        snapshot = args.nor.read_bytes()
        patch = snapshot[PATCH:PATCH + SIZE]
        assert hashlib.sha256(patch).hexdigest() == PATCH_HASH
        nor[PATCH:PATCH + SIZE] = patch
    stock = Original(raw, nor)
    examples = {}
    for refclk in (0, 31129, 31130, 32768, 34406, 34407, 65535):
        expected_ref = stock.settings(refclk)
        nor[0x20162:0x20164] = struct.pack('<H', refclk)
        for key, demod, khz in ((2, 1, 198), (3, 1, 999), (4, 1, 6000), (5, 2, 7100), (6, 3, 14200)):
            if demod != 1 and (not args.nor or refclk != 32768):
                continue
            cand = Radio(args.elf, nor, spectrum=True)
            cand.commands.clear()
            orig = stock.start_mode(demod, khz)
            cand.keys(key)
            if demod != 1:
                assert not cand.gate()
                cand.advance((SIZE + 127) // 128 + SIZE // 8)
            # 只剔除 v7 用于确认换台的中断、频率回读、退出 FM 频谱的事务。
            power_cmd = bytes.fromhex('011105' if demod == 1 else '013105')
            selected = cand.commands[cand.commands.index(power_cmd):]
            effective = [c for c in selected if c[0] not in (0x14, 0x42)]
            if demod == 1:
                assert effective[:-1] == orig[:-1] and effective[-1] == orig[-1] + b'\0'
            else:
                assert effective[:-1] == orig and effective[-1] == bytes.fromhex('120001000000')
            assert cand.freq_word == khz and cand.gate() and f'{khz} kHz' in cand.screen()
            assert bytes.fromhex('12000201') + expected_ref.to_bytes(2, 'big') in effective
            if key == 4:
                for value in ('31000', '99999', '200009'):
                    cand.keys(0, *(int(d) for d in value), 17)
                    assert cand.freq_word == khz and 'FREQ OUT OF RANGE' in cand.screen()
            if demod != 1:
                cand.keys(17, 13)
                assert 'BFO -10 Hz' in cand.screen()
                assert cand.commands[-1] == bytes.fromhex('12000100fff6')
                cand.keys(17, 12)
                assert cand.freq_word == khz + 1
                before = len(cand.commands)
                for value in (1799, 1800, 1825):
                    cand.keys(0, *(int(d) for d in str(value)), 17)
                    assert cand.freq_word == value
                    last_tune = next(c for c in reversed(cand.commands) if c[0] == 0x40)
                    assert last_tune[5] == (value >= 1800)
                cand.keys(0, 1, 1, 1, 17)
                assert cand.freq_word == 1825 and 'FREQ OUT OF RANGE' in cand.screen()
                cand.keys(5 if key == 6 else 6)
                assert all(c[0] not in (0x15, 0x16) for c in cand.commands[before:])
            cand.keys(1)
            assert cand.freq_word == 8750 and not cand.gate()
            cand.keys(18)
            assert cand.freq == 145375000 and not cand.gate()
            examples[str(key)] = {'kHz': khz, '原厂末次调谐': orig[-1].hex() if demod == 1 else
                                  next(c.hex() for c in orig if c[0] == 0x40),
                                  '匹配补丁包数': sum(c[0] in (0x15, 0x16) for c in effective)}
    damaged = bytearray(nor)
    damaged[PATCH + 4] ^= 1
    cand = Radio(args.elf, damaged, spectrum=True)
    cand.keys(6)
    cand.advance((SIZE + 127) // 128)
    assert 'PATCH CRC ERROR' in cand.screen() and not cand.gate()
    assert not any(c[0] in (0x15, 0x16) for c in cand.commands)
    cand.keys(3)
    assert cand.gate() and cand.freq_word == 999
    cand.keys(6)
    cand.call('panel_ptt')
    cand.advance(2)
    assert not cand.gate() and cand.freq == 145375000
    if args.nor:
        cand = Radio(args.elf, nor, spectrum=True)
        cand.keys(5)
        cand.advance((SIZE + 127) // 128 + 2)
        cand.fault_cmd = 0x16
        cand.advance(1)
        assert 'PATCH LOAD FAILED' in cand.screen() and not cand.gate()
        cand.fault_cmd = None
        cand.keys(1)
        assert cand.freq_word == 8750
        cand.keys(5)
        cand.advance((SIZE + 127) // 128 + 2)
        cand.call('panel_ptt')
        count = len(cand.commands)
        cand.advance(2)
        assert len(cand.commands) == count and not cand.gate() and cand.freq == 145375000
    print(json.dumps({'original_app_sha256': STOCK_HASH, 'stock_refclk_inputs': 7, 'bands': examples,
                      'ssb_patch_bytes': SIZE if args.nor else None, 'bad_crc_sends_no_patch': True,
                      'i2c_fault_and_exit_during_load': True if args.nor else None,
                      'physical_radio': False}, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
