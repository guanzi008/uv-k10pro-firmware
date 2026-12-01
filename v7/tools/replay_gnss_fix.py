#!/usr/bin/env python3
"""对照中文 8.01.49 的 GSA/GGA 状态交接与 RMC 航速、真航向。"""

import argparse
import hashlib
import json
from pathlib import Path
import struct

from unicorn import UC_HOOK_CODE, UC_HOOK_MEM_WRITE
from unicorn.arm_const import UC_ARM_REG_LR, UC_ARM_REG_PC, UC_ARM_REG_R0, UC_ARM_REG_R1, UC_ARM_REG_R2, UC_ARM_REG_R3

from compare_stock import STATE, STOCK_HASH, Stock
from fwtool import unpack_firmware
from replay_arm import Lab, USART, nmea_sentence


class NavigationPage(Lab):
    def __init__(self, elf):
        super().__init__(elf)
        self.rows = {}
        addr = self.symbol['frontpanel_draw_text_at'] & ~1
        self.uc.hook_add(UC_HOOK_CODE, self.draw_text, begin=addr, end=addr)
        assert self.call('receiver_start', 2, 435000000, 0, 10) == 0

    def draw_text(self, uc, _addr, _size, _ctx):
        page, column, pointer = (uc.reg_read(reg) for reg in (UC_ARM_REG_R1, UC_ARM_REG_R2, UC_ARM_REG_R3))
        self.rows[page, column] = bytes(uc.mem_read(pointer, 32)).split(b'\0')[0].decode('ascii')

    def navigation(self, now):
        self.rows.clear()
        self.frame(now)
        return [self.rows[2, x] for x in (0, 24, 78) if (2, x) in self.rows]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('stock', type=Path)
    parser.add_argument('elf', type=Path)
    parser.add_argument('--screen', type=Path, help='保存首次取得二维定位时的 LCD 帧')
    args = parser.parse_args()
    raw = unpack_firmware(args.stock.read_bytes()).raw
    if hashlib.sha256(raw).hexdigest() != STOCK_HASH:
        parser.error('本回放的地址对应中文 8.01.49')
    stock = Stock(raw)
    panel = NavigationPage(args.elf)
    fix = 'GNGGA,123530.00,4807.038,N,01131.000,E,1,08,0.9,545.4,M,46.9,M,,'
    rmc = 'GNRMC,123530.00,A,4807.038,N,01131.000,E,{},{},291124,,,A'
    gsa = 'GPGSA,A,{},03,11,,,,,,,,,,,1.6,0.9,1.3'

    def original(payload):
        stock.uc.mem_write(STATE, nmea_sentence(payload) + b'\0')
        stock.run(0x08019670, registers=[(UC_ARM_REG_R0, STATE)], max_instructions=50000)

    # 每条语句完成后分别观察原厂的公开状态与 v7 的真实 LCD 绘制。
    cases = [
        (gsa.format(1), 1, False), (rmc.format('13.99', '215.75'), 1, False),
        (gsa.format(2), 1, False), (rmc.format('13.99', '215.75'), 1, False),
        (fix, 2, False), (rmc.format('13.99', '215.75'), 2, True),
        (gsa.format(3), 2, True), (fix, 3, True),
        (rmc.format('0.99', '359.99'), 3, True), (gsa.format(1), 1, False),
        (rmc.format('20.5', '104.3'), 1, False),
    ]
    results = []
    for i, (payload, dimension, visible) in enumerate(cases):
        now = 100 + i * 50
        original(payload)
        panel.nmea(payload, now)
        published = stock.uc.mem_read(0x200022ee, 1)[0]
        speed, course = struct.unpack('<HH', stock.uc.mem_read(0x200022fc, 4))
        labels = panel.navigation(now)
        assert published == dimension and (visible == ((5, 0) in panel.rows))
        assert labels == ([f'{published}D', f'{speed}KT', f'{course}DEG'] if visible else [])
        results.append({'sentence': payload[:5], 'stock_dimension': published,
                        'stock_motion': [speed, course], 'v7_navigation_row': labels})
        if args.screen and visible and payload.startswith('GNRMC') and dimension == 2:
            panel.draw(now, args.screen)

    # 原厂首次 GSV 通知定位模块调整输出，保留最后的 CR/LF。
    commands = []
    def capture(uc, _addr, _size, _ctx):
        length = uc.reg_read(UC_ARM_REG_R1)
        commands.append(bytes(uc.mem_read(uc.reg_read(UC_ARM_REG_R0), length)))
        uc.reg_write(UC_ARM_REG_PC, uc.reg_read(UC_ARM_REG_LR))
    stock.uc.hook_add(UC_HOOK_CODE, capture, begin=0x0801af7c, end=0x0801af7c)
    for _ in range(2):
        original('GPGSV,1,1,01,03,20,120,36')
    assert len(commands) == 1 and commands[0] == nmea_sentence('PCAS03,1,1,1,0,1,1,1,1')
    data = bytearray()
    def transmitted(uc, _event, _address, _size, value, _ctx):
        data.append(value)
        # 正在移位时 TC 清零，下一轮独立模拟字节已发完。
        panel.write32(USART, 0)
    panel.uc.hook_add(UC_HOOK_MEM_WRITE, transmitted, begin=USART + 4, end=USART + 4)
    gpio = 0x50000000
    gpio_masks = {0: 3 << 18, 4: 1 << 9, 8: 3 << 18, 12: 3 << 18, 36: 15 << 4}
    for offset, value in ((0, 1 << 18), (4, 1 << 9), (8, 2 << 18), (12, 2 << 18), (36, 3 << 4)):
        panel.write32(gpio + offset, panel.read32(gpio + offset) | value)
    initial = {o: panel.read32(gpio + o) & mask for o, mask in gpio_masks.items()}
    def gpio_restored():
        return all(panel.read32(gpio + o) & mask == initial[o] for o, mask in gpio_masks.items())
    gsv = 'GPGSV,1,1,01,03,20,120,36'
    # 在检测到有效 GSV 以前，PA9 与 TE 保持上次的状态。
    malformed = nmea_sentence(gsv).replace(b',120,', b',121,')
    for byte in malformed:
        panel.write32(USART, 0x60)
        panel.write32(USART + 4, byte)
        panel.call('USART1_IRQHandler')
    panel.call('receiver_poll', 680)
    assert not data and gpio_restored() and not panel.read32(USART + 12) & 8
    panel.nmea(gsv, 700)
    assert panel.read32(USART + 12) & 8 and not data
    assert (panel.read32(gpio) >> 18) & 3 == 2 and (panel.read32(gpio + 36) >> 4) & 15 == 1
    def shift(now):
        panel.write32(USART, 0x40)
        panel.call('receiver_poll', now)
        panel.call('receiver_poll', now)  # 未发完时不得重复写 DR
    for i in range(len(commands[0]) + 1):
        shift(710 + i)
    panel.nmea(gsv, 780)
    shift(790)
    assert bytes(data) == commands[0] and gpio_restored() and not panel.read32(USART + 12) & 8
    # 退出会关闭模块。再次上电能重新配置，在半条指令中退出也能还原 GPIO。
    assert panel.call('receiver_stop')
    assert panel.call('receiver_start', 2, 435000000, 0, 800) == 0
    panel.nmea(gsv, 805)
    shift(810)
    assert panel.call('receiver_stop')
    assert data == commands[0] + b'$' and gpio_restored() and not panel.read32(USART + 12) & 8

    only_rmc = NavigationPage(args.elf)
    only_rmc.nmea(rmc.format('', ''), 100)
    assert not only_rmc.navigation(110) and (5, 0) in only_rmc.rows
    only_rmc.nmea(rmc.format('8.5', '70'), 200)
    assert only_rmc.navigation(210) == ['8KT', '70DEG']
    assert not only_rmc.navigation(3300) and (5, 0) not in only_rmc.rows
    only_rmc.nmea(rmc.format('8.5', '70'), 3400)
    only_rmc.nmea(gsa.format(2), 3450)
    assert not only_rmc.navigation(3460) and (5, 0) not in only_rmc.rows
    only_rmc.nmea(fix, 3500)
    assert not only_rmc.navigation(3510)
    only_rmc.nmea(rmc.format('8.5', '70'), 3550)
    assert only_rmc.navigation(3560) == ['2D', '8KT', '70DEG']
    print(json.dumps({'stock_sha256': STOCK_HASH, 'transitions': results,
                      'stock_module_commands_for_two_gsv': [commands[0].decode('ascii').strip()],
                      'v7_matching_usart_bytes': len(commands[0]), 'v7_rejects_bad_checksum': True,
                      'v7_tc_busy_and_gpio_restore_after_exit': True,
                      'v7_rmc_only_blank_fields_expiry_and_gsa_acquisition': True}, indent=2))


if __name__ == '__main__':
    main()
