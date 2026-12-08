#!/usr/bin/env python3
"""Run the v7 reset vector and main loop with modeled keys, LCD and NOR."""

import argparse
import json
from pathlib import Path
import struct

from unicorn import UC_HOOK_CODE
from unicorn.arm_const import UC_ARM_REG_R0, UC_ARM_REG_R1, UC_ARM_REG_R2

from replay_arm import APP_BASE, BUILD_FEATURES, FEATURE_MODES, Lab, check_linked_features

ATTRIBUTES = 0x11000
CH999 = 998 * 64
CJK_FONT = 0x56c00
VFO_A, VFO_B, FIRST, LAST = 145525000, 435400000, 145575000, 433500000


def make_record(hz, mode, name, bandwidth=0):
    rec = bytearray(64)
    struct.pack_into('<I', rec, 0, hz // 10)
    rec[0x0d] = bandwidth
    rec[0x0e] = 9
    rec[0x15] = mode
    rec[0x18:0x18 + len(name)] = name
    return rec


class PanelModel(Lab):
    def __init__(self, firmware, blank, enabled=None):
        super().__init__(firmware)
        self.enabled = set(BUILD_FEATURES) if enabled is None else enabled
        check_linked_features(self, self.enabled)
        self.menu_rows = []
        self.reads = []
        self.frames = []
        self.steps = []
        self.nor = bytearray(b'\xff' * 0x400000)
        self.releases = {}
        self.blank = blank
        self.ms = 0
        self.finished = False
        self.fm_frequencies = []
        if not blank:
            self.nor[0x13009] = 3  # 用频率加名称模式核对下方频率和全部八个字形。
            self.nor[0x1302e] = 9  # 普通短按 SK3 进入 APRS 收件页。
            struct.pack_into('<H', self.nor, 0x1500c, 1007)  # A 侧上次接收 WX02
            self.nor[0x10100:0x10140] = make_record(VFO_A, 0, b'')
            self.nor[0x102c0:0x10300] = make_record(VFO_B, 2, b'')
            self.nor[:64] = make_record(FIRST, 0, b'FIRST CH', bandwidth=1)
            self.nor[CH999:CH999 + 64] = make_record(LAST, 1, bytes.fromhex('a1a1a1a2a1a3a1a4a1a5a1a6a1a7a1a8'))
            self.nor[ATTRIBUTES] = 2
            self.nor[ATTRIBUTES + 997] = 5  # Marked valid, but its erased record is skipped.
            self.nor[ATTRIBUTES + 998] = 5
            for slot in range(8):
                start = CJK_FONT + 32 * slot
                self.nor[start:start + 32] = bytes([(slot + 1) * 2] * 32)
            self.nor[0x96a22:0x96a2a] = bytes.fromhex('80f098f08080d0b0')
        self.uc.mem_write(0x20000000, b'\xa5' * 0x4000)
        self.write32(0x40021000, (1 << 25) | (1 << 17))
        self.write32(0x40021008, 0x10)
        self.write32(0x4002100c, 7)  # stock-style HSE PLL x3, APB and AHB /1
        for name in ('spi_nor_init', 'display_init', 'display_set_backlight', 'keypad_init'):
            self.replace(name, lambda: 1)
        self.replace('spi_nor_read_jedec', self.jedec)
        self.replace('keypad_poll', self.keypad)
        self.replace('display_present', self.present)
        self.replace('hal_idle', self.idle)
        if 'SI4732' in self.enabled:
            self.replace('si4732_init', lambda: 1)
            self.replace('si4732_fm_setup', lambda: 1)
            self.replace('si4732_fm_listen_tune', self.fm_tune)
            self.replace('si4732_fm_tune', self.fm_tune)
            self.replace('si4732_fm_rssi', self.fm_rssi)
        if 'BK1080' in self.enabled:
            self.replace('bk1080_tune', self.fm_tune)
            self.replace('bk1080_power_down', lambda: 1)
        address = self.symbol['frontpanel_draw_text'] & ~1
        self.uc.hook_add(UC_HOOK_CODE, self.observe_menu, begin=address, end=address)

    def observe_menu(self, uc, _addr, _size, _user):
        if self.ms == 8:
            pointer = uc.reg_read(UC_ARM_REG_R2)
            self.menu_rows.append(bytes(uc.mem_read(pointer, 32)).split(b'\0')[0].decode('ascii'))

    def replace(self, name, fn):
        address = self.symbol[name] & ~1

        def call(uc, _addr, _size, _user):
            uc.reg_write(UC_ARM_REG_R0, fn())
            self.skip_delay(uc, 0, 0, None)

        self.uc.hook_add(UC_HOOK_CODE, call, begin=address, end=address)

    def jedec(self):
        self.write32(self.symbol['capacity'], 0x400000)
        self.uc.mem_write(self.uc.reg_read(UC_ARM_REG_R0), b'\xef\x40\x16')
        return 1

    def read_nor(self, uc, _addr, _size, _user):
        address = uc.reg_read(UC_ARM_REG_R0)
        destination = uc.reg_read(UC_ARM_REG_R1)
        length = uc.reg_read(UC_ARM_REG_R2)
        assert 0 <= address < address + length <= len(self.nor), (hex(address), length)
        self.reads.append((address, length))
        uc.mem_write(destination, bytes(self.nor[address:address + length]))
        uc.reg_write(UC_ARM_REG_R0, 1)
        self.skip_delay(uc, 0, 0, None)

    def keypad(self):
        key, ptt = self.keys.get(self.ms, (255, False))
        previous = self.releases.get(self.ms, 255)
        events = 2 if previous != 255 else int(key != 255)
        # keypad_state as published by the board driver after de-bouncing.
        self.uc.mem_write(self.uc.reg_read(UC_ARM_REG_R1), bytes((key, key, previous, events, ptt, ptt)))
        return 1

    def present(self):
        address, size = self.uc.reg_read(UC_ARM_REG_R0), self.uc.reg_read(UC_ARM_REG_R1)
        assert size == 1024
        self.frames.append((self.ms, bytes(self.uc.mem_read(address, size))))
        return 1

    def fm_tune(self):
        self.fm_frequencies.append(self.uc.reg_read(UC_ARM_REG_R0))
        return 1

    def fm_rssi(self):
        self.uc.mem_write(self.uc.reg_read(UC_ARM_REG_R0), b'\x2a')
        return 1

    def idle(self):
        if self.ms in self.expected:
            frequency, demod, monitor = self.expected[self.ms]
            assert self.freq == frequency, (self.ms, self.freq, frequency)
            assert self.rf_register[0x47] == demod, (self.ms, self.rf_register)
            assert bool(self.rf_register[0x33] & 0x10) == monitor
            self.steps.append(self.ms)
        if self.ms in self.feature_states:
            mode, menu = self.feature_states[self.ms]
            actual = self.uc.mem_read(self.symbol['mode'], 1)[0] if 'mode' in self.symbol else 0
            assert actual == mode, (self.ms, actual, mode)
            assert bool(self.uc.mem_read(self.symbol['menu'], 1)[0]) == menu, (self.ms, menu)
        if self.ms in self.filters:
            assert self.rf_register[0x43] == self.filters[self.ms], (self.ms, self.rf_register[0x43])
        if self.ms in self.gnss_states:
            assert bool(self.rf_register[0x33] & 1) == self.gnss_states[self.ms]
        if self.ms >= self.end:
            self.finished = True
            self.uc.emu_stop()
        self.ms += 8
        # 历史样例以 8 为一个输入序号；硬件实际每 10 ms 消费一轮矩阵。
        self.write32(self.symbol['milliseconds'], self.ms * 10 // 8)
        return 0

    def boot(self):
        self.filters = {}
        self.feature_states = {}
        self.gnss_states = {}
        if self.blank:
            self.keys = {8: (17, False), 16: (6, False)}
            self.expected = {0: (145500000, 0x6142, False), 24: (145500000, 0x6142, False)}
            self.end = 32
        else:
            self.keys = {8: (17, False), 16: (6, False), 24: (13, False),
                         1272: (17, False), 1280: (8, False), 1288: (10, False)}
            self.expected = {0: (VFO_A, 0x6142, False), 16: (FIRST, 0x6142, False),
                             24: (LAST, 0x6142, False), 1280: (LAST, 0x6142, True),
                             1288: (VFO_B, 0x6542, True)}
            self.filters = {0: 0x3028, 16: 0x4048, 24: 0x345c, 1288: 0x005c}
            now = 1296
            for key in (2, 8, 0, 7, 4, 17, 10, 1, 17):
                self.keys[now] = (key, False)
                now += 8
            self.expected[now - 32] = (28074000, 0x6542, True)
            self.expected[now - 8] = (FIRST, 0x6142, True)
            for feature, key in FEATURE_MODES.items():
                self.keys[now] = (17, False)
                self.keys[now + 8] = (key, False)
                bk_fm = key == 5 and 'BK1080' in self.enabled
                enabled = feature in self.enabled or bk_fm
                self.feature_states[now + 8] = (0 if not enabled else 8 if key == 5 else key, not enabled)
                self.gnss_states[now + 8] = enabled and feature in ('FT8', 'DOPPLER')
                # 禁用键保留菜单；EXIT 退出菜单。已启用的 CW 用原始 PTT 路径退出。
                exit_at = now + 32
                if feature == 'SI4732' and feature in self.enabled:
                    self.keys[now + 16] = (8, False)
                    self.feature_states[now + 16] = (5, False)
                    exit_at = now + 1824
                self.keys[exit_at] = (17, True) if key == 3 and enabled else (18, False)
                self.feature_states[exit_at] = (0, False)
                self.gnss_states[exit_at] = False
                self.expected[exit_at] = (FIRST, 0x6142, True)
                self.filters[exit_at] = 0x4048
                now = exit_at + 8
            # WX 与普通信道共用主屏和接收机，MENU 0 在本侧往返。
            self.keys[now] = (17, False)
            self.keys[now + 8] = (0, False)
            wx = 'WX' in self.enabled
            self.feature_states[now + 8] = (0, not wx)
            self.expected[now + 8] = (162400000 if wx else FIRST, 0x6142, True)
            if wx:
                self.keys[now + 16] = (17, False)
            self.keys[now + 24] = (0 if wx else 18, False)
            self.feature_states[now + 24] = (0, False)
            self.expected[now + 24] = (FIRST, 0x6142, True)
            now += 32
            self.keys[now] = (17, False)
            self.keys[now + 8] = (8, False)  # 结束普通监听。
            self.keys[now + 16] = (25, False)
            self.releases[now + 24] = 25
            self.feature_states[now + 24] = (9 if 'APRS' in self.enabled else 0, False)
            self.keys[now + 32] = (18, False)
            self.feature_states[now + 32] = (0, False)
            self.end = now + 40

        reset = self.read32(APP_BASE + 4)
        self.uc.emu_start(reset, 0, timeout=10000000, count=20000000)
        assert self.finished and self.steps == list(self.expected)
        assert self.read32(0xe000ed08) == APP_BASE and self.read32(self.symbol['core_hz']) == 48000000
        assert all(v in (0, 0x0302, 0xbff1) for reg, v in self.rf_writes if reg == 0x30)
        assert all(v == 0x22 for reg, v in self.rf_writes if reg == 0x36)
        assert all(not (v & 0x20) for reg, v in self.rf_writes if reg == 0x33)
        if not self.blank:
            assert (CH999, 64) in self.reads
            assert any(address == CJK_FONT + 7 * 32 for address, size in self.reads if size == 32)
            assert (0x42, 0x6f5c) in self.rf_writes
            assert (0x2f, 0x9990) in self.rf_writes
            assert self.read32(0x40014000) == 0
            if 'SI4732' in self.enabled:
                assert self.fm_frequencies[:66] == [8600, 8750] + list(range(8750, 10011, 20))
            elif 'BK1080' in self.enabled:
                assert self.fm_frequencies == [8600]
            else:
                assert not self.fm_frequencies
            assert ((0x0bff00, 148) in self.reads) == ('DOPPLER' in self.enabled)
            menu = ' '.join(self.menu_rows)
            for feature, label in zip(FEATURE_MODES, ('1 RF SPECTRUM', '2 SATELLITE', '3 CW', '4 FT8')):
                assert (label in menu) == (feature in self.enabled), (feature, menu)
            assert ('5 RADIO' in menu) == bool(self.enabled & {'SI4732', 'BK1080'})
            exit_row = '0 WX   UP SCAN   EXIT' if 'WX' in self.enabled else 'UP SCAN    EXIT'
            assert self.menu_rows[-3:] == ['6 MEMORY 7 VFO DN CPS', '8 MONITOR  9 MODE', exit_row]
            name_frames = [frame for stamp, frame in self.frames if 24 <= stamp < 1272]
            # 八个 v6 汉字共 104 像素，主屏可直接显示，频率独占下一行。
            assert len({frame[128:384] for frame in name_frames}) == 1
            assert any(name_frames[0][128 + 91:128 + 103])
            assert len({frame[384:512] for frame in name_frames}) == 1
        return {'blank_nor': self.blank, 'expected_rf_transitions': len(self.steps),
                'lcd_frames': len(self.frames), 'nor_reads': len(self.reads),
                'fm_tune_calls': len(self.fm_frequencies), 'menu_rows': self.menu_rows, 'feature_key_checks': len(self.feature_states)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('elf', type=Path)
    parser.add_argument("--features", nargs="*", choices=(*BUILD_FEATURES, "BK1080"), default=BUILD_FEATURES)
    args = parser.parse_args()
    print(json.dumps([PanelModel(args.elf, blank, set(args.features)).boot() for blank in (False, True)], indent=2))


if __name__ == '__main__':
    main()
