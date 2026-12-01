#!/usr/bin/env python3
"""对照中文原厂与 v7 的背光设置、按键及半秒倒计时，观测三路 PWM。"""

import argparse
import hashlib
import json
from pathlib import Path
import struct

from unicorn import UC_HOOK_CODE, UC_HOOK_MEM_READ, UC_HOOK_MEM_WRITE
from unicorn.arm_const import (UC_ARM_REG_LR, UC_ARM_REG_PC, UC_ARM_REG_R0, UC_ARM_REG_R1,
                               UC_ARM_REG_R2, UC_ARM_REG_R4, UC_ARM_REG_R5, UC_ARM_REG_R6,
                               UC_ARM_REG_R7, UC_ARM_REG_SP)

from compare_stock import STOCK_HASH, Stock
from fwtool import unpack_firmware
from replay_arm import Lab
from replay_alarm import setup as alarm_device
from replay_voice_tx import DeviceTx, codeplug

COMPARE = (0x40012c3c, 0x40000034, 0x40000438)
MODE, RGB, BUSINESS = 0x1300d, 0x13024, 0x13021


def pwm(uc):
    return [struct.unpack("<I", uc.mem_read(addr, 4))[0] for addr in COMPARE]


class StockLamp(Stock):
    def __init__(self, raw, colors, mode, business=0):
        super().__init__(raw)
        self.uc.mem_map(0x40000000, 0x20000)
        self.uc.mem_map(0x50000000, 0x1000)  # 原厂开关还写 GPIOA 的引脚锁存器
        self.uc.mem_map(0xe000e000, 0x1000)
        self.settings = bytearray(0x128)
        self.settings[MODE - 0x13000] = mode
        self.settings[BUSINESS - 0x13000] = business
        self.settings[RGB - 0x13000:RGB - 0x13000 + 3] = bytes(colors)
        self.run(0x0800f7f2, 0x0800f9dc, ((UC_ARM_REG_R4, 0x20001000), (UC_ARM_REG_R5, 0),
                                          (UC_ARM_REG_R6, 1), (UC_ARM_REG_R7, 0x20000800)))
        self.run(0x0800e044, 0x0800e04a)  # 正常开机请求点亮

    def read_settings(self, uc, _addr, _size, _user):
        base, dest, count = (uc.reg_read(r) for r in (UC_ARM_REG_R0, UC_ARM_REG_R1, UC_ARM_REG_R2))
        assert (base, count) == (0x13000, len(self.settings))
        uc.mem_write(dest, bytes(self.settings))
        uc.reg_write(UC_ARM_REG_PC, uc.reg_read(UC_ARM_REG_LR))

    def key(self, key, press):
        # 从原厂事件分发入口运行；与背光无关的后续菜单和 PTT 动作在分支后截断。
        self.uc.mem_write(0x20000184, struct.pack('<I', 0x20001800))
        self.run(0x080083d0, 0x0800841c if press else 0x08008442,
                 ((UC_ARM_REG_R0, key), (UC_ARM_REG_R1, int(press)), (UC_ARM_REG_R2, 0)))

    def half_second(self):
        self.run(0x0800cf32, 0x0800cf50)

    def check_scheduler(self):
        self.uc.mem_write(0x20000000, struct.pack('<I', 48000000))
        self.run(0x0801ac0c)
        reload, = struct.unpack('<I', self.uc.mem_read(0xe000e014, 4))
        assert reload == 479999 and self.uc.mem_read(0xe000e010, 1) == b'\x07'
        for tick in range(1, 102):
            self.run(0x0801c15c, 0x0801c19c)
            pending = self.uc.mem_read(0x20000015, 1)[0]
            assert pending == (tick % 50 == 0)
            self.uc.mem_write(0x20000015, b'\0')
        return {"clock_hz": 48000000, "systick_reload": reload, "ticks_per_service": 50}


class BacklightModel(Lab):
    def __init__(self, elf, colors, mode, business=0):
        super().__init__(elf)
        self.values = {MODE: bytes([mode]) if mode is not None else None,
                       RGB: bytes(colors) if colors is not None else None, BUSINESS: bytes([business])}

    def read_nor(self, uc, _addr, _size, _user):
        addr, dest, size = (uc.reg_read(r) for r in (UC_ARM_REG_R0, UC_ARM_REG_R1, UC_ARM_REG_R2))
        assert (addr, size) in ((RGB, 3), (MODE, 1), (BUSINESS,1), (0x13004, 1), (0x13016, 1)), (addr, size)
        value = self.values.get(addr, b'\0')
        if value is not None:
            uc.mem_write(dest, value)
        uc.reg_write(UC_ARM_REG_R0, int(value is not None))
        self.nor_reads.append(addr)
        self.skip_delay(uc, 0, 0, None)

    def boot_to_keypad(self):
        # 运行 main、LCD 初始化和亮度设置。SPI 每写完一字节即收到回读。
        spi_status, spi_data = 0x40013008, 0x4001300c
        self.write32(spi_status, 2)
        for event, status in ((UC_HOOK_MEM_WRITE, 3), (UC_HOOK_MEM_READ, 2)):
            self.uc.hook_add(event, lambda *args, s=status: self.write32(spi_status, s),
                             begin=spi_data, end=spi_data)
        for name in ('bk4829_probe', 'spi_nor_init', 'spi_nor_read_jedec', 'hal_delay_ms'):
            addr = self.symbol[name] & ~1
            self.uc.hook_add(UC_HOOK_CODE, self.skip_delay, begin=addr, end=addr)
        stop = self.symbol['keypad_init'] & ~1
        self.uc.reg_write(UC_ARM_REG_SP, 0x20004000)
        self.uc.emu_start(self.symbol['main'] | 1, stop, count=1000000)
        assert self.uc.reg_read(UC_ARM_REG_PC) == stop and self.nor_reads == [BUSINESS,MODE, RGB]
        return pwm(self.uc)

    def main_loop(self, schedule, new_settings=None, activity=None):
        # 从同一个 main 继续执行，注入已去抖输入，在每次 WFI 边界记录 PWM。
        frames = []
        samples = iter(schedule)
        now, key, event = 0, 255, 0

        def keypad(uc, _addr, _size, _user):
            ptt = event == 4
            uc.mem_write(uc.reg_read(UC_ARM_REG_R1), bytes([key, key, 255, event, ptt, ptt]))
            uc.reg_write(UC_ARM_REG_R0, 1)
            self.skip_delay(uc, 0, 0, None)

        def idle(uc, _addr, _size, _user):
            nonlocal now, key, event
            frames.append(pwm(uc))
            try:
                now, key, event = next(samples)
            except StopIteration:
                uc.emu_stop()
                return
            self.write32(self.symbol['milliseconds'], now & 0xffffffff)
            self.skip_delay(uc, 0, 0, None)

        def stub(uc, addr, size, user):
            uc.reg_write(UC_ARM_REG_R0, int(addr == (self.symbol['keypad_init'] & ~1)))
            self.skip_delay(uc, addr, size, user)

        def state(uc,*unused):
            uc.reg_write(UC_ARM_REG_R0,activity.get(now,0) if activity else 0)
            self.skip_delay(uc,0,0,None)

        def reload_settings(uc, addr, size, user):
            changed = new_settings is not None and now in new_settings
            if changed:
                mode, colors = new_settings.pop(now)
                self.values.update({MODE: bytes([mode]), RGB: bytes(colors)})
            uc.reg_write(UC_ARM_REG_R0, int(changed))
            self.skip_delay(uc, addr, size, user)

        for name, callback in [('keypad_poll', keypad), ('hal_idle', idle), ('panel_radio_activity',state),
                               ('panel_take_display_change', reload_settings)] + [
            (name, stub) for name in ('keypad_init', 'panel_init', 'settings_recover_committed', 'startup_screen_draw', 'side_keys_init', 'panel_key', 'panel_ptt_input',
                                      'panel_poll', 'panel_redraw', 'panel_battery_available')]:
            address = self.symbol[name] & ~1
            self.uc.hook_add(UC_HOOK_CODE, callback, begin=address, end=address)
        self.uc.emu_start(self.symbol['keypad_init'] | 1, 0, count=1000000)
        assert len(frames) == len(schedule) + 1
        return frames


def compare_timeline(raw, elf, mode, schedule):
    stock = StockLamp(raw, (13, 47, 89), mode)
    candidate = BacklightModel(elf, (13, 47, 89), mode)
    first = candidate.boot_to_keypad()
    expected = [pwm(stock.uc)]
    assert expected[0] == first
    previous_tick = 0
    for now, key, event in schedule:
        if event:
            stock.key(key, event in (1, 4))
        if now // 500 != previous_tick:
            stock.half_second()  # 原厂主循环只消费一次挂起的半秒标志
            previous_tick = now // 500
        expected.append(pwm(stock.uc))
    actual = candidate.main_loop(schedule)
    for t, got, want in zip([0] + [sample[0] for sample in schedule], actual, expected):
        assert got == want, (mode, t, got, want)
    changes = []
    for i, value in enumerate(actual):
        if i == 0 or value != actual[i - 1]:
            changes.append([schedule[i - 1][0] if i else 0, any(value)])
    return changes


def compare_activity(raw, elf):
    colors = (13,47,89)
    counts = 0
    # 每个节拍先处理键和倒计时，随后主循环处理收/发状态变化。三路读取实际 PWM。
    states = ((20,1,0),(250,1,1),(500,1,0),(1000,1,0),(1500,1,0),(1520,0,0),
              (1600,2,4),(1650,2,1),(2000,0,0),(2180,1,0),(2200,2,0),(2210,0,0))
    for mode in (0,1,11):
        for business in (0,1,255):
            stock = StockLamp(raw,colors,mode,business)
            dev = BacklightModel(elf,colors,mode,business)
            dev.boot_to_keypad()
            want = [pwm(stock.uc)]
            previous = last_tick = 0
            for now,state,event in states:
                if event: stock.key(21 if event == 4 else 1,True)
                if now//500 != last_tick: stock.half_second()
                if previous != state:
                    if state == 1: stock.run(0x0801038a,0x08010396)
                    elif state == 2: stock.run(0x08011ae2,0x08011ae8)
                    else: stock.run(0x08006d6c if previous == 1 else 0x08006db0,registers=[(UC_ARM_REG_R0,0)])
                want.append(pwm(stock.uc))
                previous,last_tick = state,now//500
            got = dev.main_loop([(t,21 if e == 4 else 1,e) for t,_,e in states],
                                activity={t:s for t,s,_ in states})
            assert got == want,(mode,business,[(states[i-1],a,b) for i,(a,b) in enumerate(zip(got,want)) if a!=b])
            counts += len(states)
    return counts


def panel_activity(elf):
    """从真实面板和 BK 中断路径观察状态，单独检查本地喇叭与射频发射。"""
    dev = DeviceTx(elf, codeplug())
    def check(dev, expected):
        assert dev.call('panel_radio_activity') == expected
        assert bool(dev.rf_register[0x33] & 32) == (expected == 2)
    check(dev, 0)
    dev.event = 4
    dev.call('panel_poll', 10)
    check(dev, 1)
    dev.event = 8
    dev.call('panel_poll', 20)
    check(dev, 0)
    dev.ptt(True, 4, 50)
    check(dev, 2)
    dev.ptt(False, 8, 80)
    for now in range(90, 801, 10):
        dev.call('panel_poll', now)
        check(dev, 2 if dev.on() else 0)
    check(dev, 0)
    dev.call('panel_key', 17, 810)
    dev.call('panel_key', 13, 820)
    assert dev.call('receiver_current') == 7
    dev.ptt(True, 4, 880)
    check(dev, 0)
    for mode in (0, 1):
        alarm, _ = alarm_device(elf, mode)
        alarm.call('panel_poll', 30)
        check(alarm, 2 if mode else 0)
    return ["carrier_open_close", "voice_ptt_and_tail", "programming_cable",
            "local_alarm", "radio_alarm"]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stock", type=Path)
    parser.add_argument("elf", type=Path)
    args = parser.parse_args()
    raw = unpack_firmware(args.stock.read_bytes()).raw
    if hashlib.sha256(raw).hexdigest() != STOCK_HASH:
        parser.error("本回放只适用中文原厂 8.01.49")
    report = []
    for colors in ((13, 47, 89), (0, 100, 1), (100, 0, 100), (101, 255, 52), (255, 255, 255)):
        expected = [25 * (c if c <= 100 else 50) for c in colors]
        assert pwm(StockLamp(raw, colors, 5).uc) == BacklightModel(args.elf, colors, 5).boot_to_keypad() == expected
        report.append({"raw_rgb": colors, "stock_and_v7_pwm": expected})
    failed = BacklightModel(args.elf, None, None)
    failed_read = failed.boot_to_keypad()
    assert failed_read == [625] * 3
    assert failed.main_loop([(t, 255, 0) for t in range(500, 5501, 500)])[-2:] == [[625] * 3, [0] * 3]

    schedule = [(t, 255, 0) for t in range(500, 36001, 500)]
    durations = {mode: compare_timeline(raw, args.elf, mode, schedule) for mode in (*range(13), 255)}
    # 在半秒边界前后注入按下、释放和 PTT。跨 3 秒无主循环服务检验节拍合并。
    events = [(t, 255, 0) for t in range(500, 8501, 500) if not 4500 <= t < 7500]
    events += [(980, 7, 1), (1030, 7, 2), (2780, 17, 1), (2830, 17, 2), (4520, 21, 4), (7550, 21, 8)]
    events.sort()
    presses = compare_timeline(raw, args.elf, 1, events)
    for mode in (0, 11):
        assert len(compare_timeline(raw, args.elf, mode, events)) == 1
    rollover = [(t, 255, 0) for t in range(4294966000, 4294969001, 500)]
    rollover.append((4294967270, 3, 1))
    rollover.sort()
    wrap = compare_timeline(raw, args.elf, 1, rollover)
    live = BacklightModel(args.elf, (81, 40, 12), 11)
    assert live.boot_to_keypad() == [2025, 1000, 300]
    loaded = live.main_loop([(10,255,0),(20,255,0),(30,255,0)],
                            {10:(0,(51,2,31)),20:(11,(14,65,87)),30:(11,(12,3,8))})
    assert loaded == [[2025,1000,300],[0,0,0],[350,1625,2175],[300,75,200]], loaded
    clock = StockLamp(raw, (0, 0, 0), 0).check_scheduler()
    print(json.dumps({"stock_raw_sha256": STOCK_HASH, "cases": report, "v7_nor_read_failure_pwm": failed_read,
                      "business_pwm_comparisons": compare_activity(raw,args.elf),
                      "radio_panel_activity": panel_activity(args.elf),
                      "scheduler": clock, "live_reload_pwm": loaded, "mode_pwm_transitions_ms": durations,
                      "key_release_ptt_and_stalled_loop": presses, "millisecond_wrap": wrap}, indent=2))


if __name__ == "__main__":
    main()
