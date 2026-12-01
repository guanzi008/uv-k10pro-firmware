#!/usr/bin/env python3
"""对照两个或多个 ARM 全功能 ELF 的星历、实际 FT8 录音和每次轮询时序。"""
import argparse
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import struct
from tempfile import TemporaryDirectory

from unicorn import UC_HOOK_CODE
from unicorn.arm_const import UC_ARM_REG_R1
from replay_arm import ADC_CR2, FRAME, Lab, tle_line
from compare_doppler_axes import calculate
from thumb_timing import compile_counter, Timing

TLE = (tle_line("1 06251U 62025E   06176.82412014  .00008885  00000-0  12808-3 0  398") +
       tle_line("2 06251  58.0579  54.0425 0030035 139.1568 221.1854 15.56387291  677"))
LOOK = struct.Struct('<5dIi')
NOMINAL = 435000000
ADC_REGS = (0x40014000, ADC_CR2, 0x40020008)
AGES = (-86401, -86400, -86399, 0, 172800, 1209599, 1209600, 1209601)
PCM = Path(__file__).resolve().parents[1] / 'tests' / 'ft8-1234-8k.pcm'


def digest(data):
    return hashlib.sha256(data).hexdigest()


def tle_input(lab):
    lab.uc.mem_write(FRAME + 0x400, TLE)
    return FRAME + 0x400, FRAME + 0x446


def orbit(lab, timer):
    assert lab.call('doppler_read_tle', *tle_input(lab), FRAME) == 1
    epoch, = struct.unpack('<d', lab.uc.mem_read(FRAME, 8))
    assert abs(epoch - 1151264803.980096) < 1e-5
    rows = []
    for age in AGES:
        # 同一副地面天线、重复三次同一轨道时刻，包括两侧边界各一秒。
        fix = struct.pack('<4d?7x', 31.23, 121.47, 39., epoch + age, True)
        trials = []
        for _ in range(3):
            lab.uc.mem_write(FRAME + 80, fix)
            lab.uc.mem_write(FRAME + 128, bytes([0xa5]) * LOOK.size)
            timer.reset()
            assert calculate(lab, FRAME, FRAME+80, NOMINAL, FRAME+128)
            trials.append((timer.measured, bytes(lab.uc.mem_read(FRAME+128, LOOK.size))))
        assert trials[0] == trials[1] == trials[2]
        (instructions, cycles), raw = trials[0]
        rows.append(dict(age_s=age, instructions=instructions, cycles_min=cycles,
                         look=list(LOOK.unpack(raw)), bytes_hex=raw.hex()))
    return rows


def rmc(epoch_seconds, position):
    utc = datetime.fromtimestamp(epoch_seconds, timezone.utc)
    return f"GNRMC,{utc:%H%M%S}.00,A,{position},0,0,{utc:%d%m%y},,,A"


def wire(lab, timer):
    timer.reset()
    assert lab.call('receiver_set_tle', *tle_input(lab))
    tle_load = timer.measured
    assert lab.call('receiver_start', 2, NOMINAL, 0, 500) == 0
    rows = []
    # 历元小数秒约 .980096。在相邻的两个 GNSS 整秒间跨越跟踪界线。
    # 两端分别选地平线上方的地点，使关闭跟踪只能由星历年龄触发。
    cases = ((-86401, '2000.000,N,02000.000,E', False), (-86400, '2000.000,N,02000.000,E', True),
             (0, '0000.000,N,15000.000,W', True), (1, '0000.000,N,15000.000,W', True),
             (1209599, '0800.000,S,13000.000,E', True), (1209600, '0800.000,S,13000.000,E', False))
    for index, (offset, position, follows) in enumerate(cases):
        now = 1500 + 1000 * index
        timer.reset()
        lab.nmea(rmc(1151264804 + offset, position), now)
        first = timer.measured
        # 分步版本把控制权交回主循环；后两次调用已经可以处理面板和 UART。
        parts = [first]
        for delay in (1, 2):
            timer.reset()
            lab.call('receiver_poll', now + delay)
            parts.append(timer.measured)
        assert bool(lab.uc.mem_read(lab.symbol['look_valid'], 1)[0])
        look = bytes(lab.uc.mem_read(lab.symbol['acquisition'], LOOK.size))
        _, elevation, _, _, age, hz, shift = LOOK.unpack(look)
        assert elevation > 0 and (lab.freq != NOMINAL) == follows and shift
        expected = ((hz + 5) // 10) * 10 if follows else NOMINAL
        assert lab.freq == expected and not any(lab.read32(a) & 1 for a in ADC_REGS)
        rows.append(dict(utc_s=1151264804 + offset, age_days=age, elevation_deg=elevation,
                         rf_hz=lab.freq, polls=parts, bytes_hex=look.hex()))
    lab.call('receiver_poll', now + 4000)
    assert lab.freq == NOMINAL
    assert lab.call('receiver_stop')
    return rows, tle_load


def ft8(lab, timer, recording):
    assert lab.call('receiver_start', 4, 28074000, 192, 8000) == 0
    lab.nmea('GPRMC,123530.00,A,4807.038,N,01131.000,E,0,0,291124,,,A', 9000)
    arrivals, messages = [], []
    decode_entry = next(name for name in ('ft8_rx_decode_serviced', 'ft8_rx_decode', 'ft8_service')
                        if name in lab.symbol)
    for name in (decode_entry, 'on_ft8'):
        address = lab.symbol[name] & ~1
        def enter(uc, *unused, name=name):
            if name == decode_entry:
                if name != 'ft8_service' or not arrivals:
                    arrivals.append([lab.read32(a) for a in ADC_REGS])
            else:
                data = uc.mem_read(uc.reg_read(UC_ARM_REG_R1), 47)
                hz8, ms, score, text = struct.unpack('<Iii35s', data)
                messages.append([hz8, ms, score, text.split(bytes(1))[0].decode()])
        lab.uc.hook_add(UC_HOOK_CODE, enter, begin=address, end=address)
    blocks = []
    for i, samples in enumerate(struct.iter_unpack('<96h', recording)):
        assert all(lab.read32(a) & 1 for a in ADC_REGS)
        timer.reset()
        lab.pcm(samples, 9000 + (i + 1) * 12)
        blocks.append(timer.measured)
    assert all(not lab.read32(a) for a in ADC_REGS) and arrivals == [[0, 0, 0]]
    text = bytes(lab.uc.mem_read(lab.symbol['ft8_text'], 35)).split(bytes(1))[0].decode()
    assert lab.read32(lab.symbol['ft8_count']) == len(messages) == 1
    assert messages[0][-1] == text == 'GJ0KYZ RK9AX MO05'
    # 下一个 15 s 时隙用新的有效 RMC 重新启动 ADC/DMA。
    lab.nmea('GPRMC,123545.00,A,4807.038,N,01131.000,E,0,0,291124,,,A', 24000)
    assert all(lab.read32(a) & 1 for a in ADC_REGS)
    assert lab.call('receiver_stop')
    counts, bounds = zip(*blocks[:-1])
    report = dict(capture_blocks=len(counts), min_capture_instructions=min(counts),
                  max_capture_instructions=max(counts), max_capture_cycles_min=max(bounds),
                  capture_instructions=sum(counts), capture_trace_sha256=digest(
                      b''.join(struct.pack('<QQ', *b) for b in blocks[:-1])),
                  final_block=blocks[-1], decoder_timer_adc_dma=arrivals[0],
                  messages=messages, next_slot_started=True)
    return report, counts


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('elf', type=Path, nargs='+')
    parser.add_argument('--require-split', action='store_true',
                        help='要求最后一个映像的实测各阶段周期下界都低于 10 ms')
    parser.add_argument('--pcm', type=Path, default=PCM)
    args = parser.parse_args()
    if len(args.elf) < 2:
        parser.error('至少传入基线及一个候选 ELF')
    recording = args.pcm.read_bytes()
    result = dict(clock_hz=48000000, keypad_period_ms=10, dma_block_ms=12, orbit_repetitions=3,
                  tle_sha256=digest(TLE), pcm_sha256=digest(recording), pcm_samples=len(recording)//2, builds=[])
    with TemporaryDirectory() as temporary:
        lib = compile_counter(temporary)
        for elf in args.elf:
            dev = Lab(elf)
            t = Timing(dev, lib)
            calculations = orbit(dev, t) if 'doppler_read_tle' in dev.symbol else None
            radio, load_time = wire(dev, t)
            audio, counts = ft8(dev, t, recording)
            direct = [r['bytes_hex'] for r in calculations] if calculations is not None else None
            observed = ([(r['rf_hz'], r['bytes_hex']) for r in radio], audio['messages'])
            if result['builds']:
                assert observed == reference
                if direct is not None and first_direct is not None:
                    assert direct == first_direct
            else:
                reference, first_counts, first_direct = observed, counts, direct
            result['builds'].append(dict(elf_sha256=digest(elf.read_bytes()), orbit=calculations, radio=radio,
                                         load_tle=load_time,
                                         ft8=audio, capture_blocks_matching_baseline=
                                         sum(a==b for a, b in zip(counts, first_counts))))
    if args.require_split:
        last = result['builds'][-1]
        assert last['load_tle'][1] < 480000
        assert all(cycles < 480000 for row in last['radio'] for _, cycles in row['polls'])
    print(json.dumps(result, indent=2))


if __name__ == '__main__':
    main()
