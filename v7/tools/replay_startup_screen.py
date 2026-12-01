#!/usr/bin/env python3
"""在同一 NOR 字库/图片与电压下，比较原厂和 v7 冷启动 1024 字节画面。"""
import argparse
import hashlib
import json
from pathlib import Path
import struct

from unicorn import UC_HOOK_CODE
from unicorn.arm_const import UC_ARM_REG_LR, UC_ARM_REG_PC
from compare_stock import STOCK_HASH
from fwtool import unpack_firmware
from replay_arm import FRAME
from replay_settings import Original, R
from replay_startup_channels import NOR_HASH, PanelStartup

SCREEN = 0x20000d78


def return_now(u, *args):
    u.reg_write(UC_ARM_REG_PC,u.reg_read(UC_ARM_REG_LR))


def stock_screen(raw,nor,voltage):
    s = Original(raw,nor)
    u = s.uc
    u.mem_write(0x2000000c,struct.pack('<II',SCREEN,SCREEN+128))
    u.mem_write(0x200001c0,struct.pack('<H',voltage))
    if u.mem_read(0x200023ff,1) == bytes([4]):
        return None
    def fill(u,*args):
        u.mem_write(SCREEN,bytes([u.reg_read(R[0]) & 255])*1024)
        return_now(u)
    for addr,fn in ((0x08019b20,return_now),(0x08019acc,return_now),(0x08019b64,fill)):
        u.hook_add(UC_HOOK_CODE,fn,begin=addr,end=addr)
    s.run(0x08016a88,max_instructions=180000)
    return bytes(u.mem_read(SCREEN,1024))


def v7_screen(elf,nor,voltage):
    s = PanelStartup(elf)
    s.nor = nor
    def read(u,*args):
        p = u.reg_read(R[0])
        if voltage is not None:
            u.mem_write(p,struct.pack('<H',voltage))
        u.reg_write(R[0],int(voltage is not None))
        return_now(u)
    for name,fn in (('battery_poll',return_now),('battery_centivolts',read)):
        addr = s.symbol[name] & ~1
        s.uc.hook_add(UC_HOOK_CODE,fn,begin=addr,end=addr)
    fb = FRAME
    if s.call('startup_screen_draw',fb):
        return bytes(s.uc.mem_read(fb,1024))
    return None


def main():
    p=argparse.ArgumentParser()
    p.add_argument('stock',type=Path)
    p.add_argument('elf',type=Path)
    p.add_argument('nor',type=Path)
    a=p.parse_args()
    data = bytearray(a.nor.read_bytes())
    raw = unpack_firmware(a.stock.read_bytes()).raw
    assert hashlib.sha256(data).hexdigest()==NOR_HASH and hashlib.sha256(raw).hexdigest()==STOCK_HASH
    art=bytes((i*101+i//128)&255 for i in range(1024))
    results=[]
    for mode,picture,volts in ((0,False,760),(1,False,760),(2,False,760),(2,False,1350),(3,True,760),
                                (3,False,761),(4,False,760),(255,False,825)):
        data[0x13017]=mode
        data[0x130f8:0x13108] = '开机 ABC'.encode('gb2312').ljust(16,b'\0')
        data[0x13108:0x13118] = b'UV-K10 PRO'.ljust(16,b'\0')
        data[0x45000:0x45008] = struct.pack('<IHH',0x9abc5a5a,1024,0) if picture else b'\xff'*8
        data[0x45008:0x45408]=art
        old=stock_screen(raw,data,volts)
        new=v7_screen(a.elf,data,volts)
        assert new==old, (mode,volts, [i for i in range(1024) if new[i]!=old[i]][:15])
        if mode==3 and picture:
            assert new==art
        results.append(dict(mode=mode,valid_picture=picture,centivolts=volts,
                            sha256=hashlib.sha256(new).hexdigest() if new else None))
    data[0x13017]=2
    assert v7_screen(a.elf,data,None)!=v7_screen(a.elf,data,0)
    print(json.dumps(dict(cases=results,missing_adc_uses_placeholder=True),indent=2))

if __name__=='__main__':
    main()
