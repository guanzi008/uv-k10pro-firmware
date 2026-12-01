#!/usr/bin/env python3
"""从复位回放开机帧实际驻留时间、跳过和按键/PTT 打断。"""
import argparse
import json
from pathlib import Path

from unicorn import UC_HOOK_CODE
from unicorn.arm_const import UC_ARM_REG_R0, UC_ARM_REG_R1
from replay_arm import APP_BASE, Lab, BUILD_FEATURES
from replay_panel import PanelModel


class ColdBoot(PanelModel):
    def __init__(self, elf, case):
        # 以链接结果判断配置，该测试可在全开或基本版运行。
        lab = Lab(elf)
        symbols = ('bk4829_begin_sweep','receiver_set_tle','morse','on_ft8',
                   'si4732_fm_tune','channels_weather','aprs_position_frame')
        enabled = {name for name,symbol in zip(BUILD_FEATURES,symbols) if symbol in lab.symbol}
        if 'bk1080_tune' in lab.symbol:
            enabled.add('BK1080')
        super().__init__(elf, True, enabled)
        self.nor[0x13017] = 4 if case == 'skip' else 0
        self.nor[0x13016] = 0
        self.case = case
        self.ptt_events = []
        p = self.symbol['panel_ptt_input'] & ~1
        self.uc.hook_add(UC_HOOK_CODE, self.ptt_entry, begin=p, end=p)

    def ptt_entry(self, u, *unused):
        if u.reg_read(UC_ARM_REG_R0):
            self.ptt_events.append(u.reg_read(UC_ARM_REG_R1))

    def keypad(self):
        key, event, ptt = 255, 0, False
        if self.case == 'key' and self.ms == 50:
            key, event = 17, 1
        if self.case == 'ptt' and 30 <= self.ms < 180:
            ptt = True
            event = 4 if self.ms == 70 else 0
        self.uc.mem_write(self.uc.reg_read(UC_ARM_REG_R1),bytes((key,key,255,event,ptt,ptt)))
        return 1

    def idle(self):
        if self.ms >= 2550:
            self.finished = True
            self.uc.emu_stop()
        self.ms += 10
        self.write32(self.symbol['milliseconds'],self.ms)
        return 0

    def run(self):
        self.uc.emu_start(self.read32(APP_BASE + 4),0,timeout=10000000,count=20000000)
        assert self.finished
        first, pixels = self.frames[0]
        assert first == 0
        if self.case == 'skip':
            assert pixels != bytes([255])*1024
            return 0
        assert pixels == bytes([255])*1024
        shown = next(stamp for stamp,data in self.frames if data != pixels)
        assert shown == {'timeout':2500,'ptt':30,'key':50}[self.case], (self.case,shown)
        if self.case == 'ptt':
            assert len(self.ptt_events) == 15 and not any(e & 4 for e in self.ptt_events)
            assert not any(reg == 0x33 and value & 32 for reg,value in self.rf_writes)
        return shown


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('elf',type=Path)
    args = parser.parse_args()
    print(json.dumps({case:ColdBoot(args.elf,case).run() for case in ('timeout','key','ptt','skip')}, indent=2))
