#!/usr/bin/env python3
"""离线核对语音 PTT、被拒绝时的 PA、电池 ADC、上下行、功率插值和发射定时。"""
import argparse
import hashlib
import json
import struct
from pathlib import Path

from unicorn import UC_HOOK_CODE, UC_HOOK_MEM_READ
from unicorn.arm_const import UC_ARM_REG_LR, UC_ARM_REG_PC, UC_ARM_REG_R0, UC_ARM_REG_R1, UC_ARM_REG_R4

from compare_stock import STOCK_HASH
from fwtool import unpack_firmware
from replay_startup_channels import NOR_HASH
from replay_channel_scan import StockScan, image
from replay_watch import RadioPanel
from replay_keypad import BUFFER, FirmwareKeys, NONE


def codeplug():
    nor = image(32, [0, 0], [], 1)
    nor[0x1c018 + 5] = 1
    struct.pack_into('<I', nor, 0x1c010 + 80 + 4 * 5, 43000000)
    struct.pack_into('<I', nor, 0x1c010 + 112 + 4 * 5, 44000000)
    nor[0x200f8:0x20102] = bytes([32, 52, 80, 44, 69, 100, 50, 88, 120, 24])
    struct.pack_into('<6H', nor, 0x20118, 1500, 1700, 1800, 2000, 2300, 2600)
    nor[0x20158:0x2015d] = bytes(range(8, 13))
    return nor


class FactoryTx(StockScan):
    def __init__(self, raw, nor, battery):
        super().__init__(raw, nor)
        # 报警音和屏幕入口在此止住。无线电调谐、PA 门控、校准装载、拒绝分支均实际执行。
        for fn in (0x08014954, 0x08012fe4, 0x0800e8ce):
            self.uc.hook_add(UC_HOOK_CODE, self.draw, begin=fn, end=fn)
        self.run(0x0800ed58)
        self.uc.mem_write(0x200001c2, struct.pack('<4H', *battery))
        self.run(0x08005630, registers=[(UC_ARM_REG_R0, 0), (UC_ARM_REG_R1, 0)])
        # 此回放从信道装载而非 BK 芯片复位开始。同输入设置 GPIO 输出使能的高位。
        self.uc.mem_write(0x20000050, struct.pack('<H', self.radio[0x33] | 0x8000))
        self.writes.clear()

    def press(self):
        self.run(0x08011fec, registers=[(UC_ARM_REG_R0, 0)], max_instructions=150000)
        return self.radio[0x30] == 0xc1fe and bool(self.radio[0x33] & 0x20)

    def release(self):
        self.run(0x0801214c, registers=[(UC_ARM_REG_R0, 1)], max_instructions=150000)

    def remaining(self):
        return int.from_bytes(self.uc.mem_read(0x2000002a, 2), 'little')


class DeviceTx(RadioPanel):
    def __init__(self, elf, nor, readings=(2100,) * 4, initial_release=True):
        super().__init__(elf, nor)
        self.voltages = list(readings)
        self.sampled = 0
        self.adc_ready = True
        self.early_release = 0
        self.pin_reads = 0
        self.uc.hook_add(UC_HOOK_MEM_READ, self.adc, begin=0x40012400, end=0x40012450)
        self.uc.hook_add(UC_HOOK_MEM_READ, self.pins, begin=0x50000810, end=0x50000810)
        if initial_release:
            self.ptt(False, 0, 0)

    def adc(self, _uc, _kind, address, _size, _value, _ctx):
        if address == 0x40012408:
            self.write32(address, self.read32(address) & ~4)
        elif address == 0x40012400 and self.adc_ready:
            self.write32(address, 2)
        elif address == 0x40012450:
            assert self.read32(0x40012438) == 8 and self.read32(0x50000400) & 3 == 3
            self.write32(address, self.voltages[self.sampled % 4])
            self.sampled += 1

    def pins(self, _uc, _kind, address, _size, _value, _ctx):
        self.pin_reads += 1
        if self.early_release == self.pin_reads:
            self.write32(address, 1 << 13)

    def ptt(self, pressed, events, now):
        self.write32(0x50000810, 0 if pressed else 1 << 13)
        self.call('panel_ptt_input', pressed, events, now)

    def notice(self):
        address = self.read32(self.symbol['notice'])
        return bytes(self.uc.mem_read(address, 32)).split(b'\0', 1)[0].decode() if address else ''

    def on(self):
        return self.rf_register[0x30] == 0xc1fe and bool(self.rf_register[0x33] & 0x20)


def physical(raw, elf):
    """每 10 ms 从正常键盘处理入口读 PC13，所有资源均留在仿真内。"""
    device = DeviceTx(elf, codeplug(), initial_release=False)
    factory = FactoryTx(raw, codeplug(), [2100] * 4)
    factory.uc.mem_write(0x200000d2, bytes([NONE, NONE]))
    pressed = False
    def original_pins(uc, address, *_):
        uc.reg_write(UC_ARM_REG_R0, NONE if address == 0x08019340 else int(not pressed))
        uc.reg_write(UC_ARM_REG_PC, uc.reg_read(UC_ARM_REG_LR))
    for address in (0x08019340, 0x0801b808):
        factory.uc.hook_add(UC_HOOK_CODE, original_pins, begin=address, end=address)
    class Matrix:
        raw, rows, write32 = NONE, set(), device.write32
    matrix = Matrix()
    def sample(_uc, event, address, size, value, ctx):
        if matrix_read:
            FirmwareKeys.columns(matrix, _uc, event, address, size, value, ctx)
    for port in (0x50000000, 0x50000400, 0x50000800):
        device.uc.hook_add(UC_HOOK_MEM_READ, sample, begin=port + 16, end=port + 16)
    matrix_read = False
    if not device.call('keypad_init'):
        return {'keypad_enabled': False}
    ticks = 0
    edges = [[], []]
    last = [False, False]
    # 短碰触四拍、三拍后抬起、持续按下以及两次完整松手。厂机第五拍进入、第二拍退出。
    for pressed, count in ((False, 6), (True, 4), (False, 4), (True, 3), (False, 2),
                           (True, 10), (False, 45), (True, 10), (False, 45)):
        matrix.ptt = pressed
        for _ in range(count):
            matrix_read = True
            assert device.call('keypad_poll', 10 * ticks, BUFFER)
            key, _, _, flags, raw_level, _ = bytes(device.uc.mem_read(BUFFER, 6))
            matrix_read = False
            assert key == NONE and bool(raw_level) == pressed
            device.call('panel_ptt_input', raw_level, flags, ticks * 10)
            device.call('panel_poll', ticks * 10)
            factory.run(0x08008ae8, max_instructions=150000)
            states = [factory.radio[0x30] == 0xc1fe and bool(factory.radio[0x33] & 32), device.on()]
            for i, state in enumerate(states):
                if state != last[i]:
                    edges[i].append([ticks * 10, state])
            last = states
            ticks += 1
    assert edges == [[[230, True], [300, False], [780, True], [850, False]],
                     [[230, True], [640, False], [780, True], [1190, False]]], edges
    return {'ticks_10ms': ticks, 'stock_handler_with_blocking_delay_skipped': edges[0],
            'stock_internal_tail_ms': 350, 'v7_pa_including_tail': edges[1]}


def trial(raw, elf, nor, readings=(2100,) * 4, busy=False, cw=False):
    factory = FactoryTx(raw, nor, readings)
    device = DeviceTx(elf, nor, readings)
    if busy:
        factory.poll(4)
        device.event = 4
        device.call('panel_poll', 10)
    expected = factory.press()
    device.rf_writes.clear()
    device.ptt(True, 4, 50)
    assert device.on() == expected, (expected, device.notice(), device.rf_writes)
    if expected:
        # v7 先额外关闭中断和 RX，随后从准备带宽开始核对全部编程字和顺序。
        stock_start = next(i for i, pair in enumerate(factory.writes) if pair[0] == 0x43)
        our_start = next(i for i, pair in enumerate(device.rf_writes) if pair[0] == 0x43)
        expected_writes = factory.writes[stock_start:]
        assert expected_writes == device.rf_writes[our_start:], (expected_writes, device.rf_writes[our_start:])
        assert device.sampled == 4
        word = device.rf_register[0x38] | device.rf_register[0x39] << 16
        result = {'hz': word * 10, 'pa': device.rf_register[0x36], 'half_seconds': factory.remaining(),
                  'register_writes_compared': len(expected_writes)}
        release_at = 80
        if cw:
            # 开启语音信令选项也不能在 CW 起载波之后补发语音、APRS 或 PTT-ID。
            device.rf_writes.clear()
            for now in range(60, 1100, 10):
                device.call('panel_poll', now)
            assert device.on() and not device.rf_writes
            assert device.rf_register[0x50] == factory.radio[0x50] == 0xbb18
            assert device.rf_register[0x51] == factory.radio[0x51] == 0
            release_at = 1100
            factory.writes.clear()
        factory.release()
        device.ptt(False, 0, release_at)
        if cw:
            assert factory.writes[0] == (0x36, 0x0080) and device.rf_writes[0] == (0x36, 0)
            assert not device.on() and not device.rf_register[0x33] & 32
            result.update(microphone_muted=True, release_pa_immediate=True, suppressed_voice_signaling=True)
        for ms in range(release_at + 10, release_at + 721, 10):
            if not device.rf_register[0x33] & 32:
                break
            device.call('panel_poll', ms)
        assert not device.on() and not (device.rf_register[0x33] & 32)
        for reg in (0x30, 0x33, 0x38, 0x39, 0x43):
            assert device.rf_register[reg] == factory.radio[reg], (reg, device.rf_register[reg], factory.radio[reg])
        return result
    assert not any(r == 0x30 and v == 0xc1fe or r == 0x33 and v & 32 for r, v in device.rf_writes)
    return device.notice()


def cw_cases(raw, elf):
    results = {}
    for side, vfo, direction, reverse in ((0, False, 0, 0), (0, False, 1, 0), (0, False, 1, 1),
                                          (1, False, 2, 0), (0, True, 2, 0), (1, True, 0, 0)):
        nor = codeplug()
        nor[0x13000] = side
        if vfo:
            struct.pack_into('<2H', nor, 0x15000, 1004, 1004)
        else:
            struct.pack_into('<2H', nor, 0x15000, 22, 23)
        pos = 0x10000 + (10 + side) * 64 if vfo else (22 + side) * 64
        struct.pack_into('<I', nor, pos + 4, 60000)
        struct.pack_into('<2I', nor, pos + 40, 1000, 1000)
        nor[0x19003], nor[0x13019], nor[0x1301d] = 1, 2, 1
        nor[pos + 8], nor[pos + 9], nor[pos + 10], nor[pos + 11] = 1 + side, 1, 1, 1
        nor[pos + 12], nor[pos + 13], nor[pos + 15], nor[pos + 18] = direction, side, 5, reverse
        nor[pos + 20], nor[pos + 21] = 3, 3
        case = trial(raw, elf, nor, cw=True)
        assert isinstance(case, dict)
        results[f'side{side}_vfo{int(vfo)}_direction{direction}_reverse{reverse}'] = case

    failures = {}
    pos = 22 * 64
    for name in ('frequency_lock', 'battery_low', 'busy_lock', 'stale_ptt', 'leave_decoder', 'timeout'):
        nor = codeplug()
        nor[pos + 21] = 3
        if name == 'frequency_lock':
            nor[0x1c018 + 5] = 0
        elif name == 'busy_lock':
            nor[pos + 17] = 1
        if name in ('frequency_lock', 'battery_low', 'busy_lock'):
            result = trial(raw, elf, nor, readings=(1500 if name == 'battery_low' else 2100,) * 4,
                           busy=name == 'busy_lock', cw=True)
            assert result == {'frequency_lock': 'TX BAND BLOCKED', 'battery_low': 'BATTERY LOW',
                              'busy_lock': 'BUSY LOCK'}[name], (name, result)
        else:
            dev = DeviceTx(elf, nor, initial_release=name != 'stale_ptt')
            if name == 'leave_decoder':
                dev.call('panel_key', 17, 10)
                dev.call('panel_key', 3, 20)
                if 'morse' not in dev.symbol:
                    continue
                assert dev.call('receiver_current') == 3
            dev.ptt(True, 4, 50)
            if name == 'timeout':
                assert dev.on()
                dev.call('panel_poll', 60000)
                assert dev.notice() == 'TX TIMEOUT'
            else:
                assert not dev.on() and not any(r == 0x36 and v > 255 for r, v in dev.rf_writes)
            dev.ptt(True, 4, 60100)
            assert not dev.on() and dev.call('receiver_current') == 0
            result = dev.notice() or True
        failures[name] = result
    return {'carriers': results, 'interlocks': failures}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('stock', type=Path)
    parser.add_argument('elf', type=Path)
    parser.add_argument('nor', type=Path, nargs='?')
    args = parser.parse_args()
    raw = unpack_firmware(args.stock.read_bytes()).raw
    assert hashlib.sha256(raw).hexdigest() == STOCK_HASH
    outcomes = {}
    def check(name, nor, **options):
        outcomes[name] = trial(raw, args.elf, nor, **options)
    pos = 22 * 64
    for tone, value in [(0, 0), (1, 600), (1, 2600), (2, 23), (3, 23), (4, 0x7fedc1), (5, 0xbfe113)]:
        nor = codeplug()
        nor[pos + 11] = tone
        struct.pack_into('<I', nor, pos + 44, value)
        check(f'tone_{tone}_{value}', nor)
    for power in range(3):
        for hz in (430000000, 433500020, 435000000, 439200010, 440000000):
            nor = codeplug()
            nor[0x1b000] = 1
            nor[pos + 16] = power
            nor[pos + 13] = power % 2
            struct.pack_into('<I', nor, pos, hz // 10)
            check(f'power_{power}_{hz}', nor)
    for band, (low, middle, high) in enumerate(((25000000, 50000000, 76000000),
            (108000000, 122000000, 135999900), (136000000, 146000000, 173999900),
            (174000000, 262000000, 349999900), (350000000, 375000000, 399999900),
            (400000000, 435000000, 469999900), (470000000, 525000000, 580000000))):
        nor = codeplug()
        nor[0x11000 + 22] = band
        nor[0x1c018 + band] = 1
        addr = 0x200a8 + 16 * band
        nor[addr:addr + 10] = bytes([127, 75, 32] * 3 + [24])
        struct.pack_into('<I', nor, 0x1c010 + 80 + 4 * band, low // 10)
        struct.pack_into('<I', nor, 0x1c010 + 112 + 4 * band, high // 10)
        for hz in ((low + middle) // 2, (high + middle) // 2):
            struct.pack_into('<I', nor, pos, hz // 10)
            check(f'cal_bank_{band}_{hz}', nor)
    for side in (0, 1):
        nor = codeplug()
        nor[0x13000] = side
        struct.pack_into('<H', nor, 0x15000 + 2 * side, 1004)
        addr = 0x10000 + (5 * 2 + side) * 64
        nor[addr + 12] = 1
        struct.pack_into('<I', nor, addr + 4, 60343)
        check(f'vfo_offset_side_{side}', nor)
    for name, index, value in [('rx_only', 0x1900a, 2), ('band_off', 0x1c018 + 5, 0),
                                ('am', pos + 21, 1), ('usb', pos + 21, 2)]:
        nor = codeplug()
        nor[index] = value
        check(name, nor)
    for hz in (429999990, 440000010):
        nor = codeplug()
        struct.pack_into('<I', nor, pos, hz // 10)
        check(f'outside_lock_{hz}', nor)
    for adc in (1500, 1501, 2600, 2601):
        check(f'voltage_{adc}', codeplug(), readings=[adc] * 4)
    for reverse in (0, 1):
        nor = codeplug()
        nor[pos + 12], nor[pos + 18] = 2, reverse
        struct.pack_into('<I', nor, pos + 4, 60000)
        nor[pos + 10], nor[pos + 11] = 1, 2
        struct.pack_into('<II', nor, pos + 40, 1000, 42)
        check(f'repeater_reverse_{reverse}', nor)
    nor = codeplug()
    nor[pos + 17] = 1
    check('busy_lock', nor, busy=True)
    check('busy_lock_no_carrier', nor)
    for timeout in (0, 1, 10, 11, 255):
        nor = codeplug()
        nor[0x13002] = timeout
        check(f'timeout_field_{timeout}', nor)
    # 以毫秒驱动 v7，原厂实际运行 6000 次 10 ms 中断，并在超时分支驱动恢复。
    nor = codeplug()
    fac = FactoryTx(raw, nor, [2100] * 4)
    assert fac.press()
    dev = DeviceTx(args.elf, nor)
    dev.ptt(True, 4, 50)
    for _ in range(5999):
        fac.run(0x0801c15c)
    dev.call('panel_poll', 59990)
    assert fac.remaining() == 1 and dev.on()
    fac.run(0x0801c15c)
    fac.run(0x0800d444, 0x0800d476, [(UC_ARM_REG_R4, 0)], max_instructions=150000)
    dev.call('panel_poll', 60000)
    dev.ptt(True, 4, 60100)
    assert fac.radio[0x30] != 0xc1fe and not dev.on() and dev.notice() == 'TX TIMEOUT'
    protections = {'timeout_and_held': True}
    for name in ('raw_without_debounce', 'low_at_boot', 'adc_timeout', 'bad_calibration', 'occupied_menu',
                 'frequency_readback', 'invalid_tone', 'stale_memory', 'programming_cable',
                 'release_before_startup', 'release_during_settle', 'release_before_pa'):
        nor = codeplug()
        if name == 'bad_calibration':
            nor[0x200f8:0x20102] = b'\xff' * 10
        if name == 'invalid_tone':
            nor[pos + 11] = 8
        dev = DeviceTx(args.elf, nor, initial_release=name != 'low_at_boot')
        if name == 'stale_memory':
            struct.pack_into('<I', nor, pos, 43550000)
        if name == 'frequency_readback':
            dev.frequency_read_fault = True
        if name == 'programming_cable':
            dev.call('panel_key', 17, 10)
            dev.call('panel_key', 13, 20)
            assert dev.call('receiver_current') == 7
        if name == 'occupied_menu':
            dev.call('panel_key', 17, 10)
        if name == 'adc_timeout':
            dev.adc_ready = False
        if name.startswith('release_'):
            dev.early_release = {'release_before_startup': 1, 'release_during_settle': 3, 'release_before_pa': 4}[name]
        dev.rf_writes.clear()
        dev.ptt(True, 0 if name == 'raw_without_debounce' else 4, 50)
        assert not dev.on() and not any(r == 0x36 and v > 255 for r, v in dev.rf_writes), name
        if name == 'programming_cable':
            dev.ptt(False, 8, 70)
            dev.ptt(True, 4, 130)
            assert dev.call('receiver_current') == 7 and not dev.on()
            # 写频线仍拉低时手动 EXIT。即使迟到的去抖事件在主屏到达，仍须先见到释放。
            dev.call('panel_key',18,140)
            assert dev.call('receiver_current') == 0
            for now in range(150,1150,10):
                dev.ptt(True,4 if now == 180 else 0,now)
                dev.call('panel_poll',now)
                assert not dev.on()
            assert not any(r == 0x36 and v > 255 for r,v in dev.rf_writes)
            dev.ptt(False,8,1150)
            dev.ptt(True,0,1180)
            dev.ptt(True,4,1220)
            assert dev.on()
            dev.ptt(False,8,1240)
            protections['exit_cps_held_low_requires_new_press'] = True
        protections[name] = dev.notice() or True
    if args.nor:
        saved = args.nor.read_bytes()
        assert hashlib.sha256(saved).hexdigest() == NOR_HASH
        nor = codeplug()
        for start, end in [(0x13000, 0x13040), (0x19000, 0x1a000), (0x1b000, 0x1d000), (0x20000, 0x20200)]:
            nor[start:end] = saved[start:end]
        nor[0x13000] = nor[0x1300c] = 0
        check('archived_machine_policy_and_calibration', nor, readings=(2200, 2250, 2160, 2350))
    inversion = {}
    for field, enabled in ([(i, 1) for i in range(1, 11)] + [(3, 0), (3, 255), (11, 1)]):
        nor = codeplug()
        nor[pos + 15], nor[0x19003] = field, enabled
        ref = FactoryTx(raw, nor, [2100] * 4)
        dev = DeviceTx(args.elf, nor)
        wanted = enabled != 0 and 1 <= field <= 10
        for radio in (ref.radio, dev.rf_register):
            assert bool(radio[0x31] & 2) == bool(radio[0x2b] & 1) == wanted
            if wanted:
                assert radio[0x71] == 0x68dc + 1032 * (field - 1)
        state = trial(raw, args.elf, nor)
        inversion[f'field_{field}_policy_{enabled}'] = {'rx_word': dev.rf_register[0x71] if wanted else None,
                                                     'tx_writes_compared': state['register_writes_compared']}
    print(json.dumps({'stock_sha256': STOCK_HASH, 'physical_transmission': False,
                      'cases': outcomes, 'v7_interlocks': protections,
                      'scrambler': inversion, 'pc13': physical(raw, args.elf),
                      'cw': cw_cases(raw, args.elf)}, indent=2, ensure_ascii=False))


if __name__ == '__main__':
    main()
