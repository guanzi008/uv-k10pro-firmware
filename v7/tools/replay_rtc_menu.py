#!/usr/bin/env python3
"""逐一比较原厂与 v7 的备用时钟计数、时区取整、日期编辑与寄存器提交。"""
import argparse
import datetime
import hashlib
import json
from pathlib import Path
import struct

from unicorn import UC_HOOK_MEM_READ, UC_HOOK_MEM_WRITE
from unicorn.arm_const import UC_ARM_REG_R0, UC_ARM_REG_R1
from compare_stock import STOCK_HASH
from fwtool import unpack_firmware
from replay_arm import FRAME
from replay_side_keys import radio

RTC = 0x40002800
PWR = 0x40007000
BUF = 0x20001400
ARGS = (UC_ARM_REG_R0,UC_ARM_REG_R1)


def store(uc,addr,v):
    uc.mem_write(addr,struct.pack('<I',v))


def counter(uc):
    hi,lo = struct.unpack('<II',uc.mem_read(RTC+24,8))
    return hi << 16 | lo


def observe(uc):
    log = []
    def record(_uc,_kind,addr,size,value,_data):
        if addr in (PWR,RTC+4,RTC+24,RTC+28):
            log.append((addr,value))
    return uc.hook_add(UC_HOOK_MEM_WRITE,record),log


def verify(raw, elf):
    read = written = 0
    for zone in (0,1,23,39,47):
        stock,dev = radio(raw,elf,lambda n:struct.pack_into('<H',n,0x1301e,zone))
        dev.write32(0x4002105c,0x8103)
        # 在同样的 RTC 就绪/初始上锁状态下观测真实高低半字写入及配置模式。
        _, factory_log = observe(stock.uc)
        _, new_log = observe(dev.uc)
        cases = [0,1,59,86400,0xffff,0x10000,0x7fffffff,0x80000000,0xffffffff]
        epoch = datetime.datetime(1970,1,1)
        for year in (1972,2000,2024,2025,2099,2100,2101):
            base = int((datetime.datetime(year,3,1)-epoch).total_seconds())
            cases.extend((base-86401,base-1,base,base+1))
        for sec in cases:
            store(dev.uc,RTC+24,sec >> 16)
            store(dev.uc,RTC+28,sec & 65535)
            stock.run(0x0801a068,registers=zip(ARGS,(sec,BUF)))
            y,m,d,h,minute,s = struct.unpack('<H5B',stock.uc.mem_read(BUF,7))
            assert dev.call('side_keys_datetime',FRAME,FRAME+4)
            date,hms = struct.unpack('<II',dev.uc.mem_read(FRAME,8))
            assert (date,hms) == (10000*y+100*m+d,10000*h+100*minute+s), (zone,sec,date,hms,y,m,d)
            read += 1
            # 原厂日期解码在两端会按 uint32_t 环回；机身设置只接受真实可表示的 UTC。
            local = sec + (zone-23)*1800
            if not 0 <= local <= 0xffffffff:
                assert not dev.call('side_keys_set_datetime',date,hms)
                continue
            stock.run(0x08019fb4,registers=zip(ARGS,(BUF,BUF+16)))
            original, = struct.unpack('<I',stock.uc.mem_read(BUF+16,4))
            assert original == sec
            for target in (stock.uc,dev.uc):
                store(target,RTC+4,0x28)
                store(target,PWR,0x42)
                store(target,RTC+24,0x55aa)
                store(target,RTC+28,0xaa55)
            factory_log.clear()
            new_log.clear()
            stock.run(0x0801a1b4,registers=[(UC_ARM_REG_R0,original)])
            assert dev.call('side_keys_set_datetime',date,hms)
            assert new_log == factory_log and counter(dev.uc) == counter(stock.uc) == sec, (zone,sec,new_log,factory_log)
            written += 1
    # 非法日历、时间、未就绪或正在提交的 RTC 均不能改写高低计数器。
    for date,hms in ((20230229,0),(20241301,0),(20240001,0),(20240431,0),(20240200,0),
                     (20240229,240000),(20240229,6000),(20240229,236060),(21061231,235959)):
        new_log.clear()
        assert not dev.call('side_keys_set_datetime',date,hms) and not new_log
    store(dev.uc,RTC+4,0x08)
    new_log.clear()
    assert not dev.call('side_keys_set_datetime',20240229,235959) and not new_log
    store(dev.uc,RTC+4,0x28)
    store(dev.uc,PWR,0x142)
    assert dev.call('side_keys_set_datetime',20240229,235959)
    assert dev.read32(PWR) == 0x142
    # 配置已退出后模拟晶体停振，主循环必须能重新取得控制，恢复原来的写保护。
    store(dev.uc,PWR,0x42)
    new_log.clear()
    def stopped(uc,*unused):
        if any(addr == RTC+28 for addr,_ in new_log):
            store(uc,RTC+4,0x08)
    hook = dev.uc.hook_add(UC_HOOK_MEM_READ,stopped,begin=RTC+4,end=RTC+4)
    try:
        assert not dev.call('side_keys_set_datetime',20240229,235959)
    finally:
        dev.uc.hook_del(hook)
    assert dev.read32(PWR) == 0x42 and any(addr == RTC+28 for addr,_ in new_log)
    return dict(timezones=5, stock_calendar_read_cases=read,stock_counter_write_sequences=written,
                invalid_date_time_or_busy_cases=10,already_unlocked_backup_preserved=True,
                stalled_commit_returns_and_relocks=True)


if __name__ == '__main__':
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('stock',type=Path)
    p.add_argument('elf',type=Path)
    a = p.parse_args()
    raw = unpack_firmware(a.stock.read_bytes()).raw
    assert hashlib.sha256(raw).hexdigest() == STOCK_HASH
    print(json.dumps(verify(raw,a.elf),indent=2))
