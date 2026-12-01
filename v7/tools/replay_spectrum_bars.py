#!/usr/bin/env python3
"""比较 8.01.49 原厂柱状图指令与 v7 实际扫频、调参考电平后的 LCD 图面。"""
import argparse
import hashlib
import json
from pathlib import Path
import struct

from unicorn import UC_HOOK_CODE
from unicorn.arm_const import UC_ARM_REG_R0, UC_ARM_REG_R1, UC_ARM_REG_R7
from compare_stock import STOCK_HASH
from fwtool import unpack_firmware
from replay_arm import FRAME, Lab
from replay_channel_fonts import apply_v6_fonts
from replay_startup_channels import NOR_HASH, StockStartup, supply_nor
from replay_startup_screen import return_now
from spectrum_fixture import BAND_OFFSETS, BINS, START_HZ, STEP_HZ, STRONG_BIN, lcd_preview, level

STOCK_FB = 0x20000d78
PAGE = 128


def stock_column(stock, x, height):
    stock.run(0x080136ec,registers=[(UC_ARM_REG_R0,x),(UC_ARM_REG_R1,height & 0xffffffff)])

class Radio(Lab):
    def __init__(self, elf, nor):
        self.nor = nor
        super().__init__(elf)

    def read_nor(self, uc, *args):
        if self.nor is None:
            return super().read_nor(uc,*args)
        supply_nor(uc,self.nor)
        uc.reg_write(UC_ARM_REG_R0,1)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('stock',type=Path)
    parser.add_argument('elf',type=Path)
    parser.add_argument('--nor',type=Path)
    parser.add_argument('--v6',type=Path,help='在 NOR 副本中应用 v6 字库并核对另一幅整帧')
    parser.add_argument('--screen',type=Path)
    args = parser.parse_args()
    if args.v6 and not args.nor:
        parser.error('--v6 需要 --nor')
    raw = unpack_firmware(args.stock.read_bytes()).raw
    assert hashlib.sha256(raw).hexdigest() == STOCK_HASH
    nor = args.nor.read_bytes() if args.nor else None
    if nor:
        assert hashlib.sha256(nor).hexdigest() == NOR_HASH
    stock, app = StockStartup(raw), Radio(args.elf,nor)
    stock.nor = nor
    stock.uc.mem_write(0x20000010,struct.pack('<I',STOCK_FB+PAGE))
    start,step = START_HZ//10,STEP_HZ//10
    stock.uc.mem_write(0x20000290,struct.pack('<IIIH',start+64*step,start,start+127*step,step))
    stock.uc.mem_write(0x2000029e,struct.pack('<H',BAND_OFFSETS[2]))
    stock.uc.mem_write(0x200002a7,b'\x01')  # 当前选择为参考电平 R，在标题上反色。
    stock.uc.hook_add(UC_HOOK_CODE,return_now,begin=0x08019acc,end=0x08019acc)
    seed = bytes((i*57+11) & 255 for i in range(1024))
    stock.uc.mem_write(STOCK_FB,seed)
    app.uc.mem_write(FRAME,seed)
    for height in range(-128,128):
        x = (height+128) % BINS
        stock_column(stock,x,height)
        app.call('spectrum_stock_column',FRAME,x,height & 0xffffffff)
        assert stock.uc.mem_read(STOCK_FB,1024) == app.uc.mem_read(FRAME,1024), (height,x)

    assert app.call('receiver_start',1,START_HZ,STEP_HZ,0) == 0
    assert app.call('receiver_refresh_needed')
    redraws = []
    for ms in range(769):
        app.call('receiver_poll',ms)
        if app.call('receiver_refresh_needed'):
            redraws.append(len(app.rssi_samples))
    assert app.rssi_samples == [START_HZ+i*STEP_HZ for i in range(BINS)]
    assert redraws == [*range(1,127,5),128]
    radio_counts = (len(app.rf_reads),len(app.rf_writes),len(app.rssi_samples))
    previous = -120
    results = []
    for reference in (-120,-111,-160,60):
        key = 2 if reference > previous else 8
        for _ in range(abs(reference-previous)):
            app.call('panel_key',key,770)
        if reference in (-160,60):
            app.call('panel_key',key,770)
        stock.uc.mem_write(0x2000015a,struct.pack('<h',reference))
        stock.uc.mem_write(STOCK_FB,bytes(1024))
        for x in range(BINS):
            stock.run(0x08012c4e,0x08012c6c,[(UC_ARM_REG_R0,2*level(x)),(UC_ARM_REG_R7,0)])
            height = stock.uc.reg_read(UC_ARM_REG_R1) & 255
            stock.uc.mem_write(0x20002f78+x,bytes([height]))
            stock_column(stock,x,height if height<128 else height-256)
        screen = app.frame(770)
        expected = stock.uc.mem_read(STOCK_FB,1024)
        # 原厂和 v7 在第 3 页叠加扫描指示和游标文字。无覆盖的列及底下四页逐字节比对。
        overlay = set(range(3)) | set(range(STRONG_BIN-3,STRONG_BIN+3+7*6))
        assert screen[4*PAGE:] == expected[4*PAGE:]
        assert all(screen[3*PAGE+x] == expected[3*PAGE+x] for x in range(PAGE) if x not in overlay)
        if nor:
            stock.run(0x08012d2c,0x08012d4c)
            stock.run(0x08016734,max_instructions=180000)
            original = bytes(stock.uc.mem_read(STOCK_FB,1024))
            assert screen == original, (reference,[i for i,(a,b) in enumerate(zip(screen,original)) if a!=b][:20])
        if reference == -111 and args.screen:
            lcd_preview(screen).save(args.screen)
        results.append(dict(reference_dbm=reference,plot_bytes_compared=5*PAGE-len(overlay),full_frame_equal=bool(nor),
                            frame_sha256=hashlib.sha256(screen).hexdigest()))
        previous = reference
    app.call('panel_key',0,780)
    assert app.frame(780) != screen
    app.call('panel_key',0,790)
    assert app.frame(790) == screen
    assert (len(app.rf_reads),len(app.rf_writes),len(app.rssi_samples)) == radio_counts
    edges = []
    if nor:
        cases = [('tied_edges',lambda x,_: 140 if x in (0,127) else 65,0,nor),
                 ('right_edge',lambda x,_: 140 if x==127 else 65,127,nor),
                 ('flat',lambda x,_: 70,0,nor),
                 ('quantized_tie',lambda x,_: 100 if x==5 else 101 if x==90 else 60,5,nor)]
        if args.v6:
            v6 = bytearray(nor)
            apply_v6_fonts(v6,args.v6)
            cases.append(('v6_font_resource',level,STRONG_BIN,v6))
        for name,profile,peak,resource in cases:
            stock.nor = resource
            app = Radio(args.elf,resource)
            app.rf_level = profile
            assert app.call('receiver_start',1,START_HZ,STEP_HZ,0) == 0
            # -111 与本段校准 175 的差使 100、101 在相邻整数 dB 上量化为同一格。
            for _ in range(9):
                app.call('panel_key',2,0)
            for ms in range(769):
                app.call('receiver_poll',ms)
            stock.uc.mem_write(0x2000015a,struct.pack('<h',-111))
            for x in range(BINS):
                stock.run(0x08012c4e,0x08012c6c,[(UC_ARM_REG_R0,2*profile(x,0)),(UC_ARM_REG_R7,0)])
                stock.uc.mem_write(0x20002f78+x,bytes([stock.uc.reg_read(UC_ARM_REG_R1) & 255]))
            stock.run(0x08012d2c,0x08012d4c)
            assert stock.uc.mem_read(0x200002a4,1) == bytes([peak])
            stock.run(0x08016734,max_instructions=180000)
            assert app.frame(770) == stock.uc.mem_read(STOCK_FB,1024), name
            edges.append(dict(profile=name,peak_bin=peak,full_frame_equal=True))
    print(json.dumps(dict(stock_sha256=STOCK_HASH,column_height_cases=256,calibrated_bk_frames=results,
                          edge_and_tie_frames=edges,redraw_requests_at_sample=redraws,
                          toggle_preserves_samples=True,view_and_reference_rf_transactions=0,physical_radio=False),indent=2))


if __name__ == '__main__':
    main()
