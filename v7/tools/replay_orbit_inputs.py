#!/usr/bin/env python3
"""从复位向量运行主循环，在轨道传播期间注入 PC13 和真正的 USART1 中断。"""
import argparse
import json
from pathlib import Path
import struct
from elftools.elf.elffile import ELFFile
from tempfile import TemporaryDirectory

from unicorn import UC_HOOK_CODE, UC_HOOK_MEM_READ, UC_HOOK_MEM_WRITE
from unicorn.arm_const import UC_ARM_REG_LR, UC_ARM_REG_PC, UC_ARM_REG_PRIMASK, UC_ARM_REG_R0, UC_ARM_REG_R1, UC_ARM_REG_SP

from compare_math_timing import TLE, NOMINAL, rmc, digest
from replay_arm import APP_BASE, FRAME, STACK_TOP, USART, Lab, nmea_sentence, tle_line
from compare_doppler_axes import calculate
from replay_boot_timing import ColdBoot
from replay_keypad import FirmwareKeys, ROWS, NONE
from thumb_timing import Timing, compile_counter

CYCLES_MS = 48000


class InputRun(ColdBoot):
    def replace(self, name, action):
        if name not in ('keypad_init', 'keypad_poll'):
            super().replace(name, action)

    def __init__(self, elf):
        super().__init__(elf, 'skip')
        self.rows, self.raw, self.ptt, self.waiting = set(), NONE, False, False
        self.key_samples = []
        self.lowest_stack = STACK_TOP
        self.uc.hook_add(UC_HOOK_MEM_WRITE, self.stack_write, begin=self.symbol['_stack_bottom'], end=STACK_TOP-1)
        self.nor[0xbff00:0xbff94] = b'KDP1' + struct.pack('<I', NOMINAL//10) + TLE
        self.tle_loads = 0
        address = self.symbol['receiver_set_tle'] & ~1
        self.uc.hook_add(UC_HOOK_CODE, self.boot_tle, begin=address, end=address)
        self.pulse = (0, 0)
        with elf.open("rb") as stream:
            self.ring = ELFFile(stream).get_section_by_name(".symtab").get_symbol_by_name("queue")[0]["st_size"]
        self.timer = None
        for port in {p for p, _ in ROWS}:
            for offset in (0x18, 0x28):
                self.uc.hook_add(UC_HOOK_MEM_WRITE, self.row, begin=port+offset, end=port+offset)
        addr = 0x50000810
        self.uc.hook_add(UC_HOOK_MEM_READ, self.pc13, begin=addr, end=addr)
        for addr in (0x50000010, 0x50000410):
            self.uc.hook_add(UC_HOOK_MEM_READ, self.columns, begin=addr, end=addr)
        self.in_keypad = False
        address = self.symbol['keypad_poll'] & ~1
        self.uc.hook_add(UC_HOOK_CODE, self.key_begin, begin=address, end=address)
        self.key_return = 0

    def stack_write(self, uc, access, address, size, value, ctx):
        self.lowest_stack = min(self.lowest_stack, address)

    def boot_tle(self, *_):
        self.tle_loads += 1

    def key_begin(self, uc, *_):
        self.in_keypad = True
        if not self.key_return:
            self.key_return = uc.reg_read(UC_ARM_REG_LR) & ~1
            uc.hook_add(UC_HOOK_CODE, self.key_end, begin=self.key_return, end=self.key_return)

    def key_end(self, *_):
        self.in_keypad = False

    def row(self, *args):
        FirmwareKeys.row(self, *args)

    def columns(self, *args):
        if self.in_keypad:
            FirmwareKeys.columns(self, *args)

    def pc13(self, *args):
        if self.timer:
            ms = self.timer.cycles / CYCLES_MS
            self.ptt = self.pulse[0] <= ms < self.pulse[1]
            if self.in_keypad:
                self.key_samples.append([round(ms, 3), self.ptt])
        FirmwareKeys.columns(self, *args)

    def idle(self):
        self.waiting = True
        self.uc.emu_stop()
        return 0

    def call_paused(self, name, *args):
        saved = self.uc.context_save()
        sp = self.uc.reg_read(UC_ARM_REG_SP)
        result = self.call(name, *args, stack_top=(sp-32) & ~7)
        self.uc.context_restore(saved)
        return result

    def queue(self, value):
        self.write32(USART, 0x20)
        self.write32(USART+4, value)
        self.call_paused('USART1_IRQHandler')
        self.write32(USART, 0)

    def fill(self):
        rd = self.uc.mem_read(self.symbol['gnss_rd'], 1)[0]
        wr = self.uc.mem_read(self.symbol['gnss_wr'], 1)[0]
        return (wr-rd) % self.ring

    def record(self, library, baud, pulse, stream):
        # 先运行原 Reset_Handler、GPIO 和键盘初始化，到第一次 WFI 再设置接收实验条件。
        self.uc.emu_start(self.read32(APP_BASE+4), 0, timeout=5000000, count=5000000)
        assert self.waiting
        assert self.tle_loads == 1
        assert self.call_paused('receiver_start', 2, NOMINAL, 0, 0) == 0
        if baud != 9600:
            # 使用固件实际的探测切换函数；开始已锁定的单一波特率，避免混入探测时间。
            self.call_paused('gnss_baud', baud)
        assert abs(48000000 / self.read32(USART+8) - baud) < baud / 500
        initial = nmea_sentence(rmc(1151264804, '0000.000,N,15000.000,W'))
        for char in initial:
            self.queue(char)
        assert self.fill() == len(initial)
        self.timer = Timing(self, library)
        self.pulse = pulse
        # 清一次初始化积压；从现在起使用表 3-1 保守周期时钟，WFI 到下一 1ms tick。
        self.waiting = False
        self.timer.reset()
        arrivals = [(int(CYCLES_MS + (i+1)*48000000*10/baud), b) for i,b in enumerate(stream)]
        peak = dropped = received = 0
        captures = []
        now = 0
        until = CYCLES_MS * (100 if baud == 9600 else 80)
        next_tick = CYCLES_MS
        while now < until:
            next_uart = arrivals[received][0] if received < len(arrivals) else until
            deadline = min(next_tick, next_uart, until)
            if not self.waiting:
                self.timer.deadline = deadline
                pc = self.uc.reg_read(UC_ARM_REG_PC)
                self.uc.emu_start(pc | 1, 0, timeout=5000000, count=2500000)
                self.timer.deadline = 0
            if self.waiting and self.timer.cycles < deadline:
                self.timer.cycles = deadline
            now = self.timer.cycles
            if now >= next_tick:
                self.write32(self.symbol['milliseconds'], next_tick // CYCLES_MS)
                self.ms = next_tick // CYCLES_MS
                next_tick += CYCLES_MS
                self.waiting = False
            if now >= next_uart and received < len(arrivals):
                assert not self.uc.reg_read(UC_ARM_REG_PRIMASK)
                if self.read32(USART+0x0c) & (1 << 5):
                    prev = self.fill()
                    self.queue(arrivals[received][1])
                    after = self.fill()
                    dropped += after == prev
                    peak = max(peak, after)
                received += 1
                self.waiting = False
            if self.uc.mem_read(self.symbol["mode"], 1)[0] == 2 and self.freq != NOMINAL and not captures:
                captures.append([round(now/CYCLES_MS,3),self.freq])
            now = self.timer.cycles
        assert received == len(arrivals) and self.key_samples
        assert not any(reg == 0x33 and value & 0x20 for reg,value in self.rf_writes)
        # GNSS 解析结果来自 firmware 的 gnss_snapshot；关页时会按正常生命周期清空。
        self.write32(self.symbol['milliseconds'], self.ms)
        valid = self.snapshot_position(self.ms, FRAME, paused=True)
        last_utc = None
        if valid:
            last_utc = struct.unpack('<4d', self.uc.mem_read(FRAME, 32))[-1]
        return dict(baud=baud, pulse_ms=pulse, keypad_pc13=self.key_samples, uart_bytes=received,
                    uart_ring_peak=peak, uart_dropped=dropped, first_tune=captures, latest_utc=last_utc,
                    stack_bytes=STACK_TOP-self.lowest_stack,
                    rx_mode=self.uc.mem_read(self.symbol['mode'], 1)[0], pa_ever_on=False)


def stage_lifecycle(path):
    lab = Lab(path)
    if 'orbit_ready' not in lab.symbol:
        return None
    lines = FRAME+0x400, FRAME+0x446
    lab.uc.mem_write(lines[0], TLE)
    assert lab.call('receiver_set_tle', *lines)
    assert lab.call('receiver_start', 2, NOMINAL, 0, 500) == 0
    fix = rmc(1151264804, '0000.000,N,15000.000,W')
    lab.nmea(fix, 1500)
    # 在传播完成和接收机改变频率之间，插入真实的 RMC 失锁语句。
    lab.nmea('GNRMC,194644.00,V,,,,,,,250606,,,N', 1501)
    assert lab.freq == NOMINAL and not lab.uc.mem_read(lab.symbol['look_valid'], 1)[0]
    lab.nmea(fix, 2500)
    lab.call('receiver_poll', 2501)
    assert lab.freq == 435004360
    # 旧快照在3秒边界传播、下一毫秒做观测时已经过期。
    lab.call('receiver_poll', 5500)
    lab.call('receiver_poll', 5501)
    assert lab.freq == NOMINAL and not lab.uc.mem_read(lab.symbol['look_valid'], 1)[0]
    lab.nmea(fix, 6500)
    broken = bytearray(TLE)
    broken[68] = ord('X')
    lab.uc.mem_write(lines[0], bytes(broken))
    assert not lab.call('receiver_set_tle', *lines)
    lab.call('receiver_poll', 6501)
    assert lab.freq == 435004360
    lab.nmea(fix, 7500)
    new_lines = TLE[:70] + tle_line('2 06251  58.0579  54.0425 0030035 139.1568 121.1854 15.56387291  677')
    lab.uc.mem_write(lines[0], new_lines)
    assert lab.call('receiver_set_tle', *lines)
    lab.call('receiver_poll', 7501)
    lab.call('receiver_poll', 7502)
    assert lab.uc.mem_read(lab.symbol['look_valid'], 1)[0]
    observed = bytes(lab.uc.mem_read(lab.symbol['acquisition'], 48))
    if 'doppler_read_tle' in lab.symbol:
        assert lab.call('doppler_read_tle', *lines, FRAME)
        assert lab.snapshot_position(7501, FRAME+80)
        assert calculate(lab, FRAME, FRAME+80, NOMINAL, FRAME+128)
        assert observed == lab.uc.mem_read(FRAME+128, 48)
    assert lab.freq == NOMINAL
    lab.nmea(fix, 8501)
    assert lab.call('receiver_start', 4, 28074000, 192, 8501) == 0
    assert lab.call('receiver_stop')
    lab.uc.mem_write(lines[0], TLE)
    assert lab.call('receiver_set_tle', *lines)
    assert lab.call('receiver_start', 2, NOMINAL, 0, 0xffffff00) == 0
    lab.nmea(fix, 0xffffffff)
    lab.call('receiver_poll', 0)
    assert lab.freq == 435004360 and lab.call('receiver_stop')
    return dict(events=['lost_fix_mid_update', 'expiry_mid_update', 'bad_tle_preserves_pending',
                        'new_tle_abandons_pending', 'change_page_and_return', 'millisecond_wrap'],
                revised_tle_observation_hex=observed.hex())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('elf', type=Path, nargs='+')
    parser.add_argument('--require-split', action='store_true',
                        help='要求最后一个 ELF 通过高速串口保全和跨越 10ms 的短触输入')
    args = parser.parse_args()
    location = '0000.000,N,15000.000,W'
    # 持续9600、一条可校验RMC，另以能探测到的115200测试背靠背合法句子。
    normal = nmea_sentence(rmc(1151264805, location))
    burst = normal + nmea_sentence(rmc(1151264806, location)) + nmea_sentence(rmc(1151264807, location))
    with TemporaryDirectory() as tmp:
        lib = compile_counter(tmp)
        report = []
        for path in args.elf:
            cases = []
            for baud, pulse, data in [(9600, (0,0), normal), (9600, (10,13), normal),
                                      (9600, (13,15), normal), (9600, (10,65), normal), (115200, (0,0), burst)]:
                cases.append(InputRun(path).record(lib, baud, pulse, data))
            report.append(dict(elf_sha256=digest(path.read_bytes()), cases=cases, lifecycle=stage_lifecycle(path)))
            if report[0]['lifecycle'] and report[-1]['lifecycle']:
                assert report[-1]['lifecycle'] == report[0]['lifecycle']
    if args.require_split:
        quiet, near_ten, _, held, burst_result = report[-1]['cases']
        assert quiet['rx_mode'] == 2 and 1151264805 <= quiet['latest_utc'] < 1151264806
        assert near_ten['rx_mode'] == held['rx_mode'] == 0
        assert burst_result['uart_dropped'] == 0 and 1151264807 <= burst_result['latest_utc'] < 1151264808
    print(json.dumps(report, indent=2))


if __name__ == '__main__':
    main()
