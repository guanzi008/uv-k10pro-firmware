#!/usr/bin/env python3
"""按中文原厂的设置加载、键盘续时和半秒中断路径核对面板闲置超时。"""
import argparse
import hashlib
import json
from pathlib import Path
import struct

from unicorn import UC_HOOK_CODE
from unicorn.arm_const import UC_ARM_REG_LR, UC_ARM_REG_PC, UC_ARM_REG_R0, UC_ARM_REG_R1, UC_ARM_REG_R4, UC_ARM_REG_R5, UC_ARM_REG_R6
from compare_stock import STOCK_HASH, STACK
from fwtool import unpack_firmware
from replay_arm import APP_BASE
from replay_boot_timing import ColdBoot
from replay_cps_panel import PanelCDC
from replay_startup_channels import StockStartup
from replay_voice_tx import DeviceTx, codeplug


def stored_byte(dev, symbol):
    return dev.uc.mem_read(dev.symbol[symbol],1)[0]


def counters(raw, elf):
    cases = []
    for value in (0,7,8,9,30,60,126,127,128,129,199,200,201,255):
        nor = codeplug()
        nor[0x13029] = value
        stock = StockStartup(raw)
        stock.start(nor)
        dev = DeviceTx(elf,nor)
        before = bytes(nor)
        home = dev.state()
        # 原厂按键分发器在栈帧首字保留设置指针，读取设置值并装入半秒倒计数。
        stock.uc.mem_write(STACK,struct.pack('<I',0x200023f8))
        stock.run(0x08008420,0x0800842c)
        dev.call('panel_key',17,10)
        dev.call('panel_key_long',17,1290)
        for key in (17,17,2):
            dev.call('panel_key',key,1300)
        assert dev.call('factory_menu_active')
        dev.call('panel_screen_key')
        ticks = stock.uc.mem_read(0x200000d4,1)[0]
        assert ticks == stored_byte(dev,'screen_remaining') == (2*min(200,max(8,value))+1)&255
        # 倒计时归零的菜单转场和提示音由原厂函数发出，在边界记下请求。
        transitions = []
        def transition(uc,*_):
            transitions.append(uc.reg_read(UC_ARM_REG_R0))
            uc.reg_write(UC_ARM_REG_PC,uc.reg_read(UC_ARM_REG_LR))
        stock.uc.hook_add(UC_HOOK_CODE,transition,begin=0x08011df8,end=0x08011df8)
        stock.uc.hook_add(UC_HOOK_CODE,lambda uc,*_:uc.reg_write(UC_ARM_REG_PC,uc.reg_read(UC_ARM_REG_LR)),
                          begin=0x0800e8ce,end=0x0800e8ce)
        stock.uc.mem_write(0x20000198,b'\x02')
        for addr in (0x200000a5,0x200000c6): stock.uc.mem_write(addr,b'\0')
        for step in range(ticks):
            stock.run(0x0800cf9e,0x0800d02e,((UC_ARM_REG_R4,0),(UC_ARM_REG_R5,1),(UC_ARM_REG_R6,0x20000198)))
            dev.call('panel_screen_half_second')
            assert stock.uc.mem_read(0x200000d4,1)[0] == stored_byte(dev,'screen_remaining')
            assert bool(dev.call('factory_menu_active')) == (step+1 < ticks) == (not transitions)
        assert transitions == [0] and bytes(nor) == before and not dev.on() and home == dev.state()
        cases.append(dict(stored=value,half_second_ticks=ticks))
    return cases


def other_pages(elf):
    nor = codeplug()
    nor[0x13029] = 8
    dev = PanelCDC(elf,nor)
    initial = bytes(nor)
    # 独立管理页的保存确认、主屏数字及快捷菜单均需撤销。写频链和持续接收工具保留。
    for keys, symbol in (((17,17,1,9,9,9),'memory_menu_active'),
                         ((1,4,5),'digits'),((17,),'menu')):
        for key in keys: dev.call('panel_key',key,100)
        dev.call('panel_screen_key')
        active = lambda: dev.call(symbol) if symbol.endswith('_active') else not dev.call('panel_idle_for_lock')
        assert active(), symbol
        for _ in range(17): dev.call('panel_screen_half_second')
        assert not active() and bytes(nor) == initial
    for key,mode in ((13,7),(4,4)):
        if key == 4 and 'on_ft8' not in dev.symbol: continue
        dev.call('panel_key',17,200)
        dev.call('panel_key',key,220)
        assert dev.call('receiver_current') == mode
        dev.call('panel_screen_key')
        for _ in range(20): dev.call('panel_screen_half_second')
        assert dev.call('receiver_current') == mode and bytes(nor) == initial
        if mode == 7:
            dev.call('panel_ptt_input',1,4,14000)
            assert dev.call('receiver_current') == mode and not dev.rf_register[0x33] & 32
            dev.call('panel_ptt_input',0,8,14020)
        dev.call('panel_key',18,14050)
    return {'cancelled':['channel save','frequency digits','shortcut menu'],
            'continuous_modes':[7,4] if 'on_ft8' in dev.symbol else [7],
            'cps_cable_ptt_kept_pa_off':True}


class TimeoutBoot(ColdBoot):
    """真实复位、主循环、键盘分派和时基；缩短无输入期间的仿真步长。"""
    def __init__(self,elf):
        super().__init__(elf,'skip')
        self.nor[0x13029] = 8
        self.counts = {}

    def keypad(self):
        events = {100:(17,1),200:(17,16),4000:(13,1),11000:(13,2)}
        key,event = events.get(self.ms,(255,0))
        self.uc.mem_write(self.uc.reg_read(UC_ARM_REG_R1),bytes((key,key,key,event,0,0)))
        return 1

    def idle(self):
        if self.ms in (50,100,200,3500,4000,8000,11000,12000,12500):
            self.counts[self.ms] = (stored_byte(self,'screen_remaining'),stored_byte(self,'level'))
        if self.ms >= 12500:
            self.finished = True
            self.uc.emu_stop()
        self.ms += 50
        self.write32(self.symbol['milliseconds'],self.ms)
        return 0

    def check(self):
        self.uc.emu_start(self.read32(APP_BASE+4),0,timeout=15000000,count=100000000)
        assert self.finished
        assert self.counts[100][0] == self.counts[200][0] == 17
        assert self.counts[3500][0] == 10 and self.counts[4000][0] == 16
        assert self.counts[8000][0] == 8 and self.counts[11000][0] == 2
        assert self.counts[11000][1] and not self.counts[12000][1]
        assert not any(reg == 0x33 and value & 32 for reg,value in self.rf_writes)
        return self.counts


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('stock',type=Path)
    parser.add_argument('elf',type=Path)
    args = parser.parse_args()
    raw = unpack_firmware(args.stock.read_bytes()).raw
    assert hashlib.sha256(raw).hexdigest() == STOCK_HASH
    print(json.dumps(dict(original_half_second_counts=counters(raw,args.elf),
                          reset_to_menu_timeout=TimeoutBoot(args.elf).check(),
                          other_pages=other_pages(args.elf)),indent=2))
