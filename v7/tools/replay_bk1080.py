#!/usr/bin/env python3
"""在 PB8/PB9 模型上运行原厂及 v7 广播路径，记录完整总线帧。"""

import argparse
import ctypes as ct
import hashlib
import json
from pathlib import Path
import struct
import tempfile

from unicorn import UC_HOOK_CODE, UC_HOOK_MEM_READ, UC_HOOK_MEM_WRITE
from unicorn.arm_const import (UC_ARM_REG_LR, UC_ARM_REG_PC, UC_ARM_REG_R0, UC_ARM_REG_R1,
                             UC_ARM_REG_R2, UC_ARM_REG_R4, UC_ARM_REG_R7)

from fwtool import unpack_firmware
from replay_arm import FRAME
from replay_fm_priority import codeplug
from replay_settings import ArmSettings, MANIFEST, OWNER, Storage
from replay_startup_channels import STOCK_HASH
from replay_watch import FactoryWatch, RadioPanel

PORT, SCL, SDA = 0x50000400, 0x100, 0x200


class Bus:
    def __init__(self, uc, chip_id=0x1080):
        self.lines = SCL | SDA
        self.frame = None
        self.packets = []
        self.probes = []
        self.read_ack = []
        self.present = True
        self.stuck = False
        self.reject_data = False
        self.reject_read = None
        self.chip_id = chip_id
        self.frequency = None
        self.signal = {}
        for register in (0x18, 0x28):
            uc.hook_add(UC_HOOK_MEM_WRITE, self.output, begin=PORT + register, end=PORT + register)
        uc.hook_add(UC_HOOK_MEM_READ, self.input, begin=PORT + 16, end=PORT + 16)

    def output(self, _uc, _kind, address, _size, value, _ctx):
        lines = self.lines
        self.lines = (lines | value) if address == PORT + 0x18 else (lines & ~value)
        if lines & self.lines & SCL and (lines ^ self.lines) & SDA:
            if self.lines & SDA:
                if self.frame is not None:
                    assert self.frame, self.frame
                    if self.frame[0] == 0x80:
                        self.packets.append(tuple(self.frame))
                        if len(self.frame) == 4 and self.frame[1] == 6 and self.frame[2] & 0x80:
                            self.frequency = 7600 + 10 * ((self.frame[2] & 3) * 256 + self.frame[3])
                    else:
                        assert self.frame == [0x22], self.frame
                        self.probes.append(tuple(self.frame))
                self.frame = None
            else:
                self.frame, self.edge, self.byte, self.sda = [], 0, 0, True
        elif self.frame is not None and not lines & SCL and self.lines & SCL:
            number, bit = divmod(self.edge, 9)
            self.sda = bool(self.lines & SDA)
            read = len(self.frame) >= 2 and self.frame[1] & 1
            if number >= 4:
                pass                         # STOP 的上升沿不属于数据。
            elif bit < 8:
                if read and number >= 2:
                    reg = self.frame[1] // 2
                    quality, status = self.signal.get(self.frequency, (100 << 4, 0))
                    value = {1: self.chip_id, 7: quality, 10: status}[reg]
                    self.sda = bool(value & (1 << (15 - 8 * (number - 2) - bit)))
                else:
                    self.byte = self.byte * 2 + self.sda
            elif read and number >= 2:
                self.read_ack.append(not self.sda)
            else:
                self.frame.append(self.byte)
                self.byte = 0
                self.sda = (not self.present or self.frame[0] != 0x80 or (self.reject_data and number == 3) or
                            (number == 1 and self.frame[1] & 1 and self.frame[1] // 2 == self.reject_read))
            self.edge += 1

    def input(self, uc, _kind, address, _size, _value, _ctx):
        lines = self.lines
        if self.frame is not None and lines & SCL and not self.sda:
            lines &= ~SDA
        if self.stuck:
            lines &= ~SCL
        old, = struct.unpack('<I', uc.mem_read(address, 4))
        uc.mem_write(address, struct.pack('<I', (old & ~(SCL | SDA)) | (lines & (SCL | SDA))))

    def writes(self):
        return [(reg // 2, high * 256 + low) for _, reg, high, low in
                (packet for packet in self.packets if len(packet) == 4)]


class Stock(FactoryWatch):
    def __init__(self, raw, nor):
        super().__init__(raw, nor)
        self.bus = Bus(self.uc)
        self.delays = []
        self.uc.hook_add(UC_HOOK_CODE, self.boundary, begin=0x080190b8, end=0x080190b8)
        self.run(0x0800f49c, max_instructions=150000)

    def boundary(self, uc, *_):
        uc.reg_write(UC_ARM_REG_PC, uc.reg_read(UC_ARM_REG_LR))

    def open(self):
        self.run(0x0800e750, max_instructions=400000)

    def tune(self, frequency):
        self.run(0x080180f4, registers=[(UC_ARM_REG_R0, frequency * 1000)], max_instructions=100000)

    def advance(self, event):
        self.run(0x0800cc6c, 0x0800cc90)
        self.poll(event)

    def word(self, address, size):
        return int.from_bytes(self.uc.mem_read(address, size), 'little')


class Candidate(RadioPanel):
    def __init__(self, elf, nor, chip_id=0x1080):
        super().__init__(elf, nor)
        self.bus = Bus(self.uc, chip_id)
        self.delays = []
        self.changes = []
        for name, function in (('nor_settings_program', ArmSettings.program),
                               ('nor_settings_erase', ArmSettings.erase)):
            entry = self.symbol[name] & ~1
            self.uc.hook_add(UC_HOOK_CODE, lambda uc, *_, fn=function: fn(self, uc),
                             begin=entry, end=entry)
        delay = self.symbol['hal_delay_ms'] & ~1
        self.uc.hook_add(UC_HOOK_CODE, self.delay, begin=delay, end=delay)

    def delay(self, uc, *_):
        self.delays.append(uc.reg_read(UC_ARM_REG_R0))
        self.skip_delay(uc, 0, 0, None)

    def keys(self, *keys):
        for key in keys:
            self.call('panel_key', key, 100)

    def open(self):
        self.keys(17, 5)

    def gate(self):
        return bool(self.uc.mem_read(self.symbol['audio_gate'], 1)[0])

    def advance(self, event, now):
        self.event = event
        self.call('panel_poll', now)

    def screen(self):
        rows = []
        entry = self.symbol['frontpanel_draw_text'] & ~1

        def capture(uc, *_):
            p = uc.reg_read(UC_ARM_REG_R2)
            rows.append(bytes(uc.mem_read(p, 24)).split(b'\0')[0].decode('ascii'))

        hook = self.uc.hook_add(UC_HOOK_CODE, capture, begin=entry, end=entry)
        self.call('panel_draw', FRAME, 1000)
        self.uc.hook_del(hook)
        return rows


def compare(raw, elf):
    cases = []
    for region in (0, 1, 255):
        for step in (0, 1, 2, 255):
            nor = codeplug(1)
            nor[0x13030], nor[0x12103] = region, step
            frequency = 8500 if region == 0 else 9650
            struct.pack_into('<I', nor, 0x12108, frequency * 1000 + 5971)
            stock, dev = Stock(raw, nor), Candidate(elf, nor)
            assert stock.word(0x200001ee, 2) == 10000
            assert stock.word(0x200001e4, 4) == frequency * 1000
            stock.open()
            dev.open()
            assert dev.call('receiver_current') == 8 and dev.gate() and stock.gate
            assert dev.bus.read_ack == [True, False]
            assert dev.bus.packets[0] == (0x80, 3)
            assert dev.bus.writes() == stock.bus.writes()
            assert stock.delays[:3] == dev.delays[:3] == [250, 60, 10]
            dev.keys(13)
            stock.tune(frequency + 10)
            assert dev.bus.writes() == stock.bus.writes()
            assert f'{(frequency + 10) / 100:.2f} MHz' in dev.screen()
            dev.keys(18)
            stock.run(0x08017fcc, registers=[(UC_ARM_REG_R0, 0)], max_instructions=60000)
            assert dev.call('receiver_current') == 0 and not dev.gate()
            assert dev.bus.writes() == stock.bus.writes()
            cases.append(dict(region=region, saved_step=step, actual_step_khz=100,
                              vfo_10khz=frequency, matched_writes=len(dev.bus.writes())))
    return cases


def band_key(elf):
    nor = codeplug(1)
    nor[0x12000] = 3  # BK1080 原厂始终进 FM，并保留 Si4732 写入的 SW 选择。
    dev = Candidate(elf, nor)
    dev.open()
    prior = list(dev.bus.packets)
    dev.keys(16, 8)
    assert dev.call('receiver_current') == 8 and dev.gate()
    assert dev.bus.packets == prior and not dev.changes and nor[0x12000] == 3
    dual = 'si4732_init' in dev.symbol
    assert dev.bus.probes == ([(0x22,)] if dual else [])
    return {'band_stays_fm': True, 'nor_band_preserved': True, 'si4732_probe_nacked': dual}


def priority(raw, elf):
    nor = codeplug(0)
    stock, dev = Stock(raw, nor), Candidate(elf, nor)
    stock.open()
    dev.open()
    changes = []
    initial_writes = len(dev.bus.writes())
    assert dev.bus.writes() == stock.bus.writes()
    for tick in range(1, 551):
        event = {1: 4, 30: 8}.get(tick, 0)
        stock.advance(event)
        dev.advance(event, 100 + 10 * tick)
        assert dev.gate() == stock.gate, (tick, dev.gate(), stock.gate)
        assert dev.bus.writes() == stock.bus.writes(), (tick, dev.bus.writes(), stock.bus.writes())
        if len(dev.bus.writes()) != initial_writes:
            initial_writes = len(dev.bus.writes())
            changes.append([100 + 10 * tick, dev.bus.writes()[-1]])
    return changes


def presets(raw, elf):
    nor = codeplug(1)
    nor[0x12100:0x12102] = b'\x01\x1f'
    struct.pack_into('<I', nor, 0x12208, 10800000)
    stock = Stock(raw, nor)
    stock.open()
    dev = Candidate(elf, nor)
    dev.open()
    assert dev.bus.writes() == stock.bus.writes()
    assert 'PRESET 32' in dev.screen() and '108.00 MHz' in dev.screen()
    before = bytes(nor)
    # 输入 87.55 MHz，BK1080 按 100 kHz 向下对齐。再保存到第一槽。
    dev.keys(0, 8, 7, 5, 5, 17)
    assert '87.50 MHz' in dev.screen()
    dev.keys(2, 1, 17)
    assert 'PRESET SAVED' in dev.screen()
    dev.keys(18)
    allowed = {0x12100, 0x12101, *range(0x12108, 0x1210d), *range(0x12110, 0x12118)}
    changed = [i for i, (old, new) in enumerate(zip(before, nor)) if old != new]
    # 事务区另有所有权和日志写入，业务区仅修改选中的预置与书签。
    assert all(i in allowed or 0xc0000 <= i < 0xc4000 for i in changed)
    assert struct.unpack_from('<I', nor, 0x12110)[0] == 8750000
    reboot = Candidate(elf, nor)
    reboot.call('panel_side_broadcast', 100)
    assert '87.50 MHz' in reboot.screen() and reboot.gate()
    reboot.keys(1)
    assert 'PRESET 32' in reboot.screen()
    reboot.keys(13)
    assert 'PRESET 1' in reboot.screen() and '87.50 MHz' in reboot.screen()
    return dict(saved_slot=1, post_boot_fm_10khz=8750, preset_wrap=[32, 1],
                non_fm_data_preserved=True, reopened_by_side_key=True)


def failures(elf):
    for name in ('missing', 'wrong_id', 'stuck', 'power_down'):
        dev = Candidate(elf, codeplug(0), 0x1081 if name == 'wrong_id' else 0x1080)
        before = dev.rf_register[0x33] & 4
        if name == 'missing':
            dev.bus.present = False
        if name == 'stuck':
            dev.bus.stuck = True
        dev.open()
        if name == 'power_down':
            assert dev.gate()
            dev.bus.reject_data = True
            dev.advance(4, 110)
            assert 'FM STOP FAILED' in dev.screen()
            assert not dev.gate() and dev.rf_register[0x33] & 4 == before
            dev.bus.reject_data = False
            dev.advance(0, 1110)
            assert dev.gate() and dev.bus.writes()[-1] == (2, 0x0241)
        else:
            assert dev.call('receiver_current') == 0 and not dev.gate()
            assert not dev.bus.writes() and dev.rf_register[0x33] & 4 == before


def ptt_interlock(elf):
    results = {}
    for priority_mode in (0, 1):
        dev = Candidate(elf, codeplug(priority_mode))
        dev.open()
        dev.rf_writes.clear()
        dev.call('panel_ptt_input', False, 0, 100)
        dev.call('panel_ptt_input', True, 0, 110)
        dev.call('panel_ptt_input', True, 4, 150)
        result = dev.call('receiver_current')
        assert result == (8 if priority_mode else 0)
        assert all(value == 0x22 for register, value in dev.rf_writes if register == 0x36)
        assert all(not value & (1 << 5) for register, value in dev.rf_writes if register == 0x33)
        results['broadcast_priority' if priority_mode else 'two_way_priority'] = 'FM' if result else 'RX'
    return results


def stock_seek_gate(raw):
    """固定原厂搜台阈值，芯片输入只在 REG07、REG0A 的读回边界替换。"""
    stock = Stock(raw, codeplug(1))
    registers = {}
    reads = []

    def sample(uc, *_):
        register = uc.reg_read(UC_ARM_REG_R0)
        reads.append(register)
        uc.reg_write(UC_ARM_REG_R0, registers[register])
        uc.reg_write(UC_ARM_REG_PC, uc.reg_read(UC_ARM_REG_LR))

    entry = 0x080180a4
    stock.uc.hook_add(UC_HOOK_CODE, sample, begin=entry, end=entry)
    observations = []
    cases = (
        # SNR, RSSI, AFC 超限, 当前偏差, 上一个频道, 上一次偏差, 是否停台。
        (0, 30, 0, 100, 965, 100, 0), (1, 30, 0, 100, 965, 100, 0),
        (2, 30, 0, 100, 965, 100, 1), (2, 9, 0, 100, 965, 100, 0),
        (2, 10, 0, 100, 965, 100, 1), (2, 10, 1, 100, 965, 100, 0),
        (2, 10, 0, 279, 965, 100, 1), (2, 10, 0, 280, 965, 100, 0),
        (2, 10, 0, 3815, 965, 100, 0), (2, 10, 0, 3816, 965, 100, 1),
        (2, 10, 0, 100, 964, 19, 0), (2, 10, 0, 100, 964, 20, 1),
        (2, 10, 0, 100, 964, 2047, 1), (2, 10, 0, 100, 964, 2048, 0),
        (2, 10, 0, 100, 966, 2047, 0), (2, 10, 0, 100, 966, 2048, 1),
        (2, 10, 0, 100, 966, 4075, 1), (2, 10, 0, 100, 966, 4076, 0),
    )
    for snr, rssi, afc, offset, previous, previous_offset, expected in cases:
        stock.uc.mem_write(0x20000006, struct.pack('<HH', previous, previous_offset))
        registers.update({7: (offset << 4) | snr, 10: (afc << 12) | rssi})
        reads.clear()
        stock.run(0x08017f30, registers=[
            (UC_ARM_REG_R0, 9650000), (UC_ARM_REG_R1, 8600000), (UC_ARM_REG_R2, 0x20003900)])
        accepted = stock.word(0x20003900, 1)
        assert accepted == expected and reads == ([7] if snr < 2 else [7, 10])
        observations.append(dict(snr=snr, rssi=rssi, afc_limit=bool(afc), offset=offset,
                                 last_100khz=previous, last_offset=previous_offset, accept=bool(accepted)))
    return observations


def scan_fixture(raw, elf, found, *, batch=False, start=9650, region=1):
    nor = codeplug(1)
    nor[0x13030] = region
    struct.pack_into('<I', nor, 0x12108, start * 1000)
    # 一个原预置位于尾槽，能检查全搜清掉未命中的旧记录。
    struct.pack_into('<I', nor, 0x12208, 9950000)
    stock, dev = Stock(raw, nor[:]), Candidate(elf, nor)
    saved, reads = [], []

    def sample(uc, *_):
        register = uc.reg_read(UC_ARM_REG_R0)
        values = stock.bus.signal.get(stock.bus.frequency, (100 << 4, 0))
        reads.append(register)
        uc.reg_write(UC_ARM_REG_R0, values[register == 10])
        uc.reg_write(UC_ARM_REG_PC, uc.reg_read(UC_ARM_REG_LR))

    def flash(uc, *_):
        address = uc.reg_read(UC_ARM_REG_R0)
        pointer = uc.reg_read(UC_ARM_REG_R1)
        size = uc.reg_read(UC_ARM_REG_R2)
        assert (address, size) == (0x12100, 272)
        saved.append(bytes(uc.mem_read(pointer, size)))
        uc.reg_write(UC_ARM_REG_PC, uc.reg_read(UC_ARM_REG_LR))

    stock.open()
    dev.open()
    dev.paint_stack()
    for a, boundary in ((0x080180a4, sample), (0x08019d80, flash)):
        stock.uc.hook_add(UC_HOOK_CODE, boundary, begin=a, end=a)
    stock.bus.signal = dev.bus.signal = {
        hz: ((100 << 4) | 3, 22) for hz in found
    }
    stock.run(0x0800e3a8, registers=[(UC_ARM_REG_R0, int(batch))], max_instructions=250000)
    if batch:
        dev.keys(4)
        assert 'REPLACE FM PRESETS?' in dev.screen()
        dev.keys(17)
    else:
        dev.keys(3)
    assert stock.word(0x2000002e, 2) == 30
    assert stock.bus.frequency == dev.bus.frequency
    assert not dev.gate() and not stock.gate and not dev.changes
    first = dev.bus.frequency
    checks, now = 0, 100
    while stock.word(0x2000002e, 2):
        assert checks <= 221
        ticks = stock.word(0x2000002e, 2)
        assert ticks == (10 if checks else 30)
        now += 10 * ticks
        packets = len(dev.bus.packets)
        dev.advance(0, now - 1)
        assert len(dev.bus.packets) == packets and not dev.gate()
        # 模拟计时到期标志，收音分派及下一频点均执行原厂实际指令。
        stock.uc.mem_write(0x2000001c, b'\x01')
        stock.run(0x0800d5c0, 0x0800d5dc, registers=[
            (UC_ARM_REG_R4, 0), (UC_ARM_REG_R7, 0x20000086)], max_instructions=160000)
        dev.advance(0, now)
        assert stock.gate == dev.gate() and stock.bus.frequency == dev.bus.frequency, (
            now, stock.gate, dev.gate(), stock.bus.frequency, dev.bus.frequency)
        checks += 1
    assert dev.gate() and stock.bus.writes() == dev.bus.writes()
    candidate_reads = [p[1] // 2 for p in dev.bus.packets if len(p) == 2 and p[1] in (15, 21)]
    assert reads == candidate_reads
    recorded = []
    if batch:
        assert len(saved) == 1
        actual = bytes(nor[0x12100:0x12210])
        # 原厂载入时会归一化这些保留字节，v7 原样保留 NOR 中的值。
        preserved = slice(4, 8), slice(13, 16)
        original = bytearray(saved[0])
        for field in preserved:
            original[field] = stock.nor[0x12100 + field.start:0x12100 + field.stop]
        assert actual == original, [(i, a, b) for i, (a, b) in enumerate(zip(actual, original)) if a != b]
        words = [struct.unpack_from('<I', actual, 16 + 8 * i)[0] for i in range(32)]
        recorded = [word // 1000 for word in words if word != 0xffffffff]
        assert recorded == list(found)[:32]
        reboot = Candidate(elf, nor)
        reboot.open()
        assert reboot.bus.frequency == dev.bus.frequency
    else:
        assert not saved and not dev.changes
    return dict(first_10khz=first, last_10khz=dev.bus.frequency, samples=checks,
                first_delay_ms=300, step_delay_ms=100, writes=recorded,
                read_count=len(reads), matched_nor_bytes=len(saved[0]) - 7 if saved else 0,
                max_stack_bytes=dev.stack_watermark())


def scan_interruptions(elf):
    nor = codeplug(1)
    before = bytes(nor)
    dev = Candidate(elf, nor)
    dev.open()
    dev.keys(4, 18)
    assert dev.gate() and dev.call('receiver_current') == 8
    dev.keys(4, 17)
    dev.bus.signal = {8600: ((100 << 4) | 3, 22)}
    dev.advance(0, 400)
    assert 'FOUND 1' in dev.screen() and dev.bus.frequency == 8610
    dev.keys(18)
    assert dev.gate() and dev.call('receiver_current') == 8 and dev.bus.frequency == 9650
    dev.keys(3, 12)
    assert dev.bus.frequency == 9650
    dev.advance(0, 199)
    assert dev.bus.frequency == 9650 and not dev.gate()
    dev.advance(0, 200)
    assert dev.bus.frequency == 9640 and not dev.gate()
    dev.keys(18)
    dev.keys(3)
    dev.bus.reject_read = 7
    dev.advance(0, 400)
    assert 'SCAN READ FAILED' in dev.screen() and dev.bus.frequency == 9650 and dev.gate()
    assert bytes(nor) == before and not dev.changes

    watch = Candidate(elf, codeplug(0))
    watch.open()
    watch.keys(3)
    watch.advance(4, 110)
    assert watch.bus.writes()[-1] == (2, 0x0241) and watch.gate()
    watch.advance(8, 400)
    assert not watch.gate()
    watch.advance(0, 5400)
    assert watch.bus.frequency == 9660 and not watch.gate()
    watch.bus.signal[9660] = ((100 << 4) | 3, 22)
    watch.advance(0, 5699)
    assert not watch.gate()
    watch.advance(0, 5700)
    assert watch.bus.frequency == 9660 and watch.gate()
    watch = Candidate(elf, codeplug(0))
    watch.open()
    watch.keys(4, 17)
    watch.rf_writes.clear()
    watch.call('panel_ptt_input', False, 0, 5800)
    watch.call('panel_ptt_input', True, 0, 5810)
    watch.call('panel_ptt_input', True, 4, 5850)
    assert watch.call('receiver_current') == 0
    assert all(value == 0x22 for register, value in watch.rf_writes if register == 0x36)
    assert not watch.changes

    protected = codeplug(1)
    protected[OWNER] = 0x55
    before = bytes(protected)
    device = Candidate(elf, protected)
    device.open()
    device.bus.signal = {hz: ((100 << 4) | 3, 22) for hz in range(8600, 8920, 10)}
    device.keys(4, 17)
    for now in range(400, 3600, 100):
        device.advance(0, now)
    assert 'PRESET SAVE FAILED' in device.screen() and device.gate() and device.bus.frequency == 9650
    assert not device.changes and bytes(protected) == before
    return dict(cancel_before_scan=True, cancel_with_collected_station=True, direction_change=True,
                read_failed_restores_frequency=True, call_priority_restarts_settle=True,
                ptt_exits_without_saving_or_transmitting=True,
                unavailable_journal_preserves_all_presets=True)


def scan_storage(recovery_elf):
    with tempfile.TemporaryDirectory(prefix='k10-broadcast-transaction-') as temporary:
        path = Path(temporary)
        (path / 'writer').mkdir()
        (path / 'reader').mkdir()
        writer, reader = Storage(path / 'writer', bk1080=True), Storage(path / 'reader')
        save = writer.lib.settings_fm_scan
        save.argtypes = [ct.POINTER(ct.c_uint16), ct.c_uint, ct.c_uint16]
        save.restype = ct.c_bool
        writer.lib.settings_fm_preset.restype = ct.c_bool
        source = codeplug(1)
        for i in range(0x12000, 0x13000):
            source[i] = (13 * i) & 255
        writer.start(source)
        assert writer.lib.settings_fm_preset(1, 8750)
        source = bytes(writer.data)
        targets = (ct.c_uint16 * 32)(*range(8600, 8920, 10))
        writer.start(source)
        assert save(targets, len(targets), 9650)
        expected = bytes(writer.data[:OWNER])
        assert expected[:0x12100] == source[:0x12100] and expected[0x12210:] == source[0x12210:OWNER]
        assert struct.unpack_from('<I', expected, 0x12208)[0] == 8910000
        operations = writer.ops()
        assert operations.count((0x20, 0x12000)) == 1
        for point in range(1, len(operations) + 1):
            for pattern in range(3):
                writer.start(source)
                writer.var('trip').value = point
                writer.var('tear').value = pattern
                assert not save(targets, len(targets), 9650)
                # 可在 Si4732 构建中接续 BK1080 已发布的同一日志。
                reader.start(bytes(writer.data))
                assert bytes(reader.data[:OWNER]) in (source[:OWNER], expected), (point, pattern)
        writer.start(source)
        index = operations.index((0x20, 0x12000)) + 1
        writer.var('trip').value = index
        writer.var('tear').value = 1
        assert not save(targets, len(targets), 9650)
        cross_arm = None
        if recovery_elf:
            pending = bytearray(writer.data)
            arm = ArmSettings(recovery_elf, pending)
            assert 'bk1080_tune' not in arm.symbol and 'si4732_fm_tune' in arm.symbol
            assert arm.call('settings_recover_committed') and bytes(pending[:OWNER]) == expected
            cross_arm = True
        # 两份旧页都受同一个 CRC 保护。损坏第二份不能继续恢复。
        bad = bytearray(writer.data)
        bad[MANIFEST + 512] ^= 1
        ct.memmove(reader.data, bytes(bad), len(bad))
        assert not reader.lib.simulate_boot() and bytes(reader.data) == bad
        return dict(spi_operations=len(operations), power_cuts=len(operations) * 3,
                    recovery_works_without_bk1080=True, si4732_arm_recovery=cross_arm,
                    second_old_page_crc_checked=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('stock', type=Path)
    parser.add_argument('elf', type=Path)
    parser.add_argument('--recovery-elf', type=Path, help='另用 Si4732 ELF 重放一次台表日志恢复')
    args = parser.parse_args()
    raw = unpack_firmware(args.stock.read_bytes()).raw
    assert hashlib.sha256(raw).hexdigest() == STOCK_HASH
    cases = compare(raw, args.elf)
    changes = priority(raw, args.elf)
    memory = presets(raw, args.elf)
    failures(args.elf)
    print(json.dumps(dict(stock_sha256=STOCK_HASH, cases=cases, priority_edges=changes,
                          presets=memory,
                          band_key=band_key(args.elf),
                          ptt_without_pa=ptt_interlock(args.elf),
                          stock_seek_gate=stock_seek_gate(raw),
                          scan_first=scan_fixture(raw, args.elf, (9690,)),
                          scan_no_hit=scan_fixture(raw, args.elf, (), start=10780),
                          scan_wrap=scan_fixture(raw, args.elf, (8600,), start=10800),
                          scan_collect=scan_fixture(raw, args.elf, (8600, 8620, 8660, 10800), batch=True),
                          scan_collect_full=scan_fixture(raw, args.elf, tuple(range(8600, 8920, 10)), batch=True),
                          scan_collect_empty=scan_fixture(raw, args.elf, (), batch=True),
                          scan_collect_low_band=scan_fixture(raw, args.elf, (7600, 8800), batch=True,
                                                             start=8500, region=0),
                          scan_interruptions=scan_interruptions(args.elf),
                          scan_storage=scan_storage(args.recovery_elf),
                          failures=['missing', 'wrong_id', 'stuck', 'power_down'],
                          physical_radio=False), indent=2))


if __name__ == '__main__':
    main()
