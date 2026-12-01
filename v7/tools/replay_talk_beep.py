#!/usr/bin/env python3
"""核对原厂 TALK BEEP 从物理 PTT 去抖、BOT、许可音至恢复话音和松键的链路。"""
import argparse
import hashlib
import json
from pathlib import Path

from unicorn import UC_HOOK_CODE, UC_HOOK_MEM_WRITE
from unicorn.arm_const import UC_ARM_REG_LR, UC_ARM_REG_PC, UC_ARM_REG_R0

from compare_stock import STOCK_HASH
from fwtool import unpack_firmware
from replay_keypad import BUFFER, NONE
from replay_tx_signals import TimedStock
from replay_voice_tx import DeviceTx, codeplug
from replay_vox import setup as vox_settings

WORD_1500, WORD_1250 = 0x3c7e, 0x3269
TX_BIT = 32
CHANNEL = 22 * 64


def fixture(setting=1, bot=0, five=False, sidetone=False, roger=0):
    nor = codeplug()
    nor[0x1301d], nor[0x13019] = setting, roger
    nor[CHANNEL+20], nor[CHANNEL+60], nor[0x1302b] = bot, int(five), int(sidetone)
    return nor


def gates(uc, now):
    events = []
    def hook(_uc, _kind, address, _size, value, _ctx):
        if value & 64 and address in (0x50000018,0x50000028):
            events.append((now(), address == 0x50000018))
    uc.hook_add(UC_HOOK_MEM_WRITE, hook, begin=0x50000018, end=0x50000028)
    return events


def stock_press(raw, nor):
    stock = TimedStock(raw,nor)
    stock.run(0x0800dfb4,0x0800dfd0,max_instructions=800000)
    stock.uc.mem_write(0x200000d2, bytes([NONE,NONE]))
    down = False
    def pins(uc, addr, *unused):
        uc.reg_write(UC_ARM_REG_R0,NONE if addr == 0x08019340 else int(not down))
        uc.reg_write(UC_ARM_REG_PC,uc.reg_read(UC_ARM_REG_LR))
    for addr in (0x08019340,0x0801b808):
        stock.uc.hook_add(UC_HOOK_CODE,pins,begin=addr,end=addr)
    speaker = gates(stock.uc, lambda:stock.ms)
    for _ in range(6): stock.run(0x08008ae8)
    down = True
    for _ in range(4):
        stock.run(0x08008ae8)
        assert not stock.radio[0x33] & TX_BIT
    stock.events.clear()
    speaker.clear()
    stock.ms = 0
    stock.run(0x08008ae8,max_instructions=300000)
    return stock, speaker


def panel_press(elf, nor):
    dev = DeviceTx(elf,nor,initial_release=False)
    # 未接触矩阵，PC13 是独立 PTT。五拍去抖与原厂完全相同。
    if not dev.call('keypad_init'):
        dev.ptt(False,0,0)
        dev.ptt(True,4,100)
        return dev, False
    for t in range(10):
        down = t >= 6
        dev.write32(0x50000810, 0 if down else 1 << 13)
        assert dev.call('keypad_poll',t*10,BUFFER)
        _,_,_,flags,raw,_ = dev.uc.mem_read(BUFFER,6)
        assert bool(raw) == down
        dev.ptt(bool(raw),flags,t*10)
        assert not dev.rf_register[0x33] & TX_BIT
    dev.write32(0x50000810,0)
    assert dev.call('keypad_poll',100,BUFFER)
    flags = dev.uc.mem_read(BUFFER+3,1)[0]
    assert flags & 4
    dev.ptt(True,flags,100)
    return dev, True


def compare(raw, elf, value, mode, five, sidetone, roger):
    nor = fixture(value,mode,five,sidetone,roger)
    stock, stock_gate = stock_press(raw,nor)
    assert stock.uc.mem_read(0x20002405,1)[0] == int(value == 1)
    dev, physical = panel_press(elf,nor)
    assert stock.radio[0x33] & TX_BIT and dev.rf_register[0x33] & TX_BIT
    t = 0
    speaker = gates(dev.uc,lambda:t)
    trace = []
    for t in range(1,stock.ms+1):
        dev.rf_writes.clear()
        dev.call('panel_poll',100+t)
        trace.extend((t,r,v) for r,v in dev.rf_writes)
        assert dev.rf_register[0x33] & TX_BIT
    assert dev.on() and not dev.call('bk4829_receiving')
    pitches = [row for row in stock.events if row[1:] in ((0x71,WORD_1500),(0x71,WORD_1250))]
    if value == 1:
        assert len(pitches) == 2
        start = next(i for i,e in enumerate(stock.events) if e == (pitches[0][0],0x21,0x06fd))
        # 逐写比较两个音调及恢复麦克风的全部 BK 编程。带 BOT 时同时核对之前的整段。
        if mode & 1:
            start = next(i for i,e in enumerate(stock.events) if e[1] == 0x21)
        expected = stock.events[start:]
        assert trace == expected, (mode,five,trace,expected)
        gate = [(ms,v) for ms,v in stock_gate if ms >= pitches[0][0]]
        assert [(ms,v) for ms,v in speaker if ms >= pitches[0][0]] == gate
        assert gate == [(pitches[0][0]+52,True),(pitches[0][0]+212,False)]
    else:
        assert not trace and not pitches
    # 设置了 ROGER / EOT 时，起发序列释放共享音调发生器，松手后依旧执行原有尾音。
    stock.events.clear()
    stock.ms = 0
    stock.release()
    stop = next(i for i,(_,r,_) in enumerate(stock.events) if r == 0x36)
    until = stock.events[stop][0]
    ending = []
    for ms in range(until+1):
        dev.rf_writes.clear()
        if ms: dev.call('panel_poll',3000+ms)
        else: dev.ptt(False,0,3000)
        for r,v in dev.rf_writes:
            if r == 0x36: break
            ending.append((ms,r,v))
    assert ending == stock.events[:stop] and not dev.rf_register[0x33] & TX_BIT
    return dict(physical_gpio=physical, tone_words_at_ms=pitches, start_register_writes=len(trace),
                ending_register_writes=len(ending), tx_release_ms=until)


def guards(raw, elf):
    out = {}
    for kind in ('busy','battery','inhibited_band','held_from_boot','released_during_prepare'):
        nor = fixture()
        if kind == 'busy': nor[CHANNEL+17] = 1
        if kind == 'inhibited_band': nor[0x1c018+5] = 0
        dev = DeviceTx(elf,nor,readings=((200,)*4 if kind == 'battery' else (2100,)*4),
                       initial_release=kind != 'held_from_boot')
        if kind == 'busy':
            dev.event = 4
            dev.call('panel_poll',10)
            assert dev.call('bk4829_receiving')
        if kind == 'released_during_prepare':
            dev.early_release = dev.pin_reads + 2
        dev.rf_writes.clear()
        dev.ptt(True,4,100)
        for ms in (425,475,477,517,537,577,597,637): dev.call('panel_poll',100+ms)
        assert not dev.rf_register[0x33] & TX_BIT
        assert all(not (r == 0x71 and v in (WORD_1500,WORD_1250)) for r,v in dev.rf_writes)
        out[kind] = 'RX'
    for name in ('VOX','1750'):
        nor = vox_settings() if name == 'VOX' else fixture()
        nor[0x1301d] = 1
        dev = DeviceTx(elf,nor)
        dev.call('side_keys_init')
        dev.rf_writes.clear()
        if name == 'VOX':
            dev.event = 16
            dev.call('panel_poll',10)
            dev.call('panel_poll',210)
            assert dev.on()
        else:
            dev.call('panel_side_1750',10)
            assert dev.rf_register[0x71] == 18067 and dev.rf_register[0x33] & TX_BIT
        for t in range(220,900,10): dev.call('panel_poll',t)
        assert not any(r == 0x71 and v in (WORD_1500,WORD_1250) for r,v in dev.rf_writes)
        out[name] = 'no permission tone'
    dev = DeviceTx(elf,fixture())
    dev.ptt(True,4,100)
    dev.call('panel_poll',425)
    assert dev.rf_register[0x30] == 0xc3fa
    dev.rf_writes.clear()
    dev.call('panel_ptt_digit',1,True,426)
    dev.call('panel_ptt_digit',1,False,427)
    assert not dev.rf_writes
    dev.call('panel_poll',60000)
    assert not dev.rf_register[0x33] & TX_BIT and not dev.call('bk4829_receiving')
    out['TOT_while_playing'] = 'RX'
    out['DTMF_while_playing'] = 'ignored'
    stock = TimedStock(raw, fixture())
    stock.ms = 0
    stock.events.clear()
    assert stock.press()
    assert not any(r == 0x71 and v == WORD_1500 for _,r,v in stock.events)
    out['stock_no_physical_PTT_latch'] = 'no permission tone'
    return out


def interrupt(elf):
    out = {}
    for when in (5,324,326,376,379,425,450,490,511):
        dev = DeviceTx(elf,fixture())
        dev.ptt(True,4,100)
        for t in range(1,when+1): dev.call('panel_poll',100+t)
        dev.ptt(False,0,100+when)
        assert not dev.rf_register[0x33] & TX_BIT and not dev.call('bk4829_receiving')
        dev.rf_writes.clear()
        dev.call('panel_poll',800)
        assert not any(r in (0x70,0x71) for r,v in dev.rf_writes)
        out[when] = 'RX'
    return out


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('stock',type=Path)
    p.add_argument('elf',type=Path)
    args = p.parse_args()
    raw = unpack_firmware(args.stock.read_bytes()).raw
    assert hashlib.sha256(raw).hexdigest() == STOCK_HASH
    cases = {}
    for value,mode,five,sidetone,roger in ((0,0,0,0,0),(2,0,0,0,0),(255,0,0,0,0),
                                          (1,0,0,0,0),(1,1,0,0,1),(1,3,1,1,2),(1,2,0,1,1)):
        name = f'value_{value}_id_{mode}_five_{five}_sidetone_{sidetone}_roger_{roger}'
        cases[name] = compare(raw,args.elf,value,mode,five,sidetone,roger)
    print(json.dumps(dict(stock=STOCK_HASH, offset='0x1301d', cases=cases,
                          guards=guards(raw,args.elf), early_release_ms=interrupt(args.elf)),indent=2))


if __name__ == '__main__':
    main()
