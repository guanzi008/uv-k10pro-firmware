#!/usr/bin/env python3
"""从复位向量运行主循环，模拟矩阵列、BK 锁存和蓝牙 UART/DMA；检查省电业务共存。"""
import argparse
import hashlib
import json
from pathlib import Path

from unicorn import UC_HOOK_CODE, UC_HOOK_MEM_READ, UC_HOOK_MEM_WRITE
from unicorn.arm_const import UC_ARM_REG_LR, UC_ARM_REG_R1, UC_ARM_REG_R2

from compare_stock import STOCK_HASH
from fwtool import unpack_firmware
from replay_arm import APP_BASE, Lab
from replay_boot_timing import ColdBoot
from replay_bluetooth import CH, DMAWire, RING, UART, frame
from replay_keypad import FirmwareKeys, OriginalKeys, NONE, ROWS
from replay_rx_tones import channel_input

ADC_DMA = 0x40020008
S_ICON = bytes.fromhex('26 49 49 49 49 32')


def saved_settings():
    nor = channel_input(0,0)
    nor[0x1300b], nor[0x1301c], nor[0x13017] = 4,1,4
    nor[0x13010], nor[0x13016], nor[0x19002], nor[0x1301f] = 0,0,0,0
    nor[0x13], nor[0x3c], nor[61] = 1,0,1
    nor[0x13040], nor[0x13060], nor[0x13064] = ord('*'),ord('D'),0
    nor[0x13078:0x1307c] = b'123\0'
    slot = 0x1a000 + 15 * 24
    nor[slot:slot+24] = b'ALICE'.ljust(16,bytes(1)) + b'456'.ljust(8,bytes(1))
    return nor


class CrossBoot(DMAWire, ColdBoot):
    def replace(self, name, handler):
        # 主循环使用机身真实矩阵和 GPIO。保留显示上传与外部存储的模型边界。
        if name not in ('keypad_init','keypad_poll'):
            super().replace(name,handler)

    def __init__(self, elf, nor, restart=False, stuck=False):
        super().__init__(elf,'skip')
        self.nor[:len(nor)] = nor
        self.attach()
        self.restart = restart
        self.stuck = stuck
        self.rows = set()
        self.raw, self.ptt, self.in_matrix = NONE, False, False
        self.ptt = stuck
        self.returns = set()
        self.keys = []
        self.edges = []
        self.labels = []
        self.irq = 0
        self.carrier_at = None
        self.rx_gate = False
        self.nor_writes = []
        self.packet = frame(0x320,b'SAVER-BT-1.9'.ljust(16,bytes(1))+bytes(8))
        self.snapshots = {}
        self.owner = 0
        self.audio_buffer = 0
        self.module_during_call = ''
        self.call_report = frame(0x320,b'CALL-BT-2.0'.ljust(16,bytes(1))+bytes(8))
        for port in {port for port,pin in ROWS}:
            for off in (0x18,0x28):
                addr = port+off
                self.uc.hook_add(UC_HOOK_MEM_WRITE,self.row_write,begin=addr,end=addr)
        for addr in (0x50000010,0x50000410,0x50000810):
            self.uc.hook_add(UC_HOOK_MEM_READ,self.gpio_read,begin=addr,end=addr)
        for addr in (0x50000018,0x50000028):
            self.uc.hook_add(UC_HOOK_MEM_WRITE,self.speaker,begin=addr,end=addr)
        self.uc.hook_add(UC_HOOK_MEM_READ,self.adc_read,begin=0x40012400,end=0x40012450)
        for name, action in [('keypad_poll',self.matrix),('display_channel_name',self.drawn)]:
            pc = self.symbol[name] & ~1
            self.uc.hook_add(UC_HOOK_CODE,action,begin=pc,end=pc)
        for name in ('nor_settings_program','nor_settings_erase'):
            a = self.symbol[name] & ~1
            self.uc.hook_add(UC_HOOK_CODE,lambda *v: self.nor_writes.append(self.ms),begin=a,end=a)

    def matrix(self, u, *_):
        self.in_matrix = True
        self.key_result = u.reg_read(UC_ARM_REG_R1)
        ret = u.reg_read(UC_ARM_REG_LR) & ~1
        if ret not in self.returns:
            self.returns.add(ret)
            u.hook_add(UC_HOOK_CODE,self.leave_matrix,begin=ret,end=ret)

    def leave_matrix(self,u,*_):
        self.in_matrix = False
        raw,stable,previous,flags = u.mem_read(self.key_result,4)
        if flags & 1: self.keys.append([self.ms,stable,1,0])
        if flags & 2: self.keys.append([self.ms,previous,0,int(bool(flags & 64))])

    def row_write(self,*args):
        FirmwareKeys.row(self,*args)

    def gpio_read(self, u, k, addr, size, val, ctx):
        if self.in_matrix or addr == 0x50000810:
            FirmwareKeys.columns(self,u,k,addr,size,val,ctx)

    def speaker(self, u, k, addr, size, bits, ctx):
        if bits & 64:
            self.rx_gate = addr == 0x50000018

    def adc_read(self, u, k, addr, size, val, ctx):
        if addr == 0x40012408:
            self.write32(addr,self.read32(addr) & ~4)
        elif addr == 0x40012400:
            self.write32(addr,2)
        elif addr == 0x40012450:
            self.write32(addr,2100)

    def rf_serial_in(self,*args):
        if self.rf_bits == 9:
            reg = self.rf_command & 127
            if reg == 12:
                self.rf_register[reg] = int(bool(self.irq))
            if reg == 2:
                self.rf_register[reg], self.irq = self.irq, 0
        super().rf_serial_in(*args)

    def drawn(self, u, *_):
        text = bytes(u.mem_read(u.reg_read(UC_ARM_REG_R2),18)).split(bytes(1))[0]
        if text.startswith(b'CALL'):
            self.labels.append([self.ms,text.decode('ascii')])

    def idle(self):
        sleep = self.rf_register.get(0x37) == 0x1d00
        menu = bool(self.uc.mem_read(self.symbol['menu'],1)[0])
        adc = bool(self.read32(ADC_DMA) & 1)
        bluetooth = bool(self.read32(CH) & 1)
        assert bluetooth and self.rf_register[0x33] & 2 and not self.rf_register[0x33] & 32
        if not self.owner:
            self.owner = self.read32(CH+12)
        assert self.read32(CH+12) == self.owner and self.read32(CH+8) == UART+4
        if adc:
            self.audio_buffer = self.read32(ADC_DMA+12)
            assert self.read32(ADC_DMA+8) == 0x40012450
            assert self.audio_buffer + 384 <= self.owner or self.owner + RING <= self.audio_buffer
        state = [sleep,menu,adc,self.rx_gate]
        if not self.edges or self.edges[-1][1:] != state:
            self.edges.append([self.ms,*state])
        version = bytes(self.uc.mem_read(self.symbol['module_version'],17)).split(bytes(1))[0]
        if self.carrier_at and self.ms == self.carrier_at+140:
            self.module_during_call = version.decode()
            assert self.module_during_call == 'CALL-BT-2.0'
            if 'aprs_position_frame' in self.symbol: assert adc and self.rx_gate
        if self.ms in (0,10000,10040,10120,10350):
            self.snapshots[self.ms] = [sleep,menu,version.decode()]
        if self.stuck:
            if self.ms >= 20200:
                self.finished = True
        elif self.restart:
            if self.ms >= 10030:
                self.finished = True
        else:
            if self.ms > 20000 and self.carrier_at is None and len(self.edges) > 1 and self.edges[-2][1] and not sleep:
                self.carrier_at = self.ms+10
            if self.carrier_at and self.ms >= self.carrier_at + 10400:
                self.finished = True
        if self.finished:
            self.uc.emu_stop()
            return 0
        self.ms += 10
        self.write32(self.symbol['milliseconds'],self.ms)
        if self.stuck:
            self.ptt = self.ms < 10050
        elif not self.restart:
            for offset,t in enumerate((10010,10020,10030)):
                part = self.packet[offset*16:(offset+1)*16]
                if self.ms == t and part: self.inject(part)
            self.raw = 17 if 10060 <= self.ms < 10160 else 18 if 10210 <= self.ms < 10310 else NONE
            if self.carrier_at:
                age = self.ms - self.carrier_at
                if age in (90,100,110):
                    i = (age-90)//10
                    part = self.call_report[16*i:16*i+16]
                    if part: self.inject(part)
                if age == 0: self.irq = 4
                elif 20 <= age <= 80 and not age%10:
                    symbol = '123*456'[age//10-2]
                    self.rf_register[11] = '0123456789ABCD*#'.index(symbol) << 8
                    self.irq = 0x800
                elif age == 400: self.irq = 8
        return 0

    def completion(self):
        self.uc.emu_start(self.read32(APP_BASE+4),0,timeout=30000000,count=80000000)
        assert self.finished, (self.ms,self.edges[-5:])
        assert self.snapshots[0] == [False,False,'']
        if self.stuck:
            assert not self.snapshots[10000][0] and self.edges[-1][1], self.edges
            assert self.edges[-1][0] >= 20050
        else:
            assert self.snapshots[10000][0]
        assert not self.nor_writes and all(not v & 32 for reg,v in self.rf_writes if reg == 0x33)
        if self.stuck:
            return
        if self.restart:
            assert self.snapshots[10000][2] == '' and not self.read32(ADC_DMA) & 1
            return
        assert self.snapshots[10040] == [True,False,'SAVER-BT-1.9']
        assert self.snapshots[10120][:2] == [False,True] and self.snapshots[10350][:2] == [False,False]
        assert self.labels and all(label.startswith('CALL ALICE') for _,label in self.labels), self.labels
        assert self.carrier_at and self.edges[-1][1] and not self.edges[-1][3]
        assert self.edges[-1][0] == self.carrier_at+10400, self.edges
        if 'aprs_position_frame' in self.symbol:
            assert self.audio_buffer and self.read32(ADC_DMA+12) == self.audio_buffer
            assert any(t==self.carrier_at and adc and not audible for t,sl,m,adc,audible in self.edges)
            assert any(t==self.carrier_at+80 and adc and audible for t,sl,m,adc,audible in self.edges)
        assert any(frame[:6]==S_ICON for _,frame in self.frames)


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('stock',type=Path)
    p.add_argument('elf',type=Path)
    a=p.parse_args()
    if not Lab(a.elf).call('keypad_init'):
        print(json.dumps({'physical_hardware':False,'matrix_compiled':False}))
        return
    raw = unpack_firmware(a.stock.read_bytes()).raw
    assert hashlib.sha256(raw).hexdigest() == STOCK_HASH
    nor=saved_settings()
    d=CrossBoot(a.elf,nor)
    d.completion()
    restarted=CrossBoot(a.elf,bytes(d.nor),True)
    restarted.completion()
    held = CrossBoot(a.elf,bytes(d.nor),stuck=True)
    held.completion()
    assert bytes(d.nor[:len(nor)]) == bytes(nor)
    assert bytes(d.nor) == bytes(restarted.nor) == bytes(held.nor)
    stock = OriginalKeys(raw)
    events = []
    for t in range(9980,10410,10):
        key = 17 if 10060<=t<10160 else 18 if 10210<=t<10310 else NONE
        events.extend([t,*event] for event in stock.sample(key,False))
    assert d.keys == events, (d.keys,events)
    print(json.dumps({'physical_hardware':False,'samples':'Reset_Handler, main, matrix GPIO, PC13, BK, PA6, UART/DMA',
                      'state_columns':['ms','BK_sleep','menu','ADC_DMA','PA6_speaker'],
                      'states':d.edges,'stock_matrix_dispatch':events,'qualified_call':d.labels[0], 'module_update_while_sleeping':d.snapshots[10040],
                      'module_update_during_call':d.module_during_call,
                      'uart_rx_dma_buffer':hex(d.owner),'audio_dma_buffer':hex(d.audio_buffer),
                      'boot_again':restarted.snapshots[10000],'nor_program_or_erase': d.nor_writes,
                      'pc13_held_across_boot':held.edges, 'radio_pa_enabled':False},indent=2))


if __name__=='__main__':
    main()
