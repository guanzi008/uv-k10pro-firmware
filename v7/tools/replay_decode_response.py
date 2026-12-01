#!/usr/bin/env python3
"""原厂与 v7 均从 BK 数字 IRQ 进入，核验直呼、组呼、响铃、自动回复和拒绝条件。"""
import argparse
import hashlib
import json
from pathlib import Path

from unicorn import UC_HOOK_CODE
from unicorn.arm_const import UC_ARM_REG_R0, UC_ARM_REG_R4

from compare_stock import STOCK_HASH
from fwtool import unpack_firmware
from replay_dtmf import displayed
from replay_keypad import ARGS
from replay_talk_beep import gates
from replay_tx_signals import TimedStock
from replay_voice_tx import DeviceTx, codeplug

CHANNEL = 22 * 64


def configuration(mode, five=False, separator='*'):
    nor = codeplug()
    nor[0x1302c] = mode
    nor[CHANNEL+19], nor[CHANNEL+60] = 1,int(five)
    nor[0x13040] = ord(separator) if separator else 0
    nor[0x13060] = nor[0x13062] = ord('D')
    nor[0x13064] = nor[0x13065] = 30
    nor[0x13078:0x1307b] = b'123'
    nor[0x13080:0x13083] = b'123'
    nor[0x1302b] = 1
    return nor


class Original(TimedStock):
    def __init__(self, raw, nor):
        super().__init__(raw,nor)
        self.run(0x0800dfb4,0x0800dfd0,max_instructions=800000)
        self.frames = []
        def observe(uc,*unused):
            word = bytes(uc.mem_read(uc.reg_read(UC_ARM_REG_R0),14)).split(b'\0')[0]
            self.frames.append(word.decode())
        self.uc.hook_add(UC_HOOK_CODE,observe,begin=0x08018d54,end=0x08018d54)

    def draw(self, uc, address, size, context):
        # 基类的语音 PTT 专项略去原厂蜂鸣，这里必须执行实际本地音频驱动。
        if address != 0x0800e8ce:
            super().draw(uc,address,size,context)

    def byte(self, address):
        return self.uc.mem_read(address,1)[0]

    def service(self):
        for _ in range(2):
            self.run(0x0800d790)


def irq(stock, dev, now, event, code=None):
    if code is not None:
        stock.radio[0xb] = dev.rf_register[0xb] = code << 8
    stock.irq([1,0],[event])
    stock.service()
    dev.event = event
    dev.call('panel_poll',now)


def receive(stock, dev, prefix='123', five=False, sep='*', start=0):
    irq(stock,dev,start+10,4)
    alphabet = '0123456789ABCDE' if five else '0123456789ABCD*#'
    for i,c in enumerate(prefix+('' if five else sep)+'456'):
        irq(stock,dev,start+20+10*i,0x800,alphabet.index(c))
    assert stock.byte(0x200000fd) == (0 if prefix=='987' else 2)
    if prefix != '987':
        assert displayed(dev) == b'CALL 456'
    assert not stock.radio[0x33]&32 and not dev.rf_register[0x33]&32


def reply(raw, elf, value, five=False, sep='*', prefix='123'):
    nor = configuration(value,five,sep)
    # BOT/EOT/ROGER 有各自的普通语音入口，原厂自动回复单独构造所需码串。
    nor[CHANNEL+20], nor[0x13019] = 3,2
    stock,dev = Original(raw,nor),DeviceTx(elf,nor)
    receive(stock,dev,prefix,five,sep)
    decoded = value if value<=3 else 1
    assert stock.byte(0x20002414) == decoded
    ring = prefix!='987' and (decoded&1)!=0
    respond = prefix=='123' and (decoded&2)!=0
    assert (stock.byte(0x20000101),stock.byte(0x200000ff)) == (int(ring),3 if respond else 0)
    assert stock.byte(0x20000104) == (20 if ring else 0)
    assert not stock.byte(0x20000105)
    dev.rf_writes.clear()
    irq(stock,dev,120,8)
    assert bool(stock.byte(0x20000105)) == respond
    assert bool(dev.rf_register[0x33]&32) == respond, (value,five,prefix,dev.notice())
    if not respond: return {'ring':ring,'reply':False}
    stock.events.clear()
    stock.ms=0
    stock.run(0x0800d436,0x0800d444,[(UC_ARM_REG_R4,0)],max_instructions=250000)
    assert stock.frames == ['123'+('' if five else sep)+'AAAAA']
    start = next(i for i,e in enumerate(stock.events) if e[1] == 0x21)
    stop = next(i for i,e in enumerate(stock.events[start:],start) if e[1] == 0x36)
    end = stock.events[stop][0]
    expected = stock.events[start:stop]
    actual = []
    for ms in range(1,end+1):
        dev.rf_writes.clear()
        dev.call('panel_poll',120+ms)
        for reg,val in dev.rf_writes:
            if reg==0x36: break
            actual.append((ms,reg,val))
        assert bool(dev.rf_register[0x33]&32) == (ms < end)
    assert actual == expected, (five, actual, expected)
    assert dev.freq == 435550000 and displayed(dev) == b'CALL 456'
    assert stock.byte(0x200000fd)==2 and stock.byte(0x20000101)==int(ring)
    for t in (5000,5200,5500):
        dev.call('panel_poll',t)
        assert not dev.rf_register[0x33]&32
    return dict(ring=ring,reply=stock.frames[0],compared_writes=len(expected),
                first_symbol_ms=next(t for t,r,v in expected if r==0x71),pa_off_ms=end)


def ringing(raw,elf,cancel=False):
    nor = configuration(1)
    nor[0x13010] = 0  # 原厂第3类铃声独立于普通按键音。
    stock,dev = Original(raw,nor),DeviceTx(elf,nor)
    receive(stock,dev)
    sounds=[]
    expected_writes=[]
    observed_writes=[]
    t=0
    speaker = gates(dev.uc,lambda:t)
    for t in range(500,10621):
        if t == 1900:
            irq(stock,dev,t,8)
        if t%500==0:
            stock.events.clear()
            stock.ms=0
            stock.run(0x0800d32e,0x0800d366,[(UC_ARM_REG_R4,0)])
            pitches=[v for _,r,v in stock.events if r==0x71]
            if pitches:
                assert pitches[0] == 4542
                sounds.append(t)
                expected_writes += [(t+ms,r,v) for ms,r,v in stock.events if ms <= 602]
            dev.write32(dev.symbol['milliseconds'],t)
            dev.call('panel_screen_half_second')
        if cancel and t == 2800:
            # 原厂本地音是同步段，在听完一声后到下个按键分派位置确认。v7 可提前打断本声。
            stock.run(0x080083d0,registers=zip(ARGS,(17,1,0)),max_instructions=200000)
            dev.call('panel_matrix_key',17,1,t)
            assert not stock.byte(0x20000101)
        dev.rf_writes.clear()
        if t%10==0 or t%500 in (22,82,102,107,112):
            dev.call('panel_poll',t)
            observed_writes += [(t,r,v) for r,v in dev.rf_writes]
        assert not dev.rf_register[0x33]&32
    assert sounds==([2500] if cancel else [2500,4000,5500,7000,8500,10000])
    assert [t-20 for t,r,v in observed_writes if r==0x71 and v==4542] == sounds
    if cancel:
        assert (2800,False) in speaker
    else:
        for start in sounds:
            actual=[row for row in observed_writes if start+20<=row[0]<=start+602]
            expected=[row for row in expected_writes if start+20<=row[0]<=start+602]
            assert actual == expected,(actual,expected)
            assert (start+22,True) in speaker and (start+602,False) in speaker
    return sounds


def prevented(raw,elf):
    results={}
    for why in ('busy_before_start','inhibited','battery','raw_cable','menu','CPS','forced','wrong_number','invalid_irq','no_release_since_boot'):
        nor=configuration(2)
        if why=='inhibited': nor[0x1c018+5]=0
        if why=='forced': nor[0x19002]=1
        stock,dev=Original(raw,nor),DeviceTx(elf,nor,readings=((200,)*4 if why=='battery' else (2100,)*4),
                                                       initial_release=why!='no_release_since_boot')
        if why=='forced':
            irq(stock,dev,10,4)
            for i,c in enumerate('123*456'):
                irq(stock,dev,20+i*10,0x800,'0123456789ABCD*#'.index(c))
            assert not stock.byte(0x200000fd) and displayed(dev)!=b'CALL 456'
        else:
            receive(stock,dev,'987' if why=='wrong_number' else '123')
        if why=='menu': dev.call('panel_key',17,90)
        if why=='CPS':
            dev.call('panel_key',17,90)
            dev.call('panel_key',13,100)
        if why=='raw_cable': dev.ptt(True,0,90)
        if why=='busy_before_start':
            # 载波持续期间多次服务均不得起发。
            for ms in range(90,2100,10): dev.call('panel_poll',ms)
            assert not dev.rf_register[0x33]&32
            results[why]='RX'
            continue
        dev.rf_writes.clear()
        if why=='invalid_irq':
            dev.event=0xffff
            dev.call('panel_poll',120)
        else:
            irq(stock,dev,120,8)
        for ms in (130,350,500,1500,3000): dev.call('panel_poll',ms)
        assert not any(r==0x33 and v&32 for r,v in dev.rf_writes),why
        results[why]='RX'
    return results


def cancel_reply(raw,elf):
    cancelled={}
    for why,at in (('raw_ptt_in_predelay',1),('matrix_in_id',400),('raw_ptt_in_200ms',1250),
                   ('raw_ptt_in_tail',1500),('stalled_loop_with_no_tot',21001)):
        nor=configuration(2)
        nor[0x13002]=0
        stock,dev=Original(raw,nor),DeviceTx(elf,nor)
        receive(stock,dev)
        irq(stock,dev,120,8)
        assert dev.rf_register[0x33]&32
        if 'stalled' in why:
            dev.call('panel_poll',120+at)
        else:
            for ms in range(1,at+1): dev.call('panel_poll',120+ms)
            if why.startswith('matrix'): dev.call('panel_matrix_key',18,1,120+at)
            else: dev.ptt(True,0,120+at)
        assert not dev.rf_register[0x33]&32 and dev.freq==435550000
        dev.rf_writes.clear()
        dev.call('panel_poll',25000)
        assert not any(r==0x33 and v&32 for r,v in dev.rf_writes)
        cancelled[why]=at
    return cancelled


def prior_voice_beacon(raw, elf):
    """前一次物理 PTT 需要松键信标时，之后的选呼自动应答须独立结束。"""
    from replay_aprs_ptt import TIM16, packet, settings
    nor = configuration(2)
    aprs_nor = settings(2)
    nor[CHANNEL+8] = 2
    nor[0x1e000:0x1e100] = aprs_nor[0x1e000:0x1e100]
    nor[0xa4b00:0xa4c00] = aprs_nor[0xa4b00:0xa4c00]
    stock, dev = Original(raw,nor), DeviceTx(elf,nor)
    if 'aprs_position_frame' not in dev.symbol: return None
    before = bytes(nor)
    dev.ptt(True,4,100)
    assert dev.on()
    dev.ptt(False,0,200)
    for now in range(201,551): dev.call('panel_poll',now)
    assert dev.read32(TIM16) and packet(dev)[0]
    dev.call('panel_poll',800)
    assert not dev.on()
    receive(stock,dev,start=1000)
    irq(stock,dev,1120,8)
    assert dev.on()
    for now in range(1121,3400):
        dev.call('panel_poll',now)
        assert not dev.read32(TIM16), now
    assert not dev.on() and bytes(nor) == before
    return 'one physical EOT beacon, one selective reply, back to receive'


def main():
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument('stock',type=Path)
    ap.add_argument('elf',type=Path)
    args=ap.parse_args()
    raw=unpack_firmware(args.stock.read_bytes()).raw
    assert hashlib.sha256(raw).hexdigest()==STOCK_HASH
    cases={}
    for five in (False,True):
        for value in (0,1,2,3,4,255):
            for dest in ('123','1D3','987'):
                cases[f'{int(five)}_{value}_{dest}']=reply(raw,args.elf,value,five,prefix=dest)
    for sep in ('','#'):
        cases['delimiter_'+sep]=reply(raw,args.elf,2,sep=sep)
    print(json.dumps(dict(stock=STOCK_HASH,offset='0x1302c',cases=cases,ring_ms=ringing(raw,args.elf),
                          cancel_ms=ringing(raw,args.elf,True),suppressed=prevented(raw,args.elf),
                          interruption_ms=cancel_reply(raw,args.elf),
                          prior_voice_beacon=prior_voice_beacon(raw,args.elf)),indent=2))


if __name__=='__main__':
    main()
