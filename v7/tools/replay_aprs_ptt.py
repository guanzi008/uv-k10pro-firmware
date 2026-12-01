#!/usr/bin/env python3
"""用相同信道和位置，经原厂真实 PTT 入口和 v7 面板比较前、后信标及发射门控。"""
import argparse
import hashlib
import json
import struct
from pathlib import Path

from unicorn import UC_HOOK_CODE, UC_HOOK_MEM_READ
from unicorn.arm_const import UC_ARM_REG_LR, UC_ARM_REG_PC

from compare_stock import STOCK_HASH
from fwtool import unpack_firmware
from replay_aprs import Official, R, sample_nor
from replay_keypad import BUFFER, FirmwareKeys, NONE
from replay_tx_signals import TimedStock
from replay_voice_tx import DeviceTx

CHANNEL = 22 * 64
TIM16 = 0x40014400
VOICE_HZ = 435550000
PRESETS = [43100000 + i * 10000 for i in range(8)]


class Radio(DeviceTx):
    failed_address = None

    def read_nor(self, uc, address, size, context):
        if uc.reg_read(R[0]) == self.failed_address:
            uc.reg_write(R[0], 0)
            uc.reg_write(UC_ARM_REG_PC, uc.reg_read(UC_ARM_REG_LR))
        else:
            super().read_nor(uc, address, size, context)


def settings(mode, preset=0, roger=0):
    nor = sample_nor(b'WIDE1-1', delay=80)
    nor[CHANNEL + 8:CHANNEL + 10] = bytes((mode, preset))
    nor[0x13019] = roger
    nor[0x13002] = 1
    struct.pack_into('<8I', nor, 0x1e0a8, *PRESETS)
    return nor


def reference(raw, nor, rounds=1):
    stock = TimedStock(raw, nor)
    sequence, packets = [], []
    def capture(uc, address, *_):
        if address == 0x08005280:
            assert uc.reg_read(R[0]) == 0
            sequence.append('BOT' if uc.reg_read(UC_ARM_REG_LR) == 0x08011b5f else 'EOT')
        elif address == 0x0800542c:
            ptr, size = (uc.reg_read(reg) for reg in R[:2])
            packets.append({'frame': bytes(uc.mem_read(ptr, size)), 'at': stock.ms})
        elif address == 0x0800551c:
            packets[-1]['hz'] = (stock.radio[0x38] | stock.radio[0x39] << 16) * 10
            # 在原机的等待点模拟 IRQ 完成；另从实际 TIM16 ISR 回放同一捕获帧的每个音。
            uc.mem_write(0x2000032e, bytes(1))
        elif address == 0x08011b7c:
            sequence.append('voice')
        elif address == 0x08012168:
            sequence.append('tail')
        else:
            sequence.append('RX')
    for address in (0x08005280, 0x0800542c, 0x0800551c, 0x08011b7c, 0x08012168, 0x08012176):
        stock.uc.hook_add(UC_HOOK_CODE, capture, begin=address, end=address)
    for _ in range(rounds):
        stock.ms = 0
        assert stock.press()
        stock.ms = 0
        stock.release()
    return sequence, packets


def press(d, now=100):
    d.ptt(True, 0, now - 40)
    d.ptt(True, 4, now)


def tail(d, now, duration):
    d.ptt(False, 0, now)
    for offset in range(1, duration + 1):
        if d.read32(TIM16):
            raise AssertionError(('early EOT', offset - 1, duration))
        d.call('panel_poll', now + offset)


def quiet(d):
    assert not d.read32(TIM16) and not d.rf_register[0x33] & 32, (d.freq, d.notice())


def packet(d):
    assert d.read32(TIM16) and d.rf_register[0x33] & 32
    mod = d.read32(d.symbol['owner'])
    frame = bytes(d.uc.mem_read(d.read32(mod), d.uc.mem_read(mod + 4, 1)[0]))
    tones = []
    for _ in range(3500):
        d.rf_writes.clear()
        d.write32(TIM16 + 16, 1)
        d.call('TIM16_IRQHandler')
        tones.append(next((v for reg, v in d.rf_writes if reg == 0x71 and v), d.rf_register[0x71]))
        if not d.read32(TIM16):
            return frame, tones
    raise AssertionError('TIM16 did not terminate')


def keypad(elf):
    d = Radio(elf, settings(1), initial_release=False)
    class Matrix:
        raw, rows, write32 = NONE, set(), d.write32
    m = Matrix()
    sampling = False
    def read(*args):
        if sampling:
            FirmwareKeys.columns(m, *args)
    for port in (0x50000000, 0x50000400, 0x50000800):
        d.uc.hook_add(UC_HOOK_MEM_READ, read, begin=port + 16, end=port + 16)
    if not d.call('keypad_init'):
        return 'physical keypad disabled'
    now = 0
    events = []
    for held, ticks in ((True,8),(False,5),(True,3),(False,5),(True,8),(False,4)):
        m.ptt = held
        for _ in range(ticks):
            sampling = True
            assert d.call('keypad_poll', now, BUFFER)
            sampling = False
            key, _, _, flags, ptt, _ = d.uc.mem_read(BUFFER,6)
            assert key == NONE and bool(ptt) == held
            was = bool(d.read32(TIM16))
            d.call('panel_ptt_input', ptt, flags, now)
            d.call('panel_poll', now)
            if bool(d.read32(TIM16)) != was:
                events.append((now, not was))
            now += 10
    assert events == [(250,True),(290,False)], events
    quiet(d)
    return dict(boot_held_ticks=8, bounce_ticks=3, first_beacon_at_ms=250, release_abort_ms=290)


def voice_ids(raw, elf):
    results = {}
    for mode in (1,2):
        nor = settings(mode)
        nor[CHANNEL+20] = mode
        nor[0x13088:0x13098] = b'12' + bytes(14)
        nor[0x130a8:0x130b8] = b'21' + bytes(14)
        _, frames = reference(raw, nor)
        assert len(frames) == 1
        d = Radio(elf,nor)
        press(d)
        if mode == 1:
            assert not d.call('tx_id_active')
            assert packet(d)[0] == frames[0]['frame']
            d.call('panel_poll',800)
            assert d.call('tx_id_active')
            for t in range(801,2000):
                d.call('panel_poll',t)
            assert not d.call('tx_id_active') and d.on()
            tail(d,2000,350)
            results['start'] = 'beacon, DTMF 12, voice, tail'
        else:
            assert d.on() and not d.call('tx_id_active')
            d.ptt(False, 0, 2000)
            assert d.call('tx_id_active')
            for t in range(2001,5000):
                d.call('panel_poll',t)
                if d.read32(TIM16):
                    break
            assert not d.call('tx_id_active') and t > 2350 and packet(d)[0] == frames[0]['frame']
            d.call('panel_poll',5000)
            results['end'] = dict(order='voice, DTMF 21, tail, beacon', released_to_packet_ms=t-2000)
        quiet(d)
    return results


def normal(raw, elf):
    results = {}
    for mode, preset, roger in ((0,0,0),(1,0,0),(1,5,0),(2,0,0),(2,5,1),(2,1,2),(255,0,0)):
        nor = settings(mode, preset, roger)
        events, stock = reference(raw, nor)
        expected = (['BOT'] if mode == 1 else []) + ['voice','tail','RX'] + (['EOT'] if mode == 2 else [])
        assert events == expected and len(stock) == int(mode in (1,2)), (mode, events, stock)
        d = Radio(elf, nor)
        d.paint_stack()
        press(d)
        duration = 350 + (210 if roger == 1 else 200 if roger == 2 else 0)
        def compare_packet():
            assert d.freq == (PRESETS[preset-1] * 10 if preset else VOICE_HZ)
            assert stock[0]['hz'] == (PRESETS[preset] * 10 if preset else VOICE_HZ)
            frame, tones = packet(d)
            assert stock[0]['frame'] == frame and tones == Official(raw, nor).air(frame, 80)
            return dict(frame_sha256=hashlib.sha256(frame).hexdigest(), bytes=len(frame), tim16_bits=len(tones),
                        stock_hz=stock[0]['hz'], v7_hz=d.freq)
        row = dict(original_order=events, voice_tail_ms=duration)
        if mode == 1:
            row.update(compare_packet())
            d.call('panel_poll', 800)
        assert d.on() and d.freq == VOICE_HZ
        d.ptt(True, 4, 900)
        assert d.on() and not d.read32(TIM16)
        tail(d, 1200, duration)
        if mode == 2:
            # 原厂两个 0 ms 延时入口在模型中仍按实参推进。不同硬件切换的额外固定延时不计为尾消。
            assert stock[0]['at'] >= duration
            row.update(compare_packet())
            d.call('panel_poll', 2500)
        quiet(d)
        d.call('panel_poll', 3000)
        quiet(d)
        row['entry_stack_bytes'] = d.stack_watermark()
        results[f'{mode}-preset{preset}-roger{roger}'] = row
    return results


def guards(raw, elf):
    results = {}
    for reason in ('boot_cable','cps','menu','no_debounce','voice_lock','busy','bad_calibration','low','high',
                   'invalid_slot','empty_slot','outside_band','early_pin','invalid_voice_id'):
        nor = settings(1, 5)
        if reason == 'voice_lock':
            nor[0x1c018 + 5] = 0
        if reason == 'bad_calibration':
            nor[0x200f8:0x20102] = bytes(10)
        if reason == 'busy':
            nor[CHANNEL + 17] = 1
        if reason in ('empty_slot','outside_band'):
            struct.pack_into('<I', nor, 0x1e0b8, 0 if reason == 'empty_slot' else 44900000)
        if reason == 'invalid_slot':
            nor[CHANNEL + 9] = 9
        if reason == 'invalid_voice_id':
            nor[CHANNEL + 20] = 1
            nor[0x13088:0x13098] = b'X' * 16
        readings = (1300 if reason == 'low' else 2700 if reason == 'high' else 2100,) * 4
        d = Radio(elf, nor, readings, initial_release=reason != 'boot_cable')
        if reason == 'invalid_voice_id':
            d.failed_address = 0x13088
        if reason in ('cps','menu'):
            d.call('panel_key', 17, 20)
            if reason == 'cps':
                d.call('panel_key', 13, 30)
        if reason == 'busy':
            d.event = 4
        if reason == 'early_pin':
            d.early_release = d.pin_reads + 2
        d.rf_writes.clear()
        if reason == 'no_debounce':
            d.ptt(True, 0, 40)
        else:
            press(d)
        d.call('panel_poll', 110)
        assert not d.read32(TIM16), (reason, d.freq, d.notice())
        quiet(d)
        assert not any(reg == 0x33 and value & 32 for reg, value in d.rf_writes), reason
        results[reason] = d.notice() or 'RX'

    for mode in (1,2):
        nor = settings(mode)
        nor[0x1e003] = 4
        seq, frames = reference(raw, nor, rounds=2)
        assert len(frames) == 1 and seq.count('BOT' if mode == 1 else 'EOT') == 2
        d = Radio(elf, nor)
        for i, t in enumerate((100, 2200, 5100)):
            eligible = i != 1
            press(d, t)
            if mode == 1 and eligible:
                packet(d)
                d.call('panel_poll', t + 600)
            assert d.on() and not d.read32(TIM16)
            tail(d, t + 700, 350)
            if mode == 2 and eligible:
                packet(d)
                d.call('panel_poll', t + 1700)
            quiet(d)
        results[f'guard_{mode}'] = '1st and 3rd frame only'
        nor = settings(mode)
        nor[0x1e005] = 2
        assert not reference(raw, nor)[1]
        d = Radio(elf, nor)
        press(d)
        assert d.on()
        tail(d, 900, 350)
        quiet(d)
        results[f'no_position_{mode}'] = 'voice only'
    return results


def aborts(elf):
    results = {}
    for name in ('bot_release','bot_exit','bot_timer','bot_resume_pin','bot_resume_low','voice_tot_after_bot',
                 'eot_tail_press','eot_tail_key','eot_tail_overrun','eot_tail_low','eot_tail_busy','eot_bad_preset',
                 'eot_tot','eot_timer','eot_rekey','eot_released_with_pending_bot_id'):
        bot = name.startswith('bot') or name == 'voice_tot_after_bot'
        nor = settings(1 if bot else 2, 5, int(name == 'eot_tail_overrun'))
        if name == 'eot_tail_busy':
            nor[CHANNEL + 17] = 1
        if name == 'eot_bad_preset':
            struct.pack_into('<I', nor, 0x1e0b8, 44900000)
        if name == 'eot_released_with_pending_bot_id':
            nor[CHANNEL + 20] = 1
            nor[0x13088:0x13098] = b'12' + bytes(14)
        d = Radio(elf, nor)
        press(d)
        if bot:
            assert d.read32(TIM16)
            if name == 'bot_release':
                d.ptt(False, 0, 340)
            elif name == 'bot_exit':
                d.call('panel_key', 18, 350)
                d.ptt(True, 4, 500)
            elif name == 'bot_timer':
                d.call('panel_poll', 8100)
            else:
                packet(d)
                if name == 'bot_resume_pin':
                    d.write32(0x50000810, 1 << 13)
                if name == 'bot_resume_low':
                    d.voltages = [100]*4
                d.call('panel_poll', 800)
                if name == 'voice_tot_after_bot':
                    assert d.on()
                    d.call('panel_poll', 59999)
                    assert d.on()
                    d.call('panel_poll', 60000)
        else:
            assert d.rf_register[0x33] & 32 and not d.read32(TIM16), (name,d.notice())
            released = 59640 if name == 'eot_tot' else 1500
            d.ptt(False, 0, released)
            if name == 'eot_tail_press':
                d.ptt(True, 0, 1550)
                d.ptt(True, 4, 1560)
            elif name == 'eot_tail_key':
                assert d.call('panel_cancel_tone_key', 2, 1)
            elif name == 'eot_tail_overrun':
                d.call('panel_poll', 2200)
            else:
                if name == 'eot_tail_low':
                    d.voltages = [100]*4
                if name == 'eot_tail_busy':
                    # 半双工 TX 期间收不到载波；在机身切回 RX 后的首次静噪轮询注入 BK 中断。
                    address = d.symbol['bk4829_squelch_poll'] & ~1
                    d.uc.hook_add(UC_HOOK_CODE, lambda *_: setattr(d, 'event', 4), begin=address, end=address)
                d.call('panel_poll', released + 350)
                if name in ('eot_tot','eot_timer','eot_rekey'):
                    assert d.read32(TIM16)
                    if name == 'eot_tot':
                        d.call('panel_poll', 60000)
                    elif name == 'eot_timer':
                        d.call('panel_poll', released + 8350)
                    else:
                        d.ptt(True, 0, 1880)
                        d.ptt(True, 4, 1920)
        assert not d.read32(TIM16), name
        quiet(d)
        d.call('panel_poll', 70000)
        quiet(d)
        results[name] = d.notice() or 'RX'
    return results


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('stock', type=Path)
    parser.add_argument('elf', type=Path)
    args = parser.parse_args()
    raw = unpack_firmware(args.stock.read_bytes()).raw
    assert hashlib.sha256(raw).hexdigest() == STOCK_HASH
    print(json.dumps(dict(stock_sha256=STOCK_HASH, physical_transmission=False,
                          keypad=keypad(args.elf), ptt_id=voice_ids(raw,args.elf),
                          ptt_sequences=normal(raw,args.elf), preflight=guards(raw,args.elf),
                          cancellations=aborts(args.elf)), indent=2))


if __name__ == '__main__':
    main()
