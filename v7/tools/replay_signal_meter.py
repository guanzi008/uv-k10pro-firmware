#!/usr/bin/env python3
"""从原厂 BK 强度采样和绘图入口核对 v7 主屏的数值、八段柱及信道名称/频率。"""
import argparse
import hashlib
import json
from pathlib import Path
import struct

from unicorn import UC_HOOK_CODE
from unicorn.arm_const import UC_ARM_REG_R0, UC_ARM_REG_R1, UC_ARM_REG_R6
from compare_stock import STOCK_HASH
from fwtool import unpack_firmware
from replay_arm import FRAME
from replay_startup_channels import NOR_HASH, PanelStartup, StockStartup
from spectrum_fixture import lcd_preview

STOCK_FB = 0x20000d78


def stock_measure(stock, side, sample, zero):
    stock.radio.update({0x67: sample, 0x65: 0, 0x63: 0})
    stock.uc.mem_write(0x20002ac8, bytes([side]))
    stock.uc.mem_write(0x20000188, struct.pack('<I', 0x20001400))
    stock.uc.mem_write(0x20001472, struct.pack('<H', zero))
    stock.uc.mem_write(0x200000ae, struct.pack('<hh', 32767, 32767))
    stock.run(0x08005918, 0x0800594a)
    # 在此原厂已用 REG67、半字校准零点算出本次的有符号 dBm。
    dbm = struct.unpack('<i', struct.pack('<I', stock.uc.reg_read(UC_ARM_REG_R6)))[0]
    stock.uc.mem_write(0x200000ae + 2*side, struct.pack('<h', dbm))
    printed = []
    def capture(uc, _addr, _size, _data):
        pointer = uc.reg_read(UC_ARM_REG_R0)
        printed.append(bytes(uc.mem_read(pointer,8)).split(b'\0')[0].decode('ascii'))
    hook = stock.uc.hook_add(UC_HOOK_CODE,capture,begin=0x08014738,end=0x08014738)
    try:
        stock.run(0x080130ac, registers=[(UC_ARM_REG_R0,0x200000ae), (UC_ARM_REG_R1,0)])
    finally:
        stock.uc.hook_del(hook)
    assert printed == ['AB'[side] + str(dbm)]
    page = bytes(stock.uc.mem_read(STOCK_FB + 3*128 + side*64,64))
    return dbm, page


def frame(dev):
    dev.call('panel_draw',FRAME,200)
    return bytes(dev.uc.mem_read(FRAME,1024))


def check(raw, elf, image, screenshot):
    stock = StockStartup(raw)
    stock.nor = image
    stock.uc.mem_write(0x20002410,b'\1')
    stock.uc.mem_write(0x20000010,struct.pack('<I',STOCK_FB))
    count = 0
    frames = []
    for side in range(2):
        nor = bytearray(image)
        nor[0x13000], nor[0x1300c], nor[0x13009], nor[0x13028] = side,0,3,0
        app = PanelStartup(elf)
        app.nor = nor
        app.call('panel_init')
        off = frame(app)
        assert not app.rssi_samples
        nor[0x13028] = 1
        app.call('panel_init')
        band = app.call('bk4829_stock_band',app.freq)
        zero, = struct.unpack_from('<H',nor,0x20010+24*band)
        assert 128 <= zero <= 224
        # 样本包括八个阈值的两侧和相等点，也包括负值、零和正读数。
        levels = {0,zero-1,zero,zero+1,255}
        for threshold in range(-120,-98,3):
            levels.update(zero+threshold+delta for delta in (-1,0,1))
        for strength in sorted(levels):
            app.rf_level = lambda *unused: strength
            now = frame(app)
            dbm, original = stock_measure(stock,side,2*strength+1,zero)
            assert dbm == strength-zero and app.rssi_samples[-1] == app.freq
            start = 4*128*side
            assert now[start+96:start+128] == original[32:64], (side,dbm)
            # 原厂将侧名与强度作为一个字符串传给绘字函数，字段限定宽度。
            # v7 在本侧已有 A/B 标题，用相同的 6 列字体完整显示 dBm 数字。
            expected = bytearray()
            for char in str(dbm):
                pos = 0x56300+6*(ord(char)-ord('!'))
                expected.extend(image[pos:pos+6])
            assert now[start+72:start+72+len(expected)] == expected, (side,dbm)
            assert now[:start] == off[:start] and now[start+128:] == off[start+128:]
            count += 1
            if dbm == -101:
                frames.append(now)
        app.rssi_fault = True
        assert frame(app) == off
        app.rssi_fault = False
        struct.pack_into('<H',nor,0x20010+24*band,0xffff)
        app.call('panel_init')
        assert frame(app) == off
    if screenshot:
        from PIL import Image
        panels = [lcd_preview(f) for f in frames]
        assert len(panels) == 2
        output = Image.new('RGB',(panels[0].width,panels[0].height*2),'white')
        for i, panel in enumerate(panels):
            output.paste(panel,(0,i*panel.height))
        output.save(screenshot)
    return dict(stock_calibration_and_segment_comparisons=count, tested_sides=2,
                disabled_and_invalid_samples='ordinary headings', name_and_frequency_rows_preserved=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('stock',type=Path)
    parser.add_argument('elf',type=Path)
    parser.add_argument('nor',type=Path)
    parser.add_argument('--screen',type=Path)
    args = parser.parse_args()
    raw, nor = unpack_firmware(args.stock.read_bytes()).raw, args.nor.read_bytes()
    assert hashlib.sha256(raw).hexdigest() == STOCK_HASH and hashlib.sha256(nor).hexdigest() == NOR_HASH
    print(json.dumps(check(raw,args.elf,nor,args.screen),indent=2))
