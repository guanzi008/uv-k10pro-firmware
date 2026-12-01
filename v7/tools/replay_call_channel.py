#!/usr/bin/env python3
"""核对原厂即呼键与 v7 面板的进台、返回和无效信道处理。"""
import argparse
import hashlib
import json
from pathlib import Path
import struct

from unicorn.arm_const import UC_ARM_REG_R0, UC_ARM_REG_R1, UC_ARM_REG_R2
from compare_stock import STOCK_HASH
from fwtool import unpack_firmware
from replay_arm import Lab
from replay_channel_scan import StockScan
from replay_startup_channels import NOR_HASH
from replay_voice_tx import DeviceTx


def enter_original(stock, side):
    # 原厂主键分派，数字 9 的短按释放走即呼的进入/退回分支。
    registers = (UC_ARM_REG_R0, UC_ARM_REG_R1, UC_ARM_REG_R2)
    stock.run(0x0800a04c,registers=zip(registers,(9,0,0)))
    stock.run(0x0800eea0,registers=zip(registers,(side,2)))
    stock.run(0x08006b9c)


def enter_v7(dev, now):
    dev.call('panel_key',9,now)
    dev.call('panel_key_long',9,now+1280)
    assert not dev.on()
    assert not any(reg == 0x36 and value > 255 for reg,value in dev.rf_writes)


def compare(raw, elf, nor):
    results = []
    starts = [15, 1004]
    if 'channels_weather' in Lab(elf).symbol:
        starts.append(1006)
    for side in (0,1):
        for first in starts:
            fixture = bytearray(nor)
            fixture[0x13000], fixture[0x1300c], fixture[0x13008], fixture[0x1900a] = side,0,1,0
            struct.pack_into('<H',fixture,0x1300e,22)
            struct.pack_into('<H',fixture,0x15000+2*side,first)
            stock, dev = StockScan(raw,fixture), DeviceTx(elf,fixture)
            stock.uc.mem_write(0x2000251a,b'\0')  # 原厂允许数字快捷键。
            before = dev.state()
            assert before == stock.state()
            dev.rf_writes.clear()
            for step in (1,2):
                enter_original(stock,side)
                enter_v7(dev,step*2000)
                actual = dev.state()
                assert actual == stock.state(), (side,first,step,actual,stock.state())
                assert actual['sides'][side] == (23 if step == 1 else before['sides'][side])
                assert dev.freq == actual['tuned_hz']
            results.append(dict(side='AB'[side],start=before['sides'][side],returned_hz=actual['tuned_hz']))
    # 即呼指向空槽。原厂和 v7 保留本侧原频率，v7 也不能发射。
    fixture = bytearray(nor)
    fixture[0x1300c] = fixture[0x13000] = 0
    struct.pack_into('<H',fixture,0x1300e,998)
    stock, dev = StockScan(raw,fixture), DeviceTx(elf,fixture)
    stock.uc.mem_write(0x2000251a,b'\0')
    before = dev.state()
    enter_original(stock,0)
    dev.rf_writes.clear()
    enter_v7(dev,100)
    assert before == stock.state() == dev.state() and dev.notice() == 'EMPTY CALL CHANNEL'
    return dict(recall_round_trips=results, empty_slot_preserves_channel=True,physical_transmission=False)


if __name__ == '__main__':
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('stock',type=Path)
    p.add_argument('elf',type=Path)
    p.add_argument('nor',type=Path)
    a = p.parse_args()
    raw,nor = unpack_firmware(a.stock.read_bytes()).raw,a.nor.read_bytes()
    assert hashlib.sha256(raw).hexdigest() == STOCK_HASH and hashlib.sha256(nor).hexdigest() == NOR_HASH
    print(json.dumps(compare(raw,a.elf,nor),indent=2))
