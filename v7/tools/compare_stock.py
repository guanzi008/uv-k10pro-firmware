#!/usr/bin/env python3
"""用相同输入执行中文 8.01.49 与 v7 的接收代码，逐项核对可观察的结果。"""

import argparse
import hashlib
import json
from pathlib import Path
import struct

from unicorn import Uc, UC_ARCH_ARM, UC_HOOK_CODE, UC_MODE_MCLASS, UC_MODE_THUMB
from unicorn.arm_const import (
    UC_CPU_ARM_CORTEX_M0, UC_ARM_REG_LR, UC_ARM_REG_PC, UC_ARM_REG_R0,
    UC_ARM_REG_R1, UC_ARM_REG_R2, UC_ARM_REG_R4, UC_ARM_REG_R5, UC_ARM_REG_R6, UC_ARM_REG_R7,
    UC_ARM_REG_SP, UC_ARM_REG_XPSR,
)

from fwtool import unpack_firmware
from replay_arm import APP_BASE, FRAME, Lab, RETURN

STOCK_HASH = '5f548e8be22ae5547e542a571dc3acfb164f77772abc9222db34072bcdec42d3'
STACK = 0x20003e00
STATE = 0x20001000
POINTER = 0x20001200
AUDIO_REGS = (0x31, 0x51, 0x24, 0x52, 0x42, 0x2a, 0x2b, 0x2f, 0x3d, 0x47)
CHANNEL_HZ, VFO_HZ = 145525000, 145612500


class Stock:
    """只替换原厂三线寄存器读写边界，分支、查表和位运算执行原指令。"""

    def __init__(self, raw):
        self.uc = uc = Uc(UC_ARCH_ARM, UC_MODE_THUMB | UC_MODE_MCLASS)
        uc.ctl_set_cpu_model(UC_CPU_ARM_CORTEX_M0)
        uc.mem_map(0x08000000, 0x20000)
        uc.mem_write(APP_BASE, raw)
        uc.mem_map(0x20000000, 0x4000)
        uc.mem_map(RETURN, 0x1000)
        self.radio = {}
        self.writes = []
        self.stop_pc = RETURN
        # 各段相接且会反复运行。同一地址有时是入口，有时是终点。
        uc.hook_add(UC_HOOK_CODE, self.check_end)
        for address, hook in ((0x08018934, self.read), (0x08019030, self.write)):
            uc.hook_add(UC_HOOK_CODE, hook, begin=address, end=address)
        uc.hook_add(UC_HOOK_CODE, self.read_settings, begin=0x08019cd0, end=0x08019cd0)

    def check_end(self, uc, address, _size, _context):
        if address == self.stop_pc:
            uc.emu_stop()

    def read_settings(self, uc, _address, _size, _context):
        start, dest, length = (uc.reg_read(reg) for reg in (UC_ARM_REG_R0, UC_ARM_REG_R1, UC_ARM_REG_R2))
        require_equal('原厂 NOR 设置窗口', (0x13000, 0x128), (start, length))
        block = bytearray(length)
        struct.pack_into('<H', block, 0x32, self.offset_input)
        uc.mem_write(dest, bytes(block))
        uc.reg_write(UC_ARM_REG_PC, uc.reg_read(UC_ARM_REG_LR))

    def load_cw_offset(self, raw_offset):
        self.offset_input = raw_offset
        self.run(0x0800f7f2, 0x0800fa9a, ((UC_ARM_REG_R4, STATE), (UC_ARM_REG_R5, 0),
                                          (UC_ARM_REG_R6, 1), (UC_ARM_REG_R7, POINTER)))
        return struct.unpack('<H', self.uc.mem_read(0x2000241a, 2))[0]

    def tuned_hz(self, nominal_hz, mode):
        # 原厂运行时信道的 +0x58 指向接收参数块，其首字存放标称频率字。
        self.uc.mem_write(STATE + 0x58, struct.pack('<I', POINTER))
        self.uc.mem_write(POINTER, struct.pack('<I', nominal_hz // 10))
        self.uc.mem_write(STATE + 0x60 + 13, bytes([mode]))
        self.run(0x08006774, 0x080067c2, ((UC_ARM_REG_R6, STATE), (UC_ARM_REG_R4, STATE + 0x60)))
        return ((self.radio[0x39] << 16) | self.radio[0x38]) * 10

    def read(self, uc, _address, _size, _context):
        value = self.radio[uc.reg_read(UC_ARM_REG_R0)]
        uc.reg_write(UC_ARM_REG_R0, value)
        uc.reg_write(UC_ARM_REG_PC, uc.reg_read(UC_ARM_REG_LR))

    def write(self, uc, _address, _size, _context):
        reg = uc.reg_read(UC_ARM_REG_R0)
        value = uc.reg_read(UC_ARM_REG_R1)
        self.radio[reg] = value
        self.writes.append((reg, value))
        uc.reg_write(UC_ARM_REG_PC, uc.reg_read(UC_ARM_REG_LR))

    def run(self, entry, end=RETURN, registers=(), max_instructions=10000):
        uc = self.uc
        self.stop_pc = end
        uc.reg_write(UC_ARM_REG_XPSR, 1 << 24)
        uc.reg_write(UC_ARM_REG_SP, STACK)
        uc.reg_write(UC_ARM_REG_LR, RETURN | 1)
        for register, value in registers:
            uc.reg_write(register, value)
        uc.emu_start(entry | 1, end, count=max_instructions)
        if uc.reg_read(UC_ARM_REG_PC) != end:
            raise ValueError(f'原厂程序未到达核对点 0x{end:08x}')
        return uc.reg_read(UC_ARM_REG_R0)

    def step(self, raw_index):
        # 加载器 SP+4 是 64 B 信道记录，故 +18 对应记录的步进索引 +0x0e。
        self.uc.mem_write(STACK + 18, bytes([raw_index]))
        self.run(0x0800f02a, 0x0800f03e,
                 ((UC_ARM_REG_R4, STATE), (UC_ARM_REG_R6, STATE + 64)))
        return 10 * struct.unpack('<H', self.uc.mem_read(STATE + 64 + 32, 2))[0]

    def receive_profile(self, mode, bandwidth, seed):
        self.radio = {reg: seed for reg in AUDIO_REGS}
        self.radio[0x43] = seed
        # 与原厂装载器相同，record[0x0d] 复制到运行时信道 +13。
        self.uc.mem_write(STACK + 17, bytes([bandwidth]))
        self.run(0x0800f01e, 0x0800f02a, ((UC_ARM_REG_R4, STATE),))
        self.uc.mem_write(STATE + 0x60 + 13, bytes([mode]))
        self.uc.mem_write(POINTER, struct.pack('<I', STATE))
        self.run(0x08006740, 0x08006752, ((UC_ARM_REG_R6, STATE), (UC_ARM_REG_R4, STATE + 0x60)))
        # 接着执行主接收路径的检波和中频设置，再执行打开音频时的 AF 选择。
        self.run(0x080067c2, 0x080067e2, ((UC_ARM_REG_R4, STATE + 0x60),))
        # 无亚音的普通信道在公共检波初始化后另装 55.0 Hz 尾音检测。
        self.run(0x08006824, 0x08006832)
        self.run(0x080104a4, 0x080104b8, ((UC_ARM_REG_R7, POINTER),))
        return {reg: self.radio[reg] for reg in (*AUDIO_REGS, 0x43)}


class Candidate(Lab):
    """v7 实际执行三线 GPIO、信道解析与步进换算。信道读取使用模型 NOR。"""

    def __init__(self, elf, cw_offset=0xffff, vfo_mode=0):
        super().__init__(elf)
        self.offset = cw_offset
        self.record = bytearray(64)
        self.vfo = bytearray(64)
        struct.pack_into('<I', self.record, 0, CHANNEL_HZ // 10)
        struct.pack_into('<I', self.vfo, 0, VFO_HZ // 10)
        self.vfo[0x0e] = 9  # 145.6125 MHz 是 12.5 kHz 网格上的 VFO。
        self.vfo[0x15] = vfo_mode
        if self.call('bk4829_probe') != 1:
            raise ValueError('v7 无法识别回放中的 BK4829')
        self.call('panel_init')

    def read_nor(self, uc, address, size, context):
        nor_addr, dest, length = (uc.reg_read(r) for r in
                                  (UC_ARM_REG_R0, UC_ARM_REG_R1, UC_ARM_REG_R2))
        if nor_addr == 0x11000:
            data = bytes([2]) + b'\xff' * (length - 1)
        elif (nor_addr, length) == (0, 64):
            data = bytes(self.record)
        elif (nor_addr, length) == (0x10100, 64):
            data = bytes(self.vfo)
        elif (nor_addr, length) == (0x13032, 2):
            if self.offset is None:
                uc.reg_write(UC_ARM_REG_R0, 0)
                self.skip_delay(uc, address, size, context)
                return
            data = struct.pack('<H', self.offset)
        elif nor_addr + length <= 0x400000:
            data = b'\xff' * length
        else:
            raise ValueError(f'意外的模型 NOR 读取 0x{nor_addr:x} + {length}')
        uc.mem_write(dest, data)
        uc.reg_write(UC_ARM_REG_R0, 1)
        self.skip_delay(uc, address, size, context)

    def step(self, raw_index):
        self.record[0x0e] = raw_index
        if self.call('channels_read', 0, FRAME) != 1:
            raise ValueError(f'v7 拒绝步进索引 {raw_index} 的有效信道')
        return self.read32(FRAME + 4)

    def receive_profile(self, mode, bandwidth, seed):
        self.record[0x0d] = bandwidth
        self.record[0x15] = mode
        # 回到 VFO 后重新选 CH001，使 NOR 解析、模式映射和带宽切换均经过正式入口。
        for key in (17, 7):
            self.call('panel_key', key, 100)
        regs = (*AUDIO_REGS, 0x43)
        self.rf_register.update(dict.fromkeys(regs, seed))
        for key in (17, 6):
            self.call('panel_key', key, 110)
        return {reg: self.rf_register[reg] for reg in regs}


def require_equal(label, expected, actual):
    if actual != expected:
        raise ValueError(f'{label} 差异，原厂 {expected!r}，v7 {actual!r}')


def compare_cw_offset(stock, elf):
    records = []
    for raw_offset in (0, 399, 400, 409, 410, 799, 800, 1499, 1500, 1501, 65535):
        setting = stock.load_cw_offset(raw_offset)
        v7 = Candidate(elf, raw_offset, vfo_mode=3)
        vfo_hz = stock.tuned_hz(VFO_HZ, 3)
        require_equal(f'CW VFO 频偏字段 {raw_offset}', vfo_hz, v7.freq)
        for mode in range(4):
            v7.receive_profile(mode, 0, 0)
            require_equal(f'模式 {mode} 信道频偏字段 {raw_offset}', stock.tuned_hz(CHANNEL_HZ, mode), v7.freq)
        records.append({'nor_value_hz': raw_offset, 'stock_loaded_hz': setting,
                        'cw_vfo_rf_hz': vfo_hz, 'cw_channel_rf_hz': v7.freq})

    # 普通 VFO 面板已在 CW。连续 MENU→9 应依次经过 FM/AM/USB 并回到 CW。
    failed = Candidate(elf, None, vfo_mode=3)
    stock.load_cw_offset(65535)
    require_equal('NOR 读取失败的 CW 默认频偏', stock.tuned_hz(VFO_HZ, 3), failed.freq)
    for mode in range(4):
        for key in (17, 9):
            failed.call('panel_key', key, 120)
        require_equal(f'MENU 9 模式 {mode}', stock.tuned_hz(VFO_HZ, mode), failed.freq)
        require_equal(f'MENU 9 模式 {mode} 音频寄存器', stock.receive_profile(mode, 0, 0)[0x47],
                      failed.rf_register[0x47])

    # 扩展解码页入口始终接收面板上的标称频率，退出才恢复普通 CW 的偏移。
    extended = []
    for entry, linked in ((3, 'morse'), (4, 'on_ft8')):
        if linked not in failed.symbol:
            continue
        for key in (17, entry):
            failed.call('panel_key', key, 130)
        require_equal(f'扩展工具 {entry} 入口', entry, failed.uc.mem_read(failed.symbol['mode'], 1)[0])
        require_equal('扩展 CW/FT8 调谐', VFO_HZ, failed.freq)
        failed.call('panel_key', 18, 140)
        require_equal('工具退出恢复 CW 偏移', stock.tuned_hz(VFO_HZ, 3), failed.freq)
        extended.append(entry)
    return {'stock_pc': ['0x0800F7F2..0x0800FA9A', '0x08006774..0x080067C2'],
            'vfo_nominal_hz': VFO_HZ, 'channel_nominal_hz': CHANNEL_HZ,
            'cases': records, 'decoder_menu_keys_checked': extended,
            'nor_read_failure_rf_hz': failed.freq}


def compare(stock, v7, raw):
    stock_steps = []
    for index in range(256):
        step = stock.step(index)
        require_equal(f'信道步进索引 {index}', step, v7.step(index))
        if index < 13:
            stock_steps.append(step)

    # 直接使用原厂两张表生成边界，并让原厂函数和 v7 函数各自分类。
    starts = struct.unpack_from('<7I', raw, 0x0801edb0 - APP_BASE)
    ends = struct.unpack_from('<7I', raw, 0x0801edcc - APP_BASE)
    probes = {0, 1800000, 84000000, 130000000}
    for low, high in zip(starts, ends):
        probes.update((low - 1, low, low + 1, (low + high) // 2, high - 1, high, high + 1))
    if 'bk4829_stock_band' in v7.symbol:
        for units in sorted(probes):
            band = stock.run(0x08005834, registers=((UC_ARM_REG_R0, units),))
            require_equal(f'频段 {units * 10} Hz', band, v7.call('bk4829_stock_band', units * 10))
        bands = {'stock_pc': '0x08005834', 'frequencies_compared': len(probes), 'boundary_unit_hz': 10}
    elif 'bk4829_begin_sweep' not in v7.symbol:
        bands = {'frequencies_compared': 0, 'reason': 'BK spectrum and its band lookup were not linked'}
    else:
        raise ValueError('所选 v7 频谱配置缺少频段函数 bk4829_stock_band')

    modes = {}
    bandwidths = {}
    patterns = (0, 0x33ad, 0xffff)
    width_bytes = (0, 1, 2, 255)
    stock.load_cw_offset(0xffff)
    for mode, label in enumerate(('FM', 'AM', 'USB', 'CW')):
        bandwidths[label] = []
        for width in width_bytes:
            for seed in patterns:
                expected = stock.receive_profile(mode, width, seed)
                actual = v7.receive_profile(mode, width, seed)
                require_equal(f'{label} CH001 接收频率', stock.tuned_hz(CHANNEL_HZ, mode), v7.freq)
                for reg, bits in expected.items():
                    require_equal(f'{label} 带宽字节 {width} 初值 0x{seed:04x} REG{reg:02X}', bits, actual[reg])
                if seed == 0x33ad:
                    bandwidths[label].append(f'{expected[0x43]:04X}')
                    if width == 0:
                        modes[label] = {f'{reg:02X}': f'{expected[reg]:04X}' for reg in AUDIO_REGS}

    # 两份代码只在 REG38/39 的调谐分字及 REG30 的接收重启上做有序比较。
    rf_cases = (145525000, 145537500, 435075000, 435087500)
    for hz in rf_cases:
        stock.writes.clear()
        stock.run(0x080189e0, registers=((UC_ARM_REG_R0, hz // 10),))
        v7.rf_writes.clear()
        require_equal('接收调谐成功', 1, v7.call('bk4829_tune_rx_hz', hz))
        writes = [pair for pair in v7.rf_writes if pair[0] in (0x38, 0x39, 0x30)]
        require_equal(f'调谐 {hz} Hz', stock.writes, writes)

    return {
        'channel_step': {'stock_pc': '0x0800F02A..0x0800F03E', 'byte_inputs_compared': 256,
                         'valid_hz': stock_steps, 'fallback_hz': stock.step(255)},
        'stock_band': bands,
        'demodulation': {'stock_pc': ['0x080067C2..0x080067E2', '0x08006824..0x08006832',
                                       '0x080104A4..0x080104B8'],
                         'compared_registers': len(AUDIO_REGS), 'initial_patterns': list(patterns),
                         'registers_at_0x33ad': modes},
        'rx_bandwidth': {'stock_pc': ['0x0800F01E..0x0800F02A', '0x08006740..0x08006752'],
                         'channel_byte_0x0d': width_bytes, 'reg43_in_input_order': bandwidths},
        'rx_tuning': {'stock_pc': '0x080189E0', 'frequency_hz': rf_cases,
                      'compared_write_registers': ['38', '39', '30', '30']},
    }


def find_menu_text(raw):
    # 静态文本只用作后续寻找调用点的线索，单凭字符串无法证明功能已执行。
    labels = ('宽带', '窄带', '信道名称', '收音机', '卫星', '定位', '蓝牙',
              'APRS', 'DTMF', '5TONE', 'VOX', 'SSB', 'CW', 'RMC', 'GGA', 'GSV')
    result = {}
    for label in labels:
        offset = raw.find(label.encode('gb2312'))
        if offset < 0:
            raise ValueError(f'指定原厂样本中未找到文本 {label}')
        result[label] = f'0x{APP_BASE + offset:08X}'
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('stock', type=Path, help='原厂中文 8.01.49 升级包')
    parser.add_argument('elf', type=Path, help='从当前 v7 源码构建的 ELF')
    args = parser.parse_args()
    try:
        container = args.stock.read_bytes()
        image = unpack_firmware(container)
        digest = hashlib.sha256(image.raw).hexdigest()
        if digest != STOCK_HASH:
            raise ValueError(f'原厂对照地址只适用于中文 8.01.49，实际 SHA-256 {digest}')
        stock = Stock(image.raw)
        checks = compare(stock, Candidate(args.elf), image.raw)
        checks['cw_offset'] = compare_cw_offset(stock, args.elf)
    except (ValueError, OSError, KeyError) as error:
        parser.exit(1, f'compare_stock: {error}\n')
    print(json.dumps({'stock_version': image.version, 'container_sha256': hashlib.sha256(container).hexdigest(),
                      'raw_sha256': digest, 'raw_bytes': len(image.raw), 'checks': checks,
                      'stock_text_first_occurrence': find_menu_text(image.raw)}, indent=2, ensure_ascii=False))


if __name__ == '__main__':
    main()
