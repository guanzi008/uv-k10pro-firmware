#!/usr/bin/env python3
"""用相同 NOR、导航/短信和空口输入回放原厂与 v7 的 APRS 全链路。"""
import argparse
import hashlib
import json
import math
from pathlib import Path
import random
import struct

from unicorn import UC_HOOK_CODE
from unicorn.arm_const import (UC_ARM_REG_LR, UC_ARM_REG_PC, UC_ARM_REG_R0, UC_ARM_REG_R1,
                               UC_ARM_REG_R2, UC_ARM_REG_R3, UC_ARM_REG_SP, UC_ARM_REG_XPSR)

from compare_stock import STACK, STOCK_HASH
from fwtool import unpack_firmware
from replay_arm import FRAME, RETURN, nmea_sentence
from replay_squelch import StockSquelch
from replay_voice_tx import DeviceTx, codeplug
from replay_watch import FactoryWatch

R = (UC_ARM_REG_R0, UC_ARM_REG_R1, UC_ARM_REG_R2, UC_ARM_REG_R3)
CFG, DATA, FIX, DEST, TEXT, MOD, OUT = (FRAME + a for a in (0, 256, 520, 550, 580, 680, 1000))


def sample_nor(path, compressed=False, delay=300, source_ssid=12, dst_ssid=3):
    nor = codeplug()
    b = memoryview(nor)[0x1e000:0x1e100]
    b[:] = bytes(256)
    b[4], b[5], b[6], b[8], b[0x24] = 1, 1, 2, 0, int(compressed)
    struct.pack_into('<HBB3x', b, 12, delay, source_ssid, dst_ssid)
    struct.pack_into('<3I', b, 0x14, 66, 31001234, 120450123)
    b[0x20:0x22] = b'NW'
    b[0x28:0x28+6] = b'AA1ABC'
    b[0x30:0x30+6] = b'APTEST'
    b[0x38:0x38+len(path)] = path
    b[0x70:0x74] = b' K10'
    nor[0xa4b00 + 2 * 24:0xa4b00 + 2 * 24 + 2] = b'/>'
    nor[0x1302e:0x13030] = bytes((8, 9))
    return nor


class Official(StockSquelch):
    def __init__(self, raw, nor):
        super().__init__(raw)
        self.uc.mem_map(0x40000000, 0x20000)
        self.start(nor)

    def execute(self, entry, *args):
        return self.run(entry, registers=zip(R, args), max_instructions=400000)

    def beacon(self, compress, lat, lon, altitude, speed, course, ns, ew):
        self.uc.mem_write(0x20001400, struct.pack('<IccH3I2H', 0, ns, ew, 3, lat, lon, altitude, speed, course))
        n = self.execute(0x08004fd4 if compress else 0x08004edc, 0x20001400)
        return bytes(self.uc.mem_read(0x2000336c, n))

    def message(self, name, msg, sequence):
        self.uc.mem_write(0x20001300, name + b'\0')
        self.uc.mem_write(0x20001400, msg + b'\0')
        self.uc.mem_write(STACK, bytes(4))
        self.uc.mem_write(0x20000168, struct.pack('<H', max(sequence, 0)))
        n = self.execute(0x080051b0, 0x20001300, 0x20001400, 0x20001340, int(sequence < 0))
        return bytes(self.uc.mem_read(0x2000336c, n))

    def receive_audio(self, samples):
        self.uc.mem_write(0x20000326, bytes(1))  # 前台取走上一帧后释放收件标志。
        self.execute(0x080041a8)
        for i in range(0, len(samples), 96):
            pcm = [max(0, min(4095, 2048 + v // 16)) for v in samples[i:i+96]]
            self.uc.mem_write(0x20001000, struct.pack('<96H', *pcm))
            self.execute(0x08004904, 0x20001000)
        count, = struct.unpack('<H', self.uc.mem_read(0x20000330, 2))
        return bytes(self.uc.mem_read(0x2000383c, count)) if self.uc.mem_read(0x20000326, 1)[0] else b''

    def air(self, frame, delay):
        self.uc.mem_write(0x2000336c, frame)
        # 原厂 0x08005458..5482 的 TX 状态初始化，随后逐个实际 TIM16 中断。
        self.uc.mem_write(0x20000327, bytes((delay * 1200 // 8000, 5, len(frame), 0, 0, 0, 0, 1)))
        self.uc.mem_write(0x20000340, struct.pack('<I', 0x2000336c))
        self.uc.mem_write(0x4001440c, struct.pack('<I', 1))
        self.radio[0x71] = 12389
        tones = []
        for _ in range(5000):
            self.uc.mem_write(0x40014410, struct.pack('<I', 1))
            self.writes.clear()
            self.execute(0x0801c2f4)
            writes = [w for r, w in self.writes if r == 0x71]
            # 尾旗最后同一次 IRQ 归零；它之前仍有最后一比特的寄存器写。
            tones.append(next((w for w in writes if w), self.radio[0x71]))
            if not self.uc.mem_read(0x2000032e, 1)[0]:
                return tones
        raise AssertionError('调制未结束')


def fifth(dev, name, args):
    # ARM AAPCS 的第五个参数放在入栈位置，使用仿真专用窗口，避开正式栈的上边界。
    uc = dev.uc
    sp = FRAME + 0xf00
    dev.write32(sp, args[4] & 0xffffffff)
    for reg, value in zip(R, args):
        uc.reg_write(reg, value)
    uc.reg_write(UC_ARM_REG_SP, sp)
    uc.reg_write(UC_ARM_REG_LR, RETURN | 1)
    uc.reg_write(UC_ARM_REG_XPSR, 1 << 24)
    uc.emu_start(dev.symbol[name] | 1, RETURN, count=80000)
    assert uc.reg_read(UC_ARM_REG_PC) == RETURN
    return uc.reg_read(UC_ARM_REG_R0)


def candidate_message(dev, name, text, seq):
    dev.uc.mem_write(DEST, name + b'\0')
    dev.uc.mem_write(TEXT, text + b'\0')
    n = fifth(dev, 'aprs_message_frame', (DATA, CFG, DEST, TEXT, seq))
    return bytes(dev.uc.mem_read(DATA, n))


def run_frames(raw, elf):
    position_cases = message_cases = 0
    air_frames = []
    for path in (b'', b'WIDE1-1,WIDE2-2', b'A,B-4,C-15,D,E,F,G,H'):
        for compress in (False, True):
            nor = sample_nor(path, compress)
            stock, dev = Official(raw, nor), DeviceTx(elf, nor)
            assert dev.call('aprs_load_config', CFG)
            for i, lon in enumerate((0, 9012345, 10001234, 99009975, 100000000, 109552359, 110001234, 180000000)):
                lat, altitude = (0, 309999, 12349875, 31459999, 79129990, 85229999, 90000000, 45000000)[i], i * 325
                speed, course = (0, 8, 10, 199, 200, 312, 500, 799)[i], i * 50
                ns, ew = (b'N', b'S')[i % 2], (b'E', b'W')[i // 2 % 2]
                dev.uc.mem_write(FIX, struct.pack('<3I2Hcc', lat, lon, altitude, speed, course, ns, ew))
                n = dev.call('aprs_position_frame', DATA, CFG, FIX)
                got = bytes(dev.uc.mem_read(DATA, n))
                original = stock.beacon(compress, lat, lon, altitude, speed, course, ns, ew)
                assert got == original, ('beacon', path, i, compress, original, got)
                assert dev.call('aprs_unpack', OUT, DATA, n)
                display = bytes(dev.uc.mem_read(OUT + 10, 81)).split(b'\0', 1)[0].decode('ascii')
                if compress:
                    # 原厂发送纬度/经度百位以下截断，含 100–109 度的原厂特殊编码。
                    expected_lat = f'{lat // 10000:04}.{lat // 100 % 100:02}{ns.decode()}'
                    # 经度正好 180° 的原厂编码与标准 100° 重合，接收按标准解释。
                    wire_lon = 100000000 if lon == 180000000 else lon
                    expected_lon = f'{wire_lon // 10000:05}.{wire_lon // 100 % 100:02}{ew.decode()}'
                    assert display.startswith(expected_lat + ' ' + expected_lon), (original, display)
                position_cases += 1
            for seq, msg in ((-1, b'ACKABLE'), (0, b'HELLO'), (31, b'~xxx~'), (65535, b'X' * 67)):
                original = stock.message(b'AA1YZ-15', msg, seq)
                got = candidate_message(dev, b'AA1YZ-15', msg, seq)
                assert got == original, (seq, original, got)
                message_cases += 1
                if seq == 31 and path == b'WIDE1-1,WIDE2-2' and not compress:
                    air_frames.append(original)
            assert not candidate_message(dev, b'TOO-LONG99', b'Hi', 0)
            assert not candidate_message(dev, b'DEST', b'X' * 68, 0)
    return position_cases, message_cases, air_frames


def render_text(dev):
    labels = []
    def observe(uc, *_):
        ptr = uc.reg_read(UC_ARM_REG_R2)
        labels.append(bytes(uc.mem_read(ptr, 32)).split(b'\0', 1)[0].decode('ascii', 'replace'))
    loc = dev.symbol['frontpanel_draw_text'] & ~1
    hook = dev.uc.hook_add(UC_HOOK_CODE, observe, begin=loc, end=loc)
    dev.frame(1500)
    dev.uc.hook_del(hook)
    return labels


def radio_audio(tones, baud, start_phase=0, noise=0, sample_rate=8000):
    phase = start_phase
    rng = random.Random(1024)
    samples = [0] * 25
    for i in range(math.ceil(len(tones) * sample_rate / baud)):
        j = min(len(tones) - 1, int(i * baud / sample_rate))
        hz = 1200 if tones[j] == 12389 else 2200
        phase += 2 * math.pi * hz / sample_rate
        samples.append(round(14000 * math.sin(phase) + rng.uniform(-noise, noise)))
    samples += [0] * (96 - len(samples) % 96)
    return samples


def compare_air(raw, elf, sample):
    nor = sample_nor(b'WIDE1-1,WIDE2-2', delay=30)
    stock, dev = Official(raw, nor), DeviceTx(elf, nor)
    total_symbols = 0
    for frame, delay in ((sample, 30), (b'\xff\xf8\x7e\xff\xf0', 300), (bytes(range(250)), 1000)):
        tones = stock.air(frame, delay)
        dev.uc.mem_write(DATA, frame)
        dev.call('aprs_modulator_start', MOD, DATA, len(frame), delay)
        words = [dev.call('aprs_modulator_step', MOD) for _ in tones]
        assert words == tones, ('air', next((p for p in enumerate(zip(words, tones)) if p[1][0] != p[1][1]), None))
        assert not dev.call('aprs_modulator_step', MOD)
        total_symbols += len(words)
    rx_count = 0
    for baud, phase, noise in ((1200, 0, 0), (1194, 2.3, 900), (1206, 4.5, 1400)):
        dev = DeviceTx(elf, nor)
        dev.call('side_keys_init')
        dev.call('side_key_event', 25, 1, 1, 0)
        assert dev.call('receiver_current') == 9
        tones = stock.air(sample, 80)
        samples = radio_audio(tones, baud, phase, noise)
        for n in range(0, len(samples), 96):
            dev.pcm(samples[n:n + 96], 12 * (n // 96 + 1))
        labels = render_text(dev)
        assert 'AA1ABC-12' in labels and any('~xxx~' in lab for lab in labels), (baud, labels)
        rx_count += 1
    bad = sample[:-2] + bytes((sample[-2] ^ 0x80, sample[-1]))
    dev.uc.mem_write(DATA, bad)
    assert not dev.call('aprs_unpack', OUT, DATA, len(bad))
    # 将已逐比特核对的 v7 音调送回原厂 9600 Hz、96 样本、41 级滤波的 ADC 输入。
    # 原厂完成 FCS 检查后返回去掉最后两个校验字节的长度。
    good = stock.air(sample, 300)
    assert stock.receive_audio(radio_audio(good, 1200, 1.3, 0, 9600)) == sample[:-2]
    bad_air = stock.air(bad, 300)
    assert not stock.receive_audio(radio_audio(bad_air, 1200, 1.3, 0, 9600))
    return total_symbols, rx_count


def background_frames(raw, elf, sample):
    """从开机的普通信道和 BK 中断取得 ADC，接帧以后才按侧键查看收件页。"""
    for flag, audio, expected in ((0, 0, False), (1, 0, True), (2, 0, False), (1, 1, False)):
        nor = sample_nor(b'')
        nor[22 * 64 + 61], nor[22 * 64 + 21] = flag, audio
        dev, factory = DeviceTx(elf, nor), FactoryWatch(raw, nor)
        calls = []
        def trace(uc, address, *_):
            calls.append(address)
            uc.reg_write(UC_ARM_REG_PC, uc.reg_read(UC_ARM_REG_LR))
        # 原厂的信道装载、IRQ 及解调初始化均照常执行，只在 ADC 启停硬件边界记调用。
        for fn in (0x08017b6c, 0x08017c18):
            factory.uc.hook_add(UC_HOOK_CODE, trace, begin=fn, end=fn)
        factory.irq([1, 0], [4])
        assert (0x08017b6c in calls) == expected, (flag, audio, calls)
        dev.event = 4
        dev.call('panel_poll', 20)
        dev.call('panel_poll', 21)
        assert bool(dev.call('receiver_background_audio_active')) == expected
        if expected:
            tx = Official(raw, nor)
            samples = radio_audio(tx.air(sample, 80), 1200)
            for n in range(0, len(samples), 96):
                now = 30 + n // 96 * 12
                dev.pcm(samples[n:n+96], now)
                dev.call('panel_poll', now)
        else:
            now = 50
        dev.event = 8
        dev.call('panel_poll', now + 20)
        dev.call('panel_poll', now + 21)
        factory.irq([1, 0], [8])
        assert calls[-1] == 0x08017c18 and not dev.call('receiver_background_audio_active')
        dev.call('side_keys_init')
        dev.call('side_key_event', 25, 1, 1, now + 50)
        if audio:
            assert dev.call('receiver_current') == 0
        else:
            assert dev.call('receiver_current') == 9, (flag, audio)
            labels = render_text(dev)
            assert ('AA1ABC-12' in labels and any('~xxx~' in label for label in labels)) == expected, labels
    return 4


def check_input(raw, elf):
    """从原厂 0x02BC 和 v7 正常 CPS 字节流注入临时位置，另从机身键盘输入短报文。"""
    from replay_cps import FRAME as cps_frame
    from unicorn.arm_const import UC_ARM_REG_R4
    nor = sample_nor(b'WIDE1-1')
    stock, dev = Official(raw, nor), DeviceTx(elf, nor)
    assert not dev.call('aprs_get_companion_position', FIX)
    for valid in (1, 0):
        body = struct.pack('<HH2I4B3I', 700, 4, 12345, 0, valid, ord('S'), ord('W'), 0,
                           31001234, 120450123, 81)
        stock.uc.mem_write(0x20001400, body)
        stock.run(0x08002d72, 0x08002dca, ((UC_ARM_REG_R4, 0x20001400),))
        dev.call('cps_stream_reset', OUT)
        for byte in cps_frame(body):
            dev.call('cps_stream_byte', OUT, byte)
        assert dev.call('aprs_get_companion_position', FIX)
        lat, lon, alt, speed, course, ns, ew = struct.unpack('<3I2Hcc',dev.uc.mem_read(FIX,18))
        expected_alt, expected_lat, expected_lon, expected_ns, expected_ew = struct.unpack(
            '<3Icc', stock.uc.mem_read(0x200002dc,14))
        assert (lat, lon, alt, ns, ew, speed, course) == (expected_lat, expected_lon, expected_alt,
                                                          expected_ns, expected_ew, 0, 0)
    dev.call('side_keys_init')
    dev.call('side_key_event', 25, 1, 1, 0)
    assert dev.call('receiver_current') == 9
    now = 2
    for key in (2, 2, 12, 2, 1, 17, 4, 4, 12, 4, 4, 4, 17):
        dev.call('panel_key', key, now)
        now += 30
    assert 'MENU SEND   * EDIT' in render_text(dev)
    assert not (dev.rf_register[0x33] & 32)
    captured = []
    def capture(uc, *_):
        ptr, count = uc.reg_read(UC_ARM_REG_R1), uc.reg_read(UC_ARM_REG_R2)
        captured.append(bytes(uc.mem_read(ptr, count)))
    address = dev.symbol['aprs_modulator_start'] & ~1
    dev.uc.hook_add(UC_HOOK_CODE, capture, begin=address, end=address)
    dev.call('panel_key', 17, now)
    dev.call('panel_poll', now + 10)
    assert captured == [stock.message(b'AA1', b'HI', 0)], captured
    return 3


def gps_frame(raw, elf):
    nor = sample_nor(b'WIDE1-1')
    nor[0x1e005] = 0
    stock, dev = Official(raw, nor), DeviceTx(elf, nor)
    dev.call('side_keys_init')
    dev.call('side_key_event', 25, 1, 1, 0)
    payloads = ('GPGSA,A,3,03,11,,,,,,,,,,,1.6,0.9,1.3',
                'GNGGA,123530.00,4807.038,N,01131.000,E,1,08,0.9,545.4,M,46.9,M,,',
                'GNRMC,123530.00,A,4807.038,N,01131.000,E,13.99,215.75,291124,,,A')
    for j, sentence in enumerate(payloads):
        stock.uc.mem_write(0x20001400, nmea_sentence(sentence) + bytes(1))
        stock.execute(0x08019670, 0x20001400)
        dev.nmea(sentence, 150 + j * 50)
    n = stock.execute(0x08004edc, 0x200022e8)
    expected = bytes(stock.uc.mem_read(0x2000336c, n))
    captured = []
    def capture(uc, *_):
        ptr, count = uc.reg_read(UC_ARM_REG_R1), uc.reg_read(UC_ARM_REG_R2)
        captured.append(bytes(uc.mem_read(ptr, count)))
    loc = dev.symbol['aprs_modulator_start'] & ~1
    dev.uc.hook_add(UC_HOOK_CODE, capture, begin=loc, end=loc)
    dev.call('panel_key', 1, 300)
    dev.call('panel_poll', 305)
    assert captured == [expected], (captured, expected)
    assert b'215/013/A=001787' in expected
    return 1


def compare_presets(raw, elf):
    count = 0
    types = ((0, 0), (1, 670), (1, 2503), (2, 0o23), (3, 0o131), (4, 0x123456), (5, 0xaa8001), (2, 511))
    for index, (kind, value) in enumerate(types, 1):
        nor = sample_nor(b'')
        nor[22 * 64 + 9] = index
        narrow, power = index % 2, index // 2 % 2
        nor[0x1e009:0x1e00c] = bytes((narrow, kind, power))
        hz10 = 43000000 + 85000 * index
        struct.pack_into('<I', nor, 0x1e010, value)
        words = [43000000 + 85000 * j for j in range(1, 9)]
        struct.pack_into('<8I', nor, 0x1e0a8, *words)
        nor[0x1e0c8:0x1e0cc] = b'TEST'  # 第8次原厂取数误落在紧邻的自动回信文字上。
        stock = Official(raw, nor)
        stock.execute(0x080101bc)
        stock.execute(0x0800f704)
        # 停在射频准备之前，记录原厂取到的真正字节，特别是数组末端。
        stock.uc.mem_write(0x2000018c, bytes(stock.uc.mem_read(0x20000184, 4)))
        stock.run(0x08005484, 0x080054a2)
        shifted = stock.uc.reg_read(UC_ARM_REG_R0)
        assert shifted == (words[index] if index < 8 else int.from_bytes(b'TEST', 'little'))
        # 在同一待发频点分别运行两套真实校准和亚音装载，确认 v7 修复偏一后的参数。
        stock.run(0x080054a2, 0x080054cc, registers=((UC_ARM_REG_R0, hz10),), max_instructions=150000)
        hz, orig_kind, orig_val, orig_narrow = (stock.uc.reg_read(x) for x in R)
        bias, gain = struct.unpack('<II', stock.uc.mem_read(STACK, 8))
        assert (hz,orig_kind,orig_val,orig_narrow) == (hz10,kind,value,narrow)
        dev = DeviceTx(elf, nor)
        dev.call('side_keys_init')
        dev.call('side_key_event', 25, 0, 0, 10)
        captured = []
        def capture(uc, *_):
            ptr = uc.reg_read(UC_ARM_REG_R0)
            captured.append(bytes(uc.mem_read(ptr, 16)))
        loc = dev.symbol['tx_board_start'] & ~1
        dev.uc.hook_add(UC_HOOK_CODE, capture, begin=loc, end=loc)
        dev.call('panel_poll', 20)
        assert captured, render_text(dev)
        rf, tone, pa = struct.unpack_from('<2IH', captured[0])
        assert (rf,tone,pa,dev.rf_register[0x43]) == (hz * 10,(orig_kind << 24) | orig_val,
                    bias << 8 | 0x80 | gain, 0x4048 if orig_narrow else 0x3028)
        count += 1
    return count

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('stock', type=Path)
    parser.add_argument('elf', type=Path)
    args = parser.parse_args()
    stock = args.stock.read_bytes()
    raw = unpack_firmware(stock).raw
    assert hashlib.sha256(raw).hexdigest() == STOCK_HASH
    positions, messages, samples = run_frames(raw, args.elf)
    symbols, rx = compare_air(raw, args.elf, samples[0])
    gps = gps_frame(raw, args.elf)
    inputs = check_input(raw, args.elf)
    presets = compare_presets(raw, args.elf)
    background = background_frames(raw, args.elf, samples[0])
    print(json.dumps({'firmware': STOCK_HASH, 'uart_nmea_to_rf_frames': gps, 'preset_index_fix_and_stock_rf_parameters': presets, 'companion_and_keypad_cases': inputs, 'ordinary_channel_carrier_cases': background, 'stock_adc_receptions_and_fcs_rejections': 2, 'position_frames': positions, 'message_frames': messages,
                      'tim16_symbols': symbols, 'adc_panel_receptions': rx, 'result': 'pass'}, indent=2))


if __name__ == '__main__':
    main()
