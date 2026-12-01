#!/usr/bin/env python3
"""从两制式的联系人菜单到物理 PTT，比较原厂号码、调制寄存器及每个音的起止。"""
import argparse
import hashlib
import json
from pathlib import Path
import struct
from unicorn import UC_HOOK_CODE
from unicorn.arm_const import (UC_ARM_REG_LR, UC_ARM_REG_PC, UC_ARM_REG_R0, UC_ARM_REG_R1,
                               UC_ARM_REG_R2, UC_ARM_REG_R4, UC_ARM_REG_R6, UC_ARM_REG_R7)
from compare_stock import STOCK_HASH
from fwtool import unpack_firmware
from replay_ptt_id import TimedStock
from replay_voice_tx import DeviceTx, codeplug

ARGS = (UC_ARM_REG_R0,UC_ARM_REG_R1,UC_ARM_REG_R2)


def fixture(five,number,delimiter):
    nor = codeplug()
    nor[22*64+20], nor[22*64+60] = 0,five
    nor[0x13040] = delimiter
    nor[0x13078:0x1307c], nor[0x13080:0x13084] = b'789\0',b'089\0'
    nor[0x13060] = nor[0x13062] = ord('A')
    address = 0x1a000+2048*five+15*24
    nor[address:address+24] = b'CONTACT'.ljust(16,b'\0') + number.ljust(8,b'\0')
    return nor


def choose_stock(stock, five):
    u = stock.uc
    stock.run(0x08006f6e,registers=zip(ARGS,(five,15,0x20001300)))
    u.mem_write(0x2000010d,bytes([u.reg_read(UC_ARM_REG_R0)]))
    u.mem_write(0x20000219,bytes(u.mem_read(0x20001310,4)))
    u.mem_write(0x20000108,bytes([5+five]))
    u.mem_write(0x20000228,struct.pack('<I',15))
    def skip(uc,*unused):
        uc.reg_write(UC_ARM_REG_PC,uc.reg_read(UC_ARM_REG_LR))
    u.hook_add(UC_HOOK_CODE,skip,begin=0x08011df8,end=0x08011df8)
    stock.run(0x08010dd4,registers=[(UC_ARM_REG_R0,10)])
    assert u.mem_read(0x2000010b+five,1) == b'\x0f'
    return u.mem_read(0x200000fa,2) == b'\x01\x03'


def choose_v7(dev,five):
    dev.call('panel_key',17,100)
    dev.call('panel_key_long',17,1380)
    for key in (*([13]*(5+five)),17,*([13]*10),17,1,6,17,17):
        dev.call('panel_screen_key')
        dev.call('panel_key',key,1400)
    assert not dev.on()
    return not dev.call('factory_menu_active')


def compare(raw,elf,five,number,delimiter):
    nor = fixture(five,number,delimiter)
    original = bytes(nor)
    stock,dev = TimedStock(raw,nor),DeviceTx(elf,nor)
    stock.run(0x0800dfb4,0x0800dfd0,max_instructions=800000)
    chosen = choose_stock(stock,five)
    assert choose_v7(dev,five) == chosen and bytes(nor) == original
    if not chosen: return None
    assert bytes(stock.uc.mem_read(0x20002eb8,4)).split(b'\0')[0] == number[:3]
    assert dev.notice() == 'PTT CALL '+number[:3].decode()
    stock.run(0x0800a948,0x0800a974,[(UC_ARM_REG_R4,0),(UC_ARM_REG_R6,0x200000fb),(UC_ARM_REG_R7,1)])
    strings = []
    def record(uc,*unused):
        strings.append(bytes(uc.mem_read(uc.reg_read(UC_ARM_REG_R0),14)).split(b'\0')[0].decode())
    stock.uc.hook_add(UC_HOOK_CODE,record,begin=0x08018d54,end=0x08018d54)
    stock.events.clear()
    stock.ms = 0
    assert stock.press()
    dev.ptt(True,4,2000)
    assert len(strings) == 1 and dev.on()
    start = next(i for i,(_,reg,_) in enumerate(stock.events) if reg == 0x21)
    actual = []
    for ms in range(1,stock.ms+1):
        dev.rf_writes.clear()
        dev.call('panel_poll',2000+ms)
        actual.extend((ms,r,w) for r,w in dev.rf_writes)
    assert actual == stock.events[start:],(five,number,strings,actual,stock.events[start:])
    dev.ptt(False,0,5000)
    for ms in range(5001,5600):
        dev.call('panel_poll',ms)
    assert not dev.on() and bytes(nor) == original
    return dict(mode='Five' if five else 'DTMF',number=number.decode(),sequence=strings[0],
                modulation_writes=len(actual))


def cancel_and_retry(elf):
    cases = []
    for reason in ('exit','timeout','battery','busy','pin','wrong_format'):
        nor = fixture(0,b'456',35)
        if reason == 'busy': nor[22*64+17] = 1
        if reason == 'wrong_format': nor[22*64+60] = 1
        nor[0x13029] = 8
        original = bytes(nor)
        d = DeviceTx(elf,nor)
        chosen = choose_v7(d,0)
        assert not d.on() and bytes(nor) == original
        if reason == 'wrong_format':
            assert not chosen
            cases.append(reason)
            continue
        assert chosen and d.notice() == 'PTT CALL 456'
        if reason == 'exit':
            d.call('panel_screen_key')
            d.call('panel_key',18,1900)
        elif reason == 'timeout':
            # 倒计时由最后一次菜单确认按键重装，然后递减到零。
            for _ in range(17): d.call('panel_screen_half_second')
        else:
            if reason == 'battery': d.voltages = [1200]*4
            if reason == 'pin': d.early_release = d.pin_reads+2
            if reason == 'busy':
                d.event = 4
                d.call('panel_poll',1900)
            d.ptt(True,4,2000)
            assert not d.on() and not d.call('tx_id_active'), (reason,d.notice())
            d.ptt(False,0,2200)
            d.voltages = [2100]*4
            if reason == 'busy':
                d.event = 8
                d.call('panel_poll',2250)
        d.ptt(True,4,3000)
        assert d.on() and not d.call('tx_id_active'), (reason,d.notice())
        d.ptt(False,0,3500)
        d.call('panel_poll',4000)
        assert not d.on() and bytes(nor) == original
        cases.append(reason)
    return cases


def packet_and_contact(raw,elf):
    from replay_aprs_ptt import packet, settings, TIM16, reference
    cases = []
    for mode, aborted in ((1,False),(2,False),(1,True)):
        nor = fixture(0,b'456',35)
        aprs_nor = settings(mode)
        nor[0x1e000:0x1e100] = aprs_nor[0x1e000:0x1e100]
        nor[0xa4b00:0xa4c00] = aprs_nor[0xa4b00:0xa4c00]
        nor[22*64+8] = mode
        original = bytes(nor)
        _,expected = reference(raw,nor)
        dev = DeviceTx(elf,nor)
        assert choose_v7(dev,0)
        dev.ptt(True,4,2000)
        if mode == 1:
            assert dev.read32(TIM16) and not dev.call('tx_id_active')
            if aborted:
                dev.ptt(False,0,2060)
                assert not dev.read32(TIM16) and not dev.on()
                dev.ptt(True,4,3000)
                if dev.read32(TIM16):
                    packet(dev)
                    dev.call('panel_poll',4000)
                assert dev.on() and not dev.call('tx_id_active')
                cases.append('released before beacon completed')
                continue
            assert packet(dev)[0] == expected[0]['frame']
            dev.call('panel_poll',3000)
        assert dev.on() and dev.call('tx_id_active')
        tones = []
        for t in range(3001 if mode == 1 else 2001,4900):
            dev.rf_writes.clear()
            dev.call('panel_poll',t)
            pitches = [word for reg, word in dev.rf_writes if reg == 0x71 and word]
            tones.extend(pitches)
        assert len(tones) == 7 and not dev.call('tx_id_active'),tones
        dev.ptt(False,0,5000)
        for t in range(5001,5351): dev.call('panel_poll',t)
        if mode == 2:
            assert packet(dev)[0] == expected[0]['frame']
            dev.call('panel_poll',6000)
        assert not dev.on() and bytes(nor) == original
        cases.append('beacon then contact' if mode == 1 else 'contact then beacon')
    return cases


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('stock',type=Path)
    parser.add_argument('elf',type=Path)
    args = parser.parse_args()
    raw = unpack_firmware(args.stock.read_bytes()).raw
    assert hashlib.sha256(raw).hexdigest() == STOCK_HASH
    results = [compare(raw,args.elf,f,n,sep) for f,n,sep in
               ((0,b'456',35),(1,b'484',35),(0,b'4',35),(0,b'4A6',0),(1,b'4A6',35),(1,b'444',35))]
    assert compare(raw,args.elf,0,b'',35) is None
    has_aprs = 'aprs_position_frame' in DeviceTx(args.elf,codeplug()).symbol
    print(json.dumps(dict(contact_calls=results, empty_slot_denied=True,
                          cancel_or_refuse=cancel_and_retry(args.elf),
                          aprs_combined=packet_and_contact(raw,args.elf) if has_aprs else []),indent=2))
