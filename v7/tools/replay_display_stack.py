#!/usr/bin/env python3
"""在正式 ARM 映像里测量从 main 进入绘屏到同步 SPI 返回的栈水位。"""
import argparse
import hashlib
import json
import struct
from pathlib import Path

from unicorn import UC_HOOK_CODE, UC_HOOK_MEM_READ, UC_HOOK_MEM_WRITE
from unicorn.arm_const import UC_ARM_REG_R0, UC_ARM_REG_R1, UC_ARM_REG_SP

from replay_arm import FRAME, STACK_TOP
from replay_boot_timing import ColdBoot
from replay_startup_channels import NOR_HASH
from replay_voice_tx import DeviceTx
from replay_aprs_panel import setup as aprs_panel


def caller_stack(elf):
    boot = ColdBoot(elf, 'key')
    entries = {}
    for symbol in ('present_startup', 'present_panel'):
        address = boot.symbol[symbol] & ~1
        def observe(uc, *unused, name=symbol):
            sp = uc.reg_read(UC_ARM_REG_SP)
            assert entries.setdefault(name, sp) == sp
        boot.uc.hook_add(UC_HOOK_CODE, observe, begin=address, end=address)
    boot.run()
    assert len(entries) == 2
    return entries


def measure(elf, nor):
    main_sp = caller_stack(elf)
    d = DeviceTx(elf, nor)
    spi_status, spi_data = 0x40013008, 0x4001300c
    d.write32(spi_status, 2)
    written = []
    def tx(uc, access, addr, size, value, user):
        written.append(value)
        d.write32(spi_status, 3)
    d.uc.hook_add(UC_HOOK_MEM_WRITE, tx, begin=spi_data, end=spi_data)
    d.uc.hook_add(UC_HOOK_MEM_READ, lambda *unused: d.write32(spi_status, 2),
                  begin=spi_data, end=spi_data)
    delay = d.symbol['hal_delay_ms'] & ~1
    d.uc.hook_add(UC_HOOK_CODE, d.skip_delay, begin=delay, end=delay)
    assert d.call('display_init')
    frames = []
    def capture(uc, *unused):
        p, n = uc.reg_read(UC_ARM_REG_R0), uc.reg_read(UC_ARM_REG_R1)
        assert d.symbol['_stack_bottom'] <= p and p+n <= STACK_TOP and n == 1024
        frames.append(bytes(uc.mem_read(p, n)))
    address = d.symbol['display_present'] & ~1
    d.uc.hook_add(UC_HOOK_CODE, capture, begin=address, end=address)
    results = {}
    def draw(label, symbol='present_panel', arg=100):
        d.paint_stack()
        frames.clear()
        written.clear()
        assert d.call(symbol, arg, stack_top=main_sp[symbol])
        assert len(frames) == 1
        # 每页的三个 LCD 寻址命令后面紧跟 128 B，验证驱动确实同步送完栈中的位图。
        pos = 0
        for page in range(8):
            if page in (0, 1):
                assert written[pos] == 0x40
                pos += 1
            assert written[pos] == 0xb0 + page
            pos += 3
            assert bytes(written[pos:pos+128]) == frames[0][page*128:(page+1)*128]
            pos += 128
        assert len(written) == pos
        results[label] = d.stack_watermark()

    for mode in (0, 1, 2, 3):
        nor[0x13017] = mode
        if mode == 1:
            nor[0x130f8:0x13108] = '中英文UV-K10'.encode('gb2312').ljust(16, b'\0')
        if mode == 3:
            nor[0x45000:0x45008] = struct.pack('<IHH', 0x9abc5a5a, 1024, 0)
            nor[0x45008:0x45408] = bytes(range(256))*4
        draw(('solid', 'welcome', 'voltage', 'bitmap')[mode], 'present_startup', FRAME)
    draw('home')
    d.call('panel_key', 17, 100)
    draw('shortcuts')
    d.call('panel_key_long', 17, 1400)
    draw('menu_groups')
    d.call('panel_key', 17, 1500)
    draw('menu_items')
    d.call('panel_key', 17, 1600)
    draw('menu_edit')
    for key in (18,18,13,17,12,12,17,9,9,9):
        d.call('panel_key',key,1700)
    assert d.call('memory_menu_active')
    draw('channel_save_confirm')
    d.call('panel_ptt')
    assert not d.call('factory_menu_active') and not d.call('memory_menu_active')
    d.call('panel_key',17,1705)
    d.call('panel_key_long',17,2985)
    for key in (*([13]*5),17,*([13]*11),17,17):
        d.call('panel_key',key,2990)
    draw('contact_name',arg=2990)
    d.call('panel_key',17,2992)
    draw('contact_number',arg=2992)
    d.call('panel_ptt')
    d.write32(0x4002105c, 0x8103)
    d.write32(0x40002804, 0x28)
    d.call('panel_key',17,2993)
    d.call('panel_key_long',17,4273)
    # 首个分类往上一步到主机信息，越过用户名和两行欢迎词。
    for key in (12,17,13,13,13,17,2,0,2,4):
        d.call('panel_key',key,4274)
    draw('rtc_date_entry',arg=4274)
    for key in (0,2,2,9,17,2,3):
        d.call('panel_key',key,4275)
    draw('rtc_time_entry',arg=4275)
    d.call('panel_ptt')
    if 'receiver_draw_position' in d.symbol:
        d.call('panel_key',17,1710)
        d.call('panel_key_long',17,2990)
        for key in (12,12,17,13,17):
            d.call('panel_key',key,3000)
        assert d.call('receiver_background_position',1,3000)
        d.nmea('GPRMC,123519,A,4807.038,N,01131.000,E,022.4,084.4,230324,,,A',3010)
        draw('accessory_gps_fix',arg=3020)
        d.call('panel_ptt')
        assert d.call('receiver_background_position',0,3030)
    if 'aprs_draw_packet' in d.symbol:
        d.call('panel_key',17,3050)
        d.call('panel_key_long',17,4330)
        for key in (12,12,12,17,12,12,17):
            d.call('panel_key',key,4340)
        draw('aprs_filter',arg=4350)
        for key in (18,12,17):
            d.call('panel_key',key,4360)
        draw('aprs_clear_confirm',arg=4360)
        for key in (18,12,17):
            d.call('panel_key',key,4365)
        observed = []
        addr = d.symbol['aprs_draw_packet'] & ~1
        hook = d.uc.hook_add(UC_HOOK_CODE,lambda *_: observed.append(True),begin=addr,end=addr)
        try:
            draw('aprs_saved_report',arg=4370)
        finally:
            d.uc.hook_del(hook)
        assert observed == [True]
        for key in (18,12,17):
            d.call('panel_key',key,4372)
        draw('aprs_preset_sms',arg=4372)
        for key in (18,*([12]*6),17,1,17):
            d.call('panel_key',key,4374)
        draw('aprs_fixed_latitude',arg=4374)
        d.call('panel_ptt')

    for name, symbol, mode, option in (
        ('spectrum', 'bk4829_begin_sweep', 1, 12500),
        ('gnss', 'receiver_set_tle', 2, 0),
        ('cw', 'morse', 3, 700 | (20 << 16)),
        ('ft8', 'on_ft8', 4, 192),
        ('aprs', 'aprs_position_frame', 9, 2),
    ):
        if symbol not in d.symbol:
            continue
        assert d.call('receiver_start', mode, 435000000, option, 2000) == 0, name
        if name == 'gnss':
            d.nmea('GPRMC,123519,A,4807.038,N,01131.000,E,022.4,084.4,230324,,,A', 2001)
        draw(name, arg=2010)
        assert d.call('receiver_stop')
    # 单测执行 ISR 的寄存器保存和实际 C 调用链，另列硬件异常入栈的 8 个寄存器及对齐。
    irq = {}
    d.paint_stack()
    d.call('SysTick_Handler')
    irq['SysTick'] = d.stack_watermark()
    if 'gnss_feed' in d.symbol:
        d.paint_stack()
        for status in (0, 0x20, 0x28):
            d.write32(0x40013800, status)
            d.write32(0x40013804, ord('$'))
            d.call('USART1_IRQHandler')
        irq['USART1'] = d.stack_watermark()
    if 'aprs_position_frame' in d.symbol:
        timed = aprs_panel(elf, 'complete')
        assert timed.read32(0x40014400)
        timed.paint_stack()
        for _ in range(4000):
            timed.write32(0x40014410, 1)
            timed.call('TIM16_IRQHandler')
            if not timed.read32(0x40014400):
                break
        assert not timed.read32(0x40014400)
        irq['TIM16'] = timed.stack_watermark()
    reserved = d.symbol['_stack_size']
    nested = sum(depth + 36 for depth in irq.values())
    assert max(results.values()) + nested <= reserved
    return {'nor_snapshot_sha256': NOR_HASH, 'main_bytes_at_draw_entry':
            {name: STACK_TOP-sp for name, sp in main_sp.items()},
            'stack_bytes_including_main': results, 'maximum_measured_bytes': max(results.values()),
            'stack_reservation_bytes': reserved, 'unallocated_sram_bytes':
            d.symbol['_stack_bottom'] - d.symbol['_ram_used_end'], 'lcd_payload_bytes_per_frame': 1024,
            'irq_software_stack_bytes': irq, 'all_measured_irqs_plus_exception_frames_bytes': nested}


if __name__ == '__main__':
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('elf', type=Path)
    p.add_argument('nor', type=Path)
    args = p.parse_args()
    nor = bytearray(args.nor.read_bytes())
    assert hashlib.sha256(nor).hexdigest() == NOR_HASH
    print(json.dumps(measure(args.elf, nor), indent=2))
