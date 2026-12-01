#!/usr/bin/env python3
"""离线回放原厂周期节拍、机身自动信标、附件占用与正常开机画面。"""
import argparse
import hashlib
import json
from pathlib import Path
import struct
from unicorn import UC_HOOK_CODE
from unicorn.arm_const import UC_ARM_REG_LR, UC_ARM_REG_PC, UC_ARM_REG_R4

from compare_stock import STOCK_HASH
from fwtool import unpack_firmware
from replay_aprs import Official, R, sample_nor
from replay_arm import RETURN
from replay_voice_tx import DeviceTx


def config(interval=2, gap=0):
    nor = sample_nor(b'WIDE1-1', delay=80)
    struct.pack_into('<H', nor, 0x1e022, interval)
    nor[0x1e003] = gap
    return nor


def tick(d, t):
    d.call('panel_poll', t)
    d.call('panel_aprs_schedule_poll', t)
    return bool(d.read32(0x40014400))


def complete(d):
    for bit in range(3000):
        d.write32(0x40014410, 1)
        d.call('TIM16_IRQHandler')
        if not d.read32(0x40014400):
            return bit + 1
    raise AssertionError('APRS TIM16')


def original(raw, elf):
    count = 0
    for seconds in (0, 1, 2, 9, 7200, 7201, 65535):
        nor = config(seconds)
        stock, dev = Official(raw, nor), DeviceTx(elf, nor)
        factory_period, = struct.unpack('<H', stock.uc.mem_read(0x20000036, 2))
        assert factory_period == (seconds * 2 if seconds <= 7200 else 0)
        if factory_period:
            # 长间隔只需要最后1秒；在原厂实际10ms SysTick里检验50拍减一次。
            if seconds > 9:
                stock.uc.mem_write(0x20000036, struct.pack('<H', 2))
            ticks = min(seconds, 9) * 100 if seconds <= 9 else 100
            for _ in range(ticks - 1):
                stock.execute(0x0801c15c)
                assert not stock.uc.mem_read(0x2000001f, 1)[0]
            stock.execute(0x0801c15c)
            assert stock.uc.mem_read(0x2000001f, 1)[0]
            assert not tick(dev, seconds * 1000 - 1)
            assert tick(dev, seconds * 1000)
            assert dev.call('receiver_current') == 0
            # 从原厂定时业务取相同的固定位置线帧，真正的 v7 TIM16 完成后回主屏。
            sent = []
            def frame(uc, *_):
                ptr, n = uc.reg_read(R[0]), uc.reg_read(R[1])
                sent.append(bytes(uc.mem_read(ptr, n)))
                uc.reg_write(UC_ARM_REG_PC, uc.reg_read(UC_ARM_REG_LR))
            stock.uc.hook_add(UC_HOOK_CODE, frame, begin=0x800542c, end=0x800542c)
            stock.execute(0x08005280, 0)
            ptr = dev.read32(dev.symbol['owner'])
            data = dev.read32(ptr)
            size = dev.uc.mem_read(ptr+4, 1)[0]
            assert sent == [bytes(dev.uc.mem_read(data, size))]
            assert complete(dev) > 100
            assert not tick(dev, seconds * 1000 + 200)
            assert not dev.rf_register[0x33] & 32 and dev.freq == 435550000
        else:
            assert not tick(dev, 7200000) and not dev.rf_register[0x33] & 32
        count += 1
    return count


def gates(elf):
    cases = {}
    for reason in ('boot_cable', 'cps_cable', 'menu', 'factory_menu', 'scan', 'carrier', 'low_battery', 'calibration',
                   'no_band', 'bad_source', 'bad_direction', 'invalid_gap', 'no_fix', 'no_companion', 'clock'):
        nor = config()
        if reason == 'no_band':
            nor[0x1c018+5] = 0
        if reason == 'calibration':
            nor[0x20118:0x20124] = b'\xff'*12
        if reason in ('bad_source', 'no_fix', 'no_companion'):
            nor[0x1e005] = {'bad_source': 255, 'no_fix': 0, 'no_companion': 2}[reason]
        if reason == 'bad_direction':
            nor[0x1e020] = 0xff
        if reason == 'invalid_gap':
            nor[0x1e003] = 61
        d = DeviceTx(elf, nor, readings=(100,) * 4 if reason == 'low_battery' else (2100,) * 4,
                     initial_release=reason != 'boot_cable')
        if reason == 'clock':
            d.uc.mem_write(d.symbol['clock_known'], b'\0')
        if reason in ('cps_cable', 'factory_menu', 'menu'):
            d.call('panel_key', 17, 100)
            if reason == 'cps_cable':
                d.call('panel_key', 13, 110)
                assert d.call('receiver_current') == 7
            if reason == 'factory_menu':
                d.call('panel_key_long', 17, 110)
        if reason == 'scan':
            d.call('panel_key_long', 14, 100)
        if reason == 'carrier':
            d.event = 4
        if reason in ('boot_cable', 'cps_cable'):
            d.ptt(True, 0, 150)
            d.ptt(True, 4, 200)
        assert not tick(d, 3000) and not d.rf_register[0x33] & 32, reason
        assert not tick(d, 63000) and not d.rf_register[0x33] & 32, reason
        cases[reason] = 'RX'
    d = DeviceTx(elf, config(1, 4))
    assert tick(d, 1000)
    complete(d)
    for t in (1650, 2000, 3000, 4999):
        assert not tick(d, t)
    assert tick(d, 5000)
    # 同一次附件闭合抢占数据发射，不能自动切换到语音，也不再排队占台。
    d.ptt(True, 0, 5100)
    d.ptt(True, 4, 5200)
    assert not tick(d, 9000) and not d.rf_register[0x33] & 32
    assert d.call('receiver_current') == 0 and d.freq == 435550000
    cases['minimum_gap_and_cable_abort'] = '4000ms, restored RX'
    return cases


def splash(elf):
    nor = config(1)
    d = DeviceTx(elf, nor, initial_release=False)
    d.write32(0x50000810, 1 << 13)  # 附件口实际处于松开电平，与矩阵采样一致。
    now, first = [0], []
    def hook(name, callback):
        addr = d.symbol[name] & ~1
        d.uc.hook_add(UC_HOOK_CODE, callback, begin=addr, end=addr)
    def result(uc, *_):
        uc.reg_write(R[0], 1)
        uc.reg_write(UC_ARM_REG_PC, uc.reg_read(UC_ARM_REG_LR))
    for name in ('spi_nor_init','spi_nor_read_jedec','display_init','display_present','display_set_backlight',
                 'keypad_init','startup_screen_draw'):
        hook(name, result)
    def keys(uc, *_):
        uc.mem_write(uc.reg_read(R[1]), bytes((255, 255, 255, 0, 0, 0)))
        result(uc)
    def idle(uc, *_):
        if d.read32(0x40014400):
            first.append(now[0])
            uc.reg_write(UC_ARM_REG_PC, RETURN)
            return
        now[0] += 100
        assert now[0] <= 3000
        d.write32(d.symbol['milliseconds'], now[0])
        uc.reg_write(UC_ARM_REG_PC, uc.reg_read(UC_ARM_REG_LR))
    hook('keypad_poll', keys)
    hook('hal_idle', idle)
    d.call('main')
    assert first == [2500], first
    return first[0]


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('stock', type=Path)
    p.add_argument('elf', type=Path)
    a = p.parse_args()
    raw = unpack_firmware(a.stock.read_bytes()).raw
    assert hashlib.sha256(raw).hexdigest() == STOCK_HASH
    print(json.dumps({'stock_interval_cases': original(raw, a.elf), 'gate_cases': gates(a.elf),
                      'first_eligible_after_splash_ms': splash(a.elf), 'physical_transmission': False}, indent=2))


if __name__ == '__main__':
    main()
