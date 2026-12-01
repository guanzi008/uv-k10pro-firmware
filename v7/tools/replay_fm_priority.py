#!/usr/bin/env python3
"""给原厂和 v7 发送相同的 BK 中断，比较普通 FM 收音机通话抢占、主屏和五秒回播。"""
import argparse
from collections import deque
import hashlib
import json
import struct
from pathlib import Path
from unicorn import UC_HOOK_CODE
from unicorn.arm_const import UC_ARM_REG_R0, UC_ARM_REG_LR, UC_ARM_REG_PC
from compare_stock import STOCK_HASH
from fwtool import unpack_firmware
from replay_arm import FRAME
from replay_broadcast import Original
from replay_fm_radio import WritableRadio
from replay_rx_tones import channel_input
from replay_watch import FactoryWatch


def codeplug(mode, tone=0):
    nor = channel_input(tone, 1000 if tone else 0)
    nor[0x13020] = mode
    nor[0x12000] = 0
    nor[0x12100:0x12104] = bytes((0,0,0,1))
    struct.pack_into('<I',nor,0x12108,9650000)
    return nor


class Factory(FactoryWatch):
    def __init__(self, raw, nor):
        super().__init__(raw,nor)
        self.commands = []
        self.page = 1
        uc = self.uc
        for fn in (0x0801a86c,0x0801a8a4,0x08011df8):
            def intercept(uc, address, *_):
                if address == 0x0801a8a4:
                    Original.command(self,uc)
                elif address == 0x08011df8:
                    self.page = uc.reg_read(UC_ARM_REG_R0)
                    self.leave(uc)
                else:
                    self.leave(uc)
            uc.hook_add(UC_HOOK_CODE,intercept,begin=fn,end=fn)
        self.run(0x800f49c,max_instructions=150000)
        uc.mem_write(0x2000006c,b'\x01')
        uc.mem_write(0x200025b0,b'\x01')
        self.run(0x800e750,max_instructions=200000)
        assert self.gate and uc.mem_read(0x200000c7,1)[0] == 1
        self.radio_priority = uc.mem_read(0x20002408,1)[0] == 0

    def leave(self, uc):
        uc.reg_write(UC_ARM_REG_PC,uc.reg_read(UC_ARM_REG_LR))

    def advance(self, event):
        self.commands.clear()
        self.run(0x800cc6c,0x800cc90,max_instructions=200000)
        if self.radio_priority:
            self.poll(event)
        else:
            if event:
                self.pending = {12:deque([1]), 2:deque([event])}
            self.run(0x08008108)
            if event:
                assert list(self.pending[12]) == [1] and list(self.pending[2]) == [event]
                self.pending.clear()


class Radio(WritableRadio):
    def __init__(self, elf, nor):
        self.event = 0
        super().__init__(elf,nor)
        self.keys(1)

    def rf_serial_in(self, uc, access, addr, size, value, user):
        if self.rf_bits == 9:
            reg = self.rf_command & 127
            if reg == 12:
                self.rf_register[reg] = int(bool(self.event))
            if reg == 2:
                self.rf_register[reg], self.event = self.event, 0
        super().rf_serial_in(uc,access,addr,size,value,user)

    def advance(self, event, now):
        self.event = event
        self.commands.clear()
        self.call('panel_poll',now)

    def display(self, now):
        self.labels = []
        self.call('panel_draw',FRAME,now)
        return int('FM RADIO' in self.labels)


def compare(raw, elf, word, tone, events, ticks):
    nor = codeplug(word,tone)
    stock = Factory(raw,nor)
    radio = Radio(elf,nor)
    assert radio.freq_word == 9650 and radio.gate()
    edges = []
    previous = None
    si_on = True
    for i in range(1,ticks+1):
        t = 100 + 10*i  # 菜单进入广播时模型时钟已经走到 100 ms。
        event = events.get(i,0)
        stock.advance(event)
        radio.advance(event,t)
        # 对讲音频、通话间静音和广播播放均用同一 PA6，另看物理 AF 源与 Si 电源命令。
        candidate = (radio.gate(), bool(radio.rf_register[0x33] & 16))
        expected = (stock.gate, bool(stock.radio[0x33] & 16))
        assert candidate == expected, (i,word,tone,candidate,expected)
        if candidate != previous or event or stock.commands or radio.commands:
            assert radio.display(t) == stock.page, (i,word,tone,stock.page,radio.labels)
            if not stock.page:
                assert 'A CH-001  ' in radio.labels and '435.00000' in radio.labels
            stock_power = [c[0] for c in stock.commands if c[0] in (1,0x11)]
            our_power = [c[0] for c in radio.commands if c[0] in (1,0x11)]
            assert stock_power == our_power or (not si_on and stock_power == [17] and not our_power), (i,word,tone,stock_power,our_power)
            if our_power:
                si_on = our_power[-1] == 1
            assert not any(r == 0x36 and v > 255 for r,v in radio.rf_writes)
            if stock.commands and stock.page == 1:
                assert radio.freq_word == 9650
            edges.append([t, event, *candidate, stock.page, our_power])
        previous = candidate
    radio.keys(18)
    assert radio.call('receiver_current') == 0
    return {'ticks':ticks,'factory_priority_ram':int(not stock.radio_priority),'edges':edges}


def interruptions(elf):
    out = {}
    for mode in (0,1):
        dev = Radio(elf,codeplug(mode))
        dev.rf_writes.clear()
        dev.call('panel_ptt_input',False,0,100)
        dev.call('panel_ptt_input',True,0,110)
        dev.call('panel_ptt_input',True,4,150)
        assert dev.call('receiver_current') == (8 if mode else 0)
        assert not any(reg == 0x36 and value > 255 for reg,value in dev.rf_writes)
        out['ptt_mode_'+str(mode)] = 'FM' if mode else 'RX'
    for failure in ('stop_retry','resume_retry','exit_hold','tune_after_resume'):
        dev = Radio(elf,codeplug(0))
        if failure == 'stop_retry':
            dev.fault_cmd = 0x11
        dev.advance(4,110)
        if failure == 'stop_retry':
            assert not dev.gate() and 'FM STOP FAILED' in dev.screen()
            dev.fault_cmd = None
            dev.advance(0,1110)
            assert dev.gate() and dev.display(1110) == 0
        dev.advance(8,1500)
        assert not dev.gate() and dev.display(1500) == 0
        if failure == 'exit_hold':
            dev.keys(18)
            dev.advance(0,7000)
            assert dev.call('receiver_current') == 0 and not dev.commands
        else:
            if failure == 'resume_retry':
                dev.fault_cmd = 0x20
            dev.advance(0,6500)
            if failure == 'resume_retry':
                assert not dev.gate() and 'FM RESUME FAILED' in dev.screen()
                dev.fault_cmd = None
                dev.advance(0,7500)
            assert dev.gate() and dev.freq_word == 9650
            if failure == 'tune_after_resume':
                dev.keys(13)
                assert dev.freq_word == 9660
        assert not any(reg == 0x36 and value > 255 for reg,value in dev.rf_writes)
        out[failure] = 'passed'
    return out


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('stock',type=Path)
    parser.add_argument('elf',type=Path)
    args=parser.parse_args()
    raw=unpack_firmware(args.stock.read_bytes()).raw
    assert hashlib.sha256(raw).hexdigest()==STOCK_HASH
    cases = {
        'voice_and_second_call':(0,0,{2:4,10:8,400:4,420:8},930),
        'fm_priority_ignores_carrier':(1,0,{2:4,10:8},530),
        'invalid_setting_uses_fm_priority':(255,0,{2:4,10:8},530),
        'ctcss_code_required':(0,1,{2:4,15:64,25:8},540),
        'ctcss_carrier_only':(0,1,{2:4,20:8},540)}
    out={k:compare(raw,args.elf,*v) for k,v in cases.items()}
    print(json.dumps({'stock_sha256':STOCK_HASH,'physical_radio':False,'cases':out,'interruption':interruptions(args.elf)},indent=2))


if __name__=='__main__':
    main()
