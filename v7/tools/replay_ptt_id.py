#!/usr/bin/env python3
"""中文原厂 PTT-ID 信道，比较 ANI 从 PTT 按下或放开到最后一个音的逐毫秒寄存器值。"""
import argparse
import hashlib
import json
import struct
from pathlib import Path
from compare_stock import STOCK_HASH
from fwtool import unpack_firmware
from replay_tx_signals import TimedStock
from replay_voice_tx import DeviceTx, codeplug


def replay(raw, elf, mode, five, monitor, roger, custom=False, default=False):
    nor = codeplug()
    nor[22*64+20] = mode
    nor[22*64+60] = five
    nor[0x1302b], nor[0x13019] = monitor, roger
    nor[0x13050], nor[0x13052] = ord('B'), 5 if custom else 3
    struct.pack_into('<15H', nor, 0x130d8, *range(400, 3300, 200))
    for address, value in zip((0x13042,0x13068,0x1306a,0x1306c,0x1306e,0x13070,0x13072,0x13074,0x13076),
                              (83,35,80,61,62,73,75,34,0)):
        struct.pack_into('<H', nor, address, value)
    if not default:
        for addr, text in ((0x13088,b'13*#D'),(0x13098,b'11112E'),(0x130a8,b'2*B'),
                           (0x130b8,b'22221E')):
            nor[addr:addr+16] = text + bytes(16-len(text))
    stock = TimedStock(raw, nor)
    stock.run(0x0800dfb4,0x0800dfd0,max_instructions=800000)
    dev = DeviceTx(elf,nor)
    stock.events.clear()
    stock.ms = 0
    assert stock.press()
    dev.ptt(True,4,100)
    bot = len(stock.events)
    if mode & 1:
        start = next(i for i, (_,r,_) in enumerate(stock.events) if r == 0x21)
        actual = []
        for delta in range(1,stock.ms+1):
            dev.rf_writes.clear()
            dev.call('panel_poll',100+delta)
            actual.extend((delta,r,w) for r,w in dev.rf_writes)
        assert actual == stock.events[start:], ('bot',mode,five,monitor,actual,stock.events[start:])
    assert dev.on()
    stock.events.clear()
    stock.ms = 0
    stock.release()
    end = next(i for i, (_,r,_) in enumerate(stock.events) if r == 0x36)
    final = stock.events[end][0]
    writes = []
    for ms in range(final+1):
        dev.rf_writes.clear()
        if ms:
            dev.call('panel_poll',3000+ms)
        else:
            dev.ptt(False,0,3000)
        for reg, val in dev.rf_writes:
            if reg == 0x36:
                break
            writes.append((ms,reg,val))
        assert bool(dev.rf_register[0x33]&32) == (ms < final)
    assert writes == stock.events[:end], ('eot',mode,five,monitor,writes,stock.events[:end])
    return {'bot_registers': bot, 'eot_registers': end, 'eot_finish_ms': final}


def interruption(elf):
    results = {}
    for name in ('release_before_bot', 'release_during_bot', 'timeout_in_bot',
                 'pc13_during_eot', 'matrix_during_eot', 'timeout_in_eot'):
        nor = codeplug()
        nor[22 * 64 + 20] = 2 if 'eot' in name else 1
        nor[0x1302b] = 1
        dev = DeviceTx(elf, nor)
        dev.ptt(True, 4, 100)
        if 'bot' in name:
            if name != 'release_before_bot':
                dev.call('panel_poll', 425)
                assert dev.rf_register[0x30] == 0xc3fa
            if name.startswith('timeout'):
                dev.call('panel_poll', 60000)
            else:
                dev.ptt(False,0,450)
        else:
            dev.ptt(False,0,250)
            dev.call('panel_poll',252)
            dev.call('panel_poll',312)
            assert dev.rf_register[0x30] == 0xc3fa
            if name.startswith('pc13'):
                dev.ptt(True,4,320)
            elif name.startswith('matrix'):
                assert dev.call('side_key_event',17,1,0,320)
            else:
                dev.call('panel_poll',60000)
        assert not dev.rf_register[0x33]&32 and dev.freq == 435550000
        assert not dev.call('bk4829_receiving')
        results[name] = 'RX'
    return results


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('stock',type=Path)
    ap.add_argument('elf',type=Path)
    args = ap.parse_args()
    raw = unpack_firmware(args.stock.read_bytes()).raw
    assert hashlib.sha256(raw).hexdigest() == STOCK_HASH
    cases = {}
    for mode in (1,2,3):
        for five in (0,1):
            for monitor in (0,1):
                roger = (mode + five + monitor) % 3
                cases[f'mode_{mode}_five_{five}_monitor_{monitor}_roger_{roger}'] = replay(
                    raw,args.elf,mode,five,monitor,roger,custom=bool(monitor),default=mode==2)
    print(json.dumps({'physical_transmission':False,'cases':cases,
                      'interruption':interruption(args.elf)},indent=2))


if __name__ == '__main__':
    main()
