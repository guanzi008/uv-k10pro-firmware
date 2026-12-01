#!/usr/bin/env python3
"""从原厂主屏分支和 v7 实际 LCD 帧核对四档信道显示。"""
import argparse
import hashlib
import json
from pathlib import Path
import struct

from PIL import Image
from unicorn import UC_HOOK_CODE
from unicorn.arm_const import UC_ARM_REG_R1, UC_ARM_REG_R2, UC_ARM_REG_R4, UC_ARM_REG_R6

from compare_stock import STACK, STOCK_HASH
from fwtool import unpack_firmware
from replay_arm import FRAME
from replay_factory_menu import Factory, Menu
from replay_startup_channels import NOR_HASH, PanelStartup, StockStartup
from spectrum_fixture import lcd_preview


def panel_frame(dev):
    text = {}
    def capture(uc, addr, size, context):
        page = uc.reg_read(UC_ARM_REG_R1)
        pointer = uc.reg_read(UC_ARM_REG_R2)
        text[page] = bytes(uc.mem_read(pointer,24)).split(b'\0')[0].decode('gb2312')
    hooks = []
    for name in ('display_channel_name','frontpanel_draw_text'):
        addr = dev.symbol[name] & ~1
        hooks.append(dev.uc.hook_add(UC_HOOK_CODE,capture,begin=addr,end=addr))
    try:
        dev.call('panel_draw',FRAME,200)
        return bytes(dev.uc.mem_read(FRAME,1024)),text
    finally:
        for hook in hooks:
            dev.uc.hook_del(hook)


def large_pixels(dev, frame, page, text):
    """从内置 5×7 小字的实际列重建预期两页，独立检查放大、边界和第二侧。"""
    pointer = FRAME+2048
    dev.uc.mem_write(pointer,text.encode('ascii')+b'\0')
    dev.call('frontpanel_draw_text',FRAME,0,pointer,0)
    width = 6*len(text)
    for x,bits in enumerate(dev.uc.mem_read(FRAME,width)):
        doubled = sum(3 << (2*i) for i in range(8) if bits & (1 << i))
        for row,value in ((page-1,doubled & 255),(page,doubled >> 8)):
            start = 128*row+2*x
            assert frame[start:start+2] == bytes([value])*2


def compare(raw, elf, initial, screenshot):
    nor = bytearray(initial)
    nor[22*64+24:22*64+40] = '上海中继'.encode('gb2312').ljust(16,b'\0')
    nor[15*64+24:15*64+40] = bytes(16)
    dev = Menu(elf,nor)
    stock = StockStartup(raw)
    titles = Factory(raw)
    titles.nor = nor
    channel_labels = titles.pair(0,3)
    reports, panels = [], []
    for saved in (0,1,2,3,255):
        if saved != 255:
            before = bytearray(nor[0x13000:0x14000])
            dev.open()
            dev.key(17)
            for _ in range(21):
                if dev.draw()[2] in channel_labels: break
                dev.key(13)
            assert dev.draw()[2] in channel_labels
            dev.key(17,saved,17,18,18)
            before[9] = saved
            assert nor[0x13000:0x14000] == before
        else:
            nor[0x13009] = saved
        reboot = PanelStartup(elf)
        reboot.nor = nor
        reboot.call('panel_init')
        frame, lines = panel_frame(reboot)
        if saved != 255:
            assert panel_frame(dev)[0] == frame
            panels.append(lcd_preview(frame,3))
        state = stock.start(nor)
        mode = stock.uc.mem_read(0x200023f1,1)[0]
        assert mode == (saved if saved < 4 else 0)
        observed = reboot.state()
        assert observed['sides'] == state['sides']
        assert observed['hz'] == (state['hz'] if mode in (0,3) else [None,None])
        for side,index in enumerate((22,15)):
            page = 4*side
            registers = ((UC_ARM_REG_R4,side),(UC_ARM_REG_R6,index))
            stock.run(0x08015bf4,(0x08015c2e,0x08015c58,0x08015c5e,0x08015c9e)[mode],registers)
            hz = state['hz'][side]
            frequency = f'{hz//1000000}.{hz%1000000//10:05d}'
            if mode:
                # 原厂编号、名称和空名回退均执行到 sprintf 返回。组合布局在首部留一空格。
                stock.run((0,0x08015c58,0x08015c5e,0x08015c9e)[mode],
                          0x08015cc8 if mode == 3 else 0x08015c80,registers)
                name = bytes(stock.uc.mem_read(STACK+16+int(mode==3),16)).split(b'\0')[0].decode('gb2312')
                assert lines[page+(3 if mode == 1 else 1)] == name
            if mode in (0,3):
                assert lines[page+3] == frequency
            if mode in (0,1):
                large_pixels(reboot,frame,page+3,lines[page+3])
            if mode == 2:
                assert not any(frame[(page+3)*128:(page+4)*128])
        reports.append(dict(saved=saved,loaded=mode,lcd_sha256=hashlib.sha256(frame).hexdigest()))
    # 此设置只针对普通记忆信道。对照两侧的完整 VFO / 气象帧，并验证频率仍可见。
    for index in (1004,1006) if 'channels_weather' in dev.symbol else (1004,):
        other = bytearray(initial)
        struct.pack_into('<HH',other,0x15000,index,index)
        frames = []
        for value in range(4):
            other[0x13009] = value
            reboot = PanelStartup(elf)
            observed = reboot.start(other)
            assert observed['sides'] == ['VFO' if index == 1004 else 'WX-01']*2 and all(observed['hz'])
            frames.append(panel_frame(reboot)[0])
        assert len(set(frames)) == 1
    if screenshot:
        width,height = panels[0].size
        grid = Image.new('RGB',(width*2+8,height*2+8),'white')
        for i,panel in enumerate(panels):
            grid.paste(panel,((i%2)*(width+8),(i//2)*(height+8)))
        grid.save(screenshot)
    return reports


if __name__ == '__main__':
    p = argparse.ArgumentParser(description=__doc__)
    for name in ('stock','elf','nor'):
        p.add_argument(name,type=Path)
    p.add_argument('--screen',type=Path)
    args = p.parse_args()
    raw = unpack_firmware(args.stock.read_bytes()).raw
    nor = args.nor.read_bytes()
    assert hashlib.sha256(raw).hexdigest() == STOCK_HASH and hashlib.sha256(nor).hexdigest() == NOR_HASH
    print(json.dumps(compare(raw,args.elf,nor,args.screen),indent=2))
