#!/usr/bin/env python3
"""逐个 10 ms 节拍对照原厂省电和 v7 主屏。模拟输入是 BK 寄存器锁存，无射频发射。"""
import argparse
import hashlib
import json
import struct
from pathlib import Path

from unicorn import UC_HOOK_CODE, UC_HOOK_MEM_WRITE
from unicorn.arm_const import UC_ARM_REG_R0, UC_ARM_REG_R4, UC_ARM_REG_R5, UC_ARM_REG_R6, UC_ARM_REG_R7

from compare_stock import STOCK_HASH
from fwtool import unpack_firmware
from replay_arm import FRAME
from replay_channel_scan import StockScan, image as scan_image
from replay_watch import FactoryWatch, RadioPanel, fixture

STATE_REGS = [(UC_ARM_REG_R4, 0), (UC_ARM_REG_R5, 0x200000b8),
              (UC_ARM_REG_R6, 0x200023d8), (UC_ARM_REG_R7, 0x20000086)]


def codeplug(ratio, dual, tone=False, weather=False, vox=False):
    nor = fixture()
    nor[0x13000], nor[0x1300b], nor[0x1300c], nor[0x13003] = 0, ratio, dual, weather
    nor[0x13005] = int(vox)
    nor[0x20000:0x200a8] = bytes([8, 3]) * 84
    struct.pack_into('<HH', nor, 0x15000, 1006 if weather else 0, 15)
    if tone:
        for i in (0,15):
            nor[64*i + 10] = 1
            struct.pack_into('<I', nor, 64*i + 40, 1000)
    return nor


class Factory(FactoryWatch):
    def __init__(self, raw, nor):
        super().__init__(raw, nor)
        # 退出省电触发顶栏重绘；模型未提供 LCD DMA 缓冲，只替换画图出口。
        self.uc.hook_add(UC_HOOK_CODE, self.draw, begin=0x08017218, end=0x08017218)

    def tick(self, event):
        self.poll(event)
        self.run(0x0800d5e8, 0x0800d6de, STATE_REGS)

    def icon(self):
        # 真正执行省电图标分支以及六列拷贝，LCD 上传止于 0x08017432。
        dest = 0x20003900
        self.uc.mem_write(dest, bytes(6))
        self.uc.mem_write(0x2000000c, struct.pack('<I',dest))
        self.run(0x0801741e, 0x08017432, [(UC_ARM_REG_R4,0x2000000c)])
        return bytes(self.uc.mem_read(dest,6))

    def key_activity(self):
        # 原厂矩阵派发通用前置部分结束在 0x080083FC，尚未执行按键各自功能。
        self.run(0x080083d0, 0x080083fc, [(UC_ARM_REG_R0, 18)])


def status(regs, gate):
    return (regs[0x37], regs[0x30], regs[0x33] & 0x7c,
            10 * (regs[0x38] | regs[0x39] << 16), gate)


def trace(raw, elf, ratio, dual, ticks, events=None, key=0, tone=False, weather=False, vox=False, menu=False):
    nor = codeplug(ratio, dual, tone, weather, vox)
    orig = Factory(raw, nor)
    radio = RadioPanel(elf, nor)
    if vox:
        radio.call('side_keys_init')
    if menu:
        orig.uc.mem_write(0x20000198, bytes([2]))
        radio.call('panel_key', 17, 0)
    clock_writes = []
    for device in (orig,radio):
        for low,high in ((0x40021000,0x4002100b),(0x40007000,0x4000700f),(0xe000ed10,0xe000ed13)):
            device.uc.hook_add(UC_HOOK_MEM_WRITE, lambda u,t,a,n,v,c: clock_writes.append((a,v)),begin=low,end=high)
    assert bytes(radio.uc.mem_read(radio.symbol['hal_idle'] & ~1,6)) == bytes.fromhex('bf f3 4f 8f 30 bf')
    edges = []
    digest = hashlib.sha256()
    alarm_seen = False
    asleep_ticks = awake_ticks = 0
    previous = None
    for tick in range(1, ticks + 1):
        factory_count, v7_count = len(orig.writes), len(radio.rf_writes)
        if tick == key:
            orig.key_activity()
            radio.call('panel_wake_rx', 10*tick - 10)
        event = (events or {}).get(tick, 0)
        # 模拟 BK 断电期间没有静噪中断，持续来波可在开机后的窗口重新被采样。
        if orig.radio[0x37] == 0x1d00:
            event = 0
        orig.tick(event)
        radio.event = event
        radio.call('panel_poll', 10*tick)
        a = status(orig.radio, orig.gate)
        b = status(radio.rf_register, bool(radio.call('bk4829_receiving')))
        assert a == b, (tick, ratio, dual, a, b, edges[-4:])
        digest.update(struct.pack('<HHHI?', *a))
        if previous and a[0] != previous[0]:
            for writes in (orig.writes[factory_count:],radio.rf_writes[v7_count:]):
                core = [(r,v & 64 if r == 0x33 else v) for r,v in writes if r in (0x30,0x31,0x33,0x37)]
                if a[0] == 0x1d00:
                    assert [r for r,v in core[-4:]] == [0x31,0x30,0x37,0x33]
                    assert not core[-4][1] & 4 and core[-3:] == [(0x30,0),(0x37,0x1d00),(0x33,0)]
                else:
                    assert [(0x33,64),(0x37,0x9f1f),(0x30,0),(0x30,0xbff1)] == core[:4]
        if not menu and tick in (999,1000,1010,1022,1040,1050,1062):
            radio.call('panel_draw', FRAME, tick * 10)
            pixels = bytes(radio.uc.mem_read(FRAME,6))
            icon = orig.icon()
            if any(icon):
                assert pixels == icon
            else:
                assert pixels != bytes.fromhex('26 49 49 49 49 32')
        if tick >= 1000:
            if a[0] == 0x1d00:
                asleep_ticks += 1
            else:
                awake_ticks += 1
            # 连续守候中每次换台均已比较，记录省电窗口中的换侧和音频/电源转换。
            saver_active = orig.uc.mem_read(0x20000086, 1)[0] == 2
            if tick == 1000 or a[0] != previous[0] or a[4] != previous[4] or event or tick == key or (saver_active and a[3] != previous[3]):
                edges.append([tick * 10, 'sleep' if a[0] == 0x1d00 else 'receive', a[3], a[4]])
        alarm_seen |= a[4]
        previous = a
    assert not clock_writes, clock_writes
    for writes in (radio.rf_writes, orig.writes):
        assert all(not v & 32 for r, v in writes if r == 0x33)
        assert all(v in (0, 0xbff1) for r, v in writes if r == 0x30)
        assert all(v in (0, 0x22) for r, v in writes if r == 0x36)
    return {'ticks': ticks, 'state_sha256': digest.hexdigest(), 'wake_ticks_from_10s': awake_ticks,
            'sleep_ticks_from_10s': asleep_ticks, 'heard': alarm_seen, 'edges': edges}


def scan_exclusion(raw, elf):
    nor = scan_image(3, [3,10], [1,3,4,10,22], 1)
    nor[0x1300b] = 4
    stock, radio = StockScan(raw,nor), RadioPanel(elf,nor)
    stock.key(14,1)
    radio.call('panel_key_long',14,0)
    frequencies = set()
    for t in range(1,1201):
        stock.tick(0)
        stock.run(0x0800d5e8,0x0800d6de,STATE_REGS)
        radio.call('panel_poll', t*10)
        assert stock.sample()[3] and radio.uc.mem_read(radio.symbol['scan_state'],1)[0]
        assert stock.radio[0x37] == radio.rf_register[0x37] == 0x9f1f
        assert stock.result()[0] == radio.freq
        frequencies.add(radio.freq)
    assert len(frequencies) > 2
    assert all(not v & 32 for r,v in radio.rf_writes + stock.writes if r == 0x33)
    return {'ticks':1200, 'tuned_hz':sorted(frequencies), 'sleep_ticks_from_10s':0}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('stock', type=Path)
    parser.add_argument('elf', type=Path)
    args = parser.parse_args()
    raw = unpack_firmware(args.stock.read_bytes()).raw
    assert hashlib.sha256(raw).hexdigest() == STOCK_HASH
    cases = {}
    for ratio in (0, 1, 2, 3, 4, 255):
        effective = min(ratio, 4)
        for dual in (0,1):
            slots = 1 + dual
            ticks = 999 + (slots + effective) * 30
            entry = trace(raw, args.elf, ratio, dual, ticks)
            expected = (effective * 30, slots * 30) if ratio else (0, ticks-999)
            assert (entry['sleep_ticks_from_10s'], entry['wake_ticks_from_10s']) == expected
            cases[f'ratio_{ratio}_dual_{dual}'] = entry
    for name, dual, tone, events, expected in [
            ('voice_single',0,False,{1022:4,1050:8},True),
            ('voice_dual',1,False,{1022:4,1050:8},True),
            ('ctcss_carrier',0,True,{1022:4,1050:8},False),
            ('ctcss_call',1,True,{1022:4,1026:64,1050:8},True),
            ('short_during_sleep',0,False,{1005:4,1008:8},False)]:
        case = trace(raw, args.elf, 2, dual, 2060, events, tone=tone)
        assert case['heard'] == expected
        if 'during_sleep' not in name:
            assert [e[0] for e in case['edges'] if e[1] == 'sleep'] == [10000,20500]
        cases[name] = case
    key = trace(raw, args.elf, 4, 0, 2006, key=1006)
    assert [e[0] for e in key['edges'] if e[1] == 'sleep'] == [10000,20050]
    cases['key_interrupt'] = key
    if 'channels_weather' in RadioPanel(args.elf, codeplug(0,0)).symbol:
        wx = trace(raw, args.elf, 4, 0, 1200, weather=True)
        assert not wx['sleep_ticks_from_10s']
        cases['weather_search'] = wx
    menus = trace(raw, args.elf, 4, 0, 1200, menu=True)
    assert not menus['sleep_ticks_from_10s']
    cases['menu_blocks_sleep'] = menus
    speech = trace(raw, args.elf, 2, 0, 1070, {1022:16,1024:32}, vox=True)
    assert [e[0] for e in speech['edges'] if e[1] == 'sleep'] == [10000,10620]
    cases['short_vox_window'] = speech
    cases['memory_scan'] = scan_exclusion(raw,args.elf)
    print(json.dumps({'stock_sha256': STOCK_HASH, 'physical_current_measured': False,
                      'power_amplifier_enabled': False, 'cases': cases}, indent=2))


if __name__ == '__main__':
    main()
