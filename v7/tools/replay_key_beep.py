#!/usr/bin/env python3
"""执行原厂矩阵分派、BK 本地按键音和 v7 面板，用毫秒轨迹核对扬声器与恢复。"""
import argparse
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

from unicorn import UC_HOOK_CODE, UC_HOOK_MEM_READ, UC_HOOK_MEM_WRITE
from unicorn.arm_const import UC_ARM_REG_R0

from compare_stock import STOCK_HASH
from fwtool import unpack_firmware
from replay_factory_menu import Menu
from replay_keypad import ARGS, BUFFER, FirmwareKeys, NONE, OriginalKeys, ROWS
from replay_voice_tx import DeviceTx, codeplug
from replay_watch import FactoryWatch

SPEAKER = 'PA6'
TRACKED = (0x30, 0x47, 0x50, 0x70, 0x71)


def settings(value=1, locked=False):
    nor = codeplug()
    nor[0x13004], nor[0x13010] = int(locked), value
    return nor


class Stock(FactoryWatch):
    def __init__(self, raw, nor):
        self.now = 0
        self.trace = []
        super().__init__(raw, nor)
        self.trace.clear()
        self.now = 0

    def delay(self, uc, addr, size, ctx):
        if addr == 0x0801d6ec:
            self.now += uc.reg_read(UC_ARM_REG_R0)
        super().delay(uc, addr, size, ctx)

    def write(self, uc, *unused):
        super().write(uc, *unused)
        self.trace.append((self.now, *self.writes[-1]))

    def pin(self, uc, kind, addr, size, value, ctx):
        super().pin(uc, kind, addr, size, value, ctx)
        if value & 64 and addr in (0x50000018, 0x50000028):
            self.trace.append((self.now, SPEAKER, self.gate))

    def dispatch(self, key, pressed, held):
        # 到音型选择后的公共入口停下。无音时应从分派函数本身正常返回。
        args = zip(ARGS, (key, pressed, held))
        hit = []
        def stop(uc, *unused):
            hit.append(uc.reg_read(UC_ARM_REG_R0))
            uc.emu_stop()
        hook = self.uc.hook_add(UC_HOOK_CODE, stop, begin=0x0800e8ce, end=0x0800e8ce)
        try:
            self.run(0x080083d0, registers=args, max_instructions=100000)
        except ValueError:
            if not hit:
                raise
        finally:
            self.uc.hook_del(hook)
        return hit[0] if hit else 0

    def sound(self, kind):
        self.now = 0
        self.trace.clear()
        self.run(0x0800e8ce, registers=((UC_ARM_REG_R0, kind),))
        return list(self.trace)


class Panel(DeviceTx):
    def __init__(self, elf, nor):
        super().__init__(elf, nor)
        self.call('key_lock_init')
        self.trace = []
        self.stamp = 0
        self.uc.hook_add(UC_HOOK_MEM_WRITE, self.speaker, begin=0x50000018, end=0x50000028)
        self.rf_writes.clear()

    def speaker(self, _uc, _kind, addr, _width, value, _ctx):
        if value & 64 and addr in (0x50000018, 0x50000028):
            self.trace.append((self.stamp, SPEAKER, addr == 0x50000018))

    def keys(self, key, flags, now):
        self.stamp = now
        self.call('panel_matrix_key', key, flags, now)
        self.sample()

    def service(self, now):
        self.stamp = now
        self.call('panel_poll', now)
        self.sample()

    def sample(self):
        self.trace.extend((self.stamp, reg, value) for reg, value in self.rf_writes)
        self.rf_writes.clear()


def no_rf_output(trace):
    assert all(reg not in (0x36, 0x38, 0x39) for _, reg, _ in trace), trace
    assert all(not (val & 32) for _, reg, val in trace if reg == 0x33)
    assert all(val in (0, 0x0302, 0xbff1) for _, reg, val in trace if reg == 0x30)


def compare(raw, elf, value, locked, start=0):
    nor = settings(value, locked)
    stock = Stock(raw, nor)
    assert stock.uc.mem_read(0x200023f8, 1)[0] == int(value != 0)
    kind = stock.dispatch(1, 1, 0)
    assert kind == (2 if locked else 1)
    dev = Panel(elf, nor)
    # 窄带/宽带、解调方式与设备增益已在调谐时选定。这里核对曾经改变过的值也能交还。
    original = {0x47: 0x6142, 0x50: 0x3b18, 0x70: 0, 0x71: 0x2693}
    dev.rf_register.update(original)
    stock.radio.update(original)
    expected = stock.sound(kind)
    dev.keys(1, 1, start)
    for ms in range(1, 261):
        dev.service((start + ms) & 0xffffffff)
    actual = [((t-start) & 0xffffffff, reg, val) for t, reg, val in dev.trace]
    no_rf_output(actual)
    assert {reg: dev.rf_register[reg] for reg in original} == original
    assert not dev.call('bk4829_receiving')
    if not value:
        assert expected == actual == []
        return []
    # 原厂在普通静音待机时有时保留 AF 静音；v7 在同一时刻归还进入前的 AF，兼容 AM/USB。
    if expected[-1][1] != 0x47:
        expected.append((expected[-1][0], 0x47, original[0x47]))
    assert actual == expected, (actual, expected)
    return actual


def physical(raw, elf):
    results = {}
    for locked in (False, True):
        kinds = {}
        for key in (*range(19), 23, 24, 25):
            nor = settings(1, locked)
            ref = OriginalKeys(raw)
            stock = Stock(raw, nor)
            dev = Panel(elf, nor)
            pins = SimpleNamespace(rows=set(), raw=NONE, ptt=False, write32=dev.write32)
            def row(*args):
                FirmwareKeys.row(pins, *args)
            def columns(*args):
                FirmwareKeys.columns(pins, *args)
            for port in {port for port, _ in ROWS}:
                for offset in (0x18, 0x28):
                    dev.uc.hook_add(UC_HOOK_MEM_WRITE, row, begin=port+offset, end=port+offset)
            for port in (0x50000000, 0x50000400, 0x50000800):
                dev.uc.hook_add(UC_HOOK_MEM_READ, columns, begin=port+16, end=port+16)
            if not dev.call('keypad_init'):
                return {'enabled': False}
            want = None
            for tick in range(16):
                pins.raw = key if tick >= 3 else NONE
                events = ref.sample(pins.raw, False)
                t = tick*10
                assert dev.call('keypad_poll', t, BUFFER)
                _, pressed, _, flags, _, _ = dev.uc.mem_read(BUFFER, 6)
                assert events == ([(pressed,1,0)] if flags & 1 else [])
                if events:
                    want = stock.dispatch(*events[0])
                    dev.keys(pressed, flags, t)
                dev.service(t)
            words = [v for _, r, v in dev.trace if r == 0x71]
            assert want in (1,2) and words == [10324 if want == 1 else 5162], (locked,key,want,words)
            kinds[key] = want
        results['locked' if locked else 'unlocked'] = kinds
    return results


def long_press(raw, elf):
    cases = {}
    for locked in (False, True):
        for key in (1, 15, 17, 18):
            nor = settings(1,locked)
            stock = Stock(raw,nor)
            expected = stock.dispatch(key,1,1)
            dev = Panel(elf,nor)
            dev.keys(key,16,10)
            dev.service(30)
            words = [v for _,r,v in dev.trace if r == 0x71]
            assert words == ([10324] if expected == 1 else []), (locked,key,expected,words)
            cases[f'{key}_locked_{int(locked)}'] = expected
    return cases


def edit_live(elf):
    nor = settings()
    dev = Menu(elf,nor)
    dev.open()
    dev.key(17)
    for _ in range(21):
        if dev.draw()[2] == 'Key beep': break
        dev.key(13)
    assert dev.draw()[2] == 'Key beep'
    result = []
    for value in (0,1):
        dev.key(17,value,17)
        assert nor[0x13010] == value
        dev.rf_writes.clear()
        dev.call('panel_matrix_key',1,1,1000 + 300*value)
        dev.call('panel_poll',1020 + 300*value)
        played = (0x71,10324) in dev.rf_writes
        assert played == bool(value)
        result.append(played)
    return result


def blocked(raw, elf):
    statuses = []
    for app, aux, radio in ((4, 0, 0), (5, 1, 0), (0, 0, 2), (0, 0, 4)):
        stock = Stock(raw, settings())
        for address, val in ((0x20000198, app), (0x200002b3, aux), (0x2000019a, radio)):
            stock.uc.mem_write(address, bytes((val,)))
        assert not stock.sound(1)
        statuses.append((app, aux, radio))
    modes = []
    for mode in ('pending_irq', 'receiving', 'monitor', 'CPS', 'FT8', 'transmitting', 'ptt_low'):
        dev = Panel(elf, settings())
        if mode == 'pending_irq':
            dev.event = 4
        if mode == 'receiving':
            dev.event = 4
            dev.service(10)
            assert dev.call('bk4829_receiving')
        if mode == 'monitor':
            dev.call('panel_side_monitor', 10)
            assert dev.call('bk4829_receiving')
        if mode in ('CPS', 'FT8'):
            cmd = 7 if mode == 'CPS' else 4
            if mode == 'FT8' and 'on_ft8' not in dev.symbol:
                continue
            # CPS、FT8 均从用户 MENU 的前台快捷键进入。
            dev.call('panel_key', 17, 10)
            dev.call('panel_key', 13 if mode == 'CPS' else 4, 20)
            assert dev.call('receiver_current') == cmd, (mode, dev.call('receiver_current'))
        if mode in ('ptt_low','transmitting'):
            dev.ptt(True, 0, 10)
            if mode == 'transmitting':
                dev.ptt(True, 4, 60)
                assert dev.on()
        dev.rf_writes.clear()
        dev.trace.clear()
        dev.keys(1, 1, 70)
        assert dev.trace == [], (mode, dev.trace)
        for t in (100, 120, 180, 250):
            dev.service(t)
        assert not any((r,v) in ((0x30,0x0302),(0x70,0xa300)) for _,r,v in dev.trace)
        if mode == 'transmitting': assert dev.on()
        modes.append(mode)
    return dict(stock_app_aux_radio=statuses, panel=modes)


def interrupt(elf):
    cases = {}
    for method in ('PTT', 'carrier', 'tool'):
        for tick in (10, 21, 23, 83, 145, 165, 169):
            dev = Panel(elf, settings())
            saved = {r: dev.rf_register.get(r, 0) for r in TRACKED}
            dev.keys(17, 1, 0)
            for ms in range(1, tick):
                dev.service(ms)
            if method == 'PTT':
                dev.ptt(True, 0, tick)
            elif method == 'carrier':
                dev.event = 4
                dev.service(tick + 10)
                assert dev.call('bk4829_receiving')
            else:
                dev.call('panel_key', 13, tick)
                assert dev.call('receiver_current') == 7
            if method != 'tool':
                assert {r: dev.rf_register.get(r, 0) for r in TRACKED} == saved, (method,tick,saved)
            dev.rf_writes.clear()
            dev.trace.clear()
            dev.service(tick + 260)
            assert not any(r in (0x70,0x71) for _,r,_ in dev.trace)
            no_rf_output(dev.trace)
        cases[method] = 7
    return cases


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('stock', type=Path)
    p.add_argument('elf', type=Path)
    args = p.parse_args()
    raw = unpack_firmware(args.stock.read_bytes()).raw
    assert hashlib.sha256(raw).hexdigest() == STOCK_HASH
    normal = compare(raw, args.elf, 1, False)
    denied = compare(raw, args.elf, 1, True)
    assert compare(raw, args.elf, 0, False) == []
    assert compare(raw, args.elf, 2, False) == compare(raw, args.elf, 255, False, 0xffffffd0) == normal
    print(json.dumps(dict(stock=STOCK_HASH, nor_offset='0x13010', invalid_falls_back_to_on=True,
                          single=normal, double=denied, physical_matrix=physical(raw,args.elf), long_press=long_press(raw,args.elf), menu_live=edit_live(args.elf), suppressed=blocked(raw,args.elf),
                          preempted=interrupt(args.elf)), indent=2))


if __name__ == '__main__':
    main()
