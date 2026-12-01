#!/usr/bin/env python3
"""离线核对三个物理侧键的短长按、功率档、蓝牙引脚、时钟与 VOX 接收。"""
import argparse
import hashlib
import json
from pathlib import Path
import struct

from unicorn import UC_HOOK_CODE, UC_HOOK_MEM_READ
from unicorn.arm_const import UC_ARM_REG_R0, UC_ARM_REG_R1, UC_ARM_REG_R2, UC_ARM_REG_R5
from compare_stock import STOCK_HASH
from fwtool import unpack_firmware
from replay_rx_tones import Candidate, Original, channel_input
from replay_arm import FRAME, USART, nmea_sentence
from replay_settings import ArmSettings

SLOTS = (0x11, 0x12, 0x13, 0x14, 0x2e, 0x2f)
MAPPING = (0x200023f9, 0x200023fa, 0x200023fb, 0x200023fc, 0x20002416, 0x20002417)


def radio(raw, elf, configure):
    nor = channel_input(0, 0)
    configure(nor)
    stock, device = Original(raw, nor), Candidate(elf, nor)
    device.call('side_keys_init')
    return stock, device


def check_mappings(raw, elf):
    def configure(nor):
        for n, offset in enumerate(SLOTS):
            nor[0x13000 + offset] = (n + shift) % 15
    phases = 0
    for shift in [*range(15), 255]:
        stock, dev = radio(raw, elf, configure if shift != 255 else lambda n: None)
        base = dev.symbol['mappings']
        expected = tuple(stock.uc.mem_read(a, 1)[0] for a in MAPPING)
        assert tuple(dev.uc.mem_read(base, 6)) == expected
        if shift == 255:
            assert expected == (2, 10, 6, 11, 8, 5)
        seen = []
        def read(uc, _type, address, _size, _val, _user):
            seen.append(uc.mem_read(address, 1)[0])
        dev.uc.hook_add(UC_HOOK_MEM_READ, read, begin=base, end=base + 5)
        # 跳过动作的下游执行，本段单独比对原厂实际送入 13 项跳转表的值。
        for name in ('panel_side_power', 'panel_side_monitor', 'panel_side_scan', 'panel_side_broadcast', 'panel_side_aprs', 'panel_side_1750',
                     'bk4829_vox_configure', 'settings_general_switch', 'receiver_background_position'):
            address = dev.symbol.get(name, 0) & ~1
            if address:
                dev.uc.hook_add(UC_HOOK_CODE, dev.skip_delay, begin=address, end=address)
        for key in (24, 23, 25):
            for pressed, held in ((1, 0), (0, 0), (1, 1), (0, 1)):
                stock.run(0x0800c678, 0x0800c758, ((UC_ARM_REG_R0, key), (UC_ARM_REG_R1, pressed),
                                                   (UC_ARM_REG_R2, held)))
                official = stock.uc.reg_read(UC_ARM_REG_R0)
                seen.clear()
                assert dev.call('side_key_event', key, pressed, held, 100)
                assert (seen[0] if seen else 0) == official
                phases += 1
        assert not dev.call('side_key_event', 22, 1, 1, 0)
    return phases


def check_clock(raw, elf, zone):
    def configure(nor):
        nor[0x13011] = 12
        struct.pack_into('<H', nor, 0x1301e, zone)
    stock, dev = radio(raw, elf, configure)
    assert not dev.call('side_keys_clock', FRAME)
    dev.write32(0x4002105c, 0x8103)  # 沿用已经运行的备份时钟。
    dev.call('side_key_event', 24, 0, 0, 0)
    for seconds in (0, 3599, 86399, 86400, 0x0123ffff, 0x01240000, 0x4a3b08af, 0xffffffff):
        for offset, value in ((0x18, seconds >> 16), (0x1c, seconds & 65535)):
            address = 0x40002800 + offset
            stock.uc.mem_write(address, struct.pack('<I', value))
            dev.write32(address, value)
        # 此例程还算年月日，使用原厂正常年份范围内的参考点比对完整的 sprintf。
        if 86400 * 20 < seconds < 0x80000000:
            stock.run(0x0801491c, registers=((UC_ARM_REG_R0, 0x20001400),), max_instructions=150000)
            value = bytes(stock.uc.mem_read(0x20001400, 9))
        else:
            stock.run(0x0801a124)
            stock.run(0x0801a068, 0x0801a096,
                      ((UC_ARM_REG_R0, stock.uc.reg_read(UC_ARM_REG_R0)), (UC_ARM_REG_R1, 0x20001400)))
            h, m, s = stock.uc.mem_read(0x20001404, 3)
            value = f'{h:02}:{m:02}:{s:02}'.encode() + b'\0'
        assert dev.call('side_keys_clock', FRAME)
        assert bytes(dev.uc.mem_read(FRAME, 9)) == value, (zone, seconds, value)
    dev.call('side_key_event', 24, 0, 0, 0)
    assert not dev.call('side_keys_clock', FRAME)


def cold_clock(raw, elf):
    _, dev = radio(raw, elf, lambda n: n.__setitem__(0x13011, 12))
    dev.call('side_key_event', 24, 0, 0, 0)
    for step in (0, 1, 2):
        if step == 1:
            dev.write32(0x4002105c, 3)
        if step == 2:
            dev.write32(0x40002804, 0x28)
        assert dev.call('side_keys_clock', FRAME)
        text = bytes(dev.uc.mem_read(FRAME, 9))
        assert (text == b'--:--:--\0') == (step < 2)
    assert dev.read32(0x4000280c) == 32767 and not (dev.read32(0x40007000) & 0x100)


def check_bluetooth(raw, elf):
    stock, dev = radio(raw, elf, lambda n: n.__setitem__(0x13011, 11))
    for on in (True, False, True):
        stock.run(0x08019080 if on else 0x0801909c, max_instructions=10000)
        dev.call('side_key_event', 24, 0, 0, 0)
        for offset, mask in ((0, 3 << 20), (8, 3 << 20), (12, 3 << 20), (0x24, 15 << 8)):
            address = 0x50000400 + offset
            reference, = struct.unpack('<I', stock.uc.mem_read(address, 4))
            assert reference & mask == dev.read32(address) & mask, (on, offset)
        assert stock.radio[0x33] & 2 == dev.rf_register[0x33] & 2 == (2 if on else 0)


def check_vox(raw, elf, level):
    def configure(nor):
        nor[0x13011], nor[0x13006] = 4, level
        for i in range(10):
            struct.pack_into('<H', nor, 0x20128 + 2*i, 0x350 + 129*i)
            struct.pack_into('<H', nor, 0x20140 + 2*i, 0x6d0 + 137*i)
    stock, dev = radio(raw, elf, configure)
    stock.run(0x0800ed7c, 0x0800eda2)
    stock.uc.mem_write(0x200023ed, b'\1')
    stock.writes.clear()
    stock.run(0x0800689a, 0x080068d0, ((UC_ARM_REG_R5, 0xcc),))
    dev.rf_writes.clear()
    dev.call('side_key_event', 24, 0, 0, 0)
    assert dev.rf_writes == stock.writes, (level, stock.writes, dev.rf_writes)
    for i, bits in enumerate((0x10, 0x30, 0x20, 0x10, 0x20)):
        stock.irq([1, 0], [bits])
        dev.irq([1], [bits], [10 + i * 10])
        assert dev.uc.mem_read(dev.symbol['vox_voice'], 1)[0] == stock.uc.mem_read(0x200000f1, 1)[0]
    dev.call('side_key_event', 24, 0, 0, 0)
    assert not dev.uc.mem_read(dev.symbol['vox_voice'], 1)[0] and not (dev.rf_register[0x3f] & 0x30)


def check_power(raw, elf, model, vfo, level):
    nor = channel_input(0, 0, vfo=vfo)
    addr = 0x10280 if vfo else 0
    nor[0x13011], nor[0x1b000], nor[addr + 0x10] = 1, model, level
    stock = Original(raw, nor)
    panel = ArmSettings(elf, nor)
    panel.call('panel_init')
    panel.call('side_keys_init')
    ptr, = struct.unpack('<I', stock.uc.mem_read(0x20000184, 4))
    for _ in range(3):
        stock.run(0x0800e5c0)
        panel.call('side_key_event', 24, 0, 0, 0)
        assert panel.call('settings_flush')
        assert nor[addr + 0x10] == stock.uc.mem_read(ptr + 16, 1)[0], (model, vfo, level)


def check_gnss(raw, elf):
    _, dev = radio(raw, elf, lambda nor: nor.__setitem__(0x13011, 10))
    if 'gnss_uart_start' not in dev.symbol:
        dev.call('side_key_event', 24, 0, 0, 100)
        assert not (dev.rf_register[0x33] & 1)
        return False
    assert not (dev.rf_register[0x33] & 1)
    dev.call('side_key_event', 24, 0, 0, 100)
    assert dev.rf_register[0x33] & 1
    for c in nmea_sentence('GPRMC,120000.00,A,3000.000,N,12000.000,E,001.0,090.0,141106,,,A'):
        dev.write32(USART, 0x20)
        dev.write32(USART + 4, c)
        dev.call('USART1_IRQHandler')
    dev.call('panel_poll', 150)
    assert dev.snapshot_position(150, FRAME)
    dev.call('receiver_stop')
    assert dev.rf_register[0x33] & 1
    # 前台使用定位时关闭后台开关，串口在前台退出时才断电。
    mode, hz, arg = (2, 435000000, 0) if 'receiver_set_tle' in dev.symbol else (4, 28074000, 192)
    assert dev.call('receiver_start', mode, hz, arg, 200) == 0
    dev.call('side_key_event', 24, 0, 0, 240)
    assert dev.rf_register[0x33] & 1
    dev.call('receiver_stop')
    assert not (dev.rf_register[0x33] & 1)
    return True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('stock', type=Path)
    parser.add_argument('elf', type=Path)
    args = parser.parse_args()
    raw = unpack_firmware(args.stock.read_bytes()).raw
    if hashlib.sha256(raw).hexdigest() != STOCK_HASH:
        parser.error('需要中文 8.01.49 的归档应用')
    phases = check_mappings(raw, args.elf)
    for zone in (0, 1, 23, 39, 47, 48, 65535):
        check_clock(raw, args.elf, zone)
    cold_clock(raw, args.elf)
    check_bluetooth(raw, args.elf)
    for level in (*range(10), 10, 255):
        check_vox(raw, args.elf, level)
    for model in (0, 1, 255):
        for vfo in (False, True):
            for power in (0, 1, 2, 3, 255):
                check_power(raw, args.elf, model, vfo, power)
    gps = check_gnss(raw, args.elf)
    print(json.dumps({'stock_sha256': STOCK_HASH, 'mapping_and_edge_comparisons': phases,
                      'clock_counter_and_zone_cases': 56, 'bluetooth_transitions': 3,
                      'vox_calibration_and_irq_sequences': 12, 'power_change_cycles': 90,
                      'background_gnss_uart': gps, 'cold_rtc_start': True, 'hardware_capture': False}, indent=2))


if __name__ == '__main__':
    main()
