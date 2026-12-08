#!/usr/bin/env python3
"""Execute the Chinese 8.01.49 AirCopy sender and receiver with offline BK4829 and NOR models."""

import argparse
from collections import deque
from hashlib import sha256
import json
from pathlib import Path
import struct

from unicorn import UC_HOOK_CODE
from unicorn.arm_const import UC_ARM_REG_LR, UC_ARM_REG_PC, UC_ARM_REG_R6

from compare_stock import STOCK_HASH
from fwtool import unpack_firmware
from replay_bluetooth import Factory as StockBluetooth, frame as bluetooth_frame, unpack as unpack_bluetooth
from replay_settings import Original, R
from replay_startup_channels import StockStartup


GROUPS = ((0x13000, 5), (0x14000, 2), (0x16000, 64), (0x1a000, 6), (0x1a800, 6),
          (0x1e000, 4), (0x12000, 45), (0x10000, 14), (0, 999))
PHASE, FIFO_COUNT, TIMER, GROUP, INDEX, COUNT, ERRORS, TOTAL = (
    0x20000281, 0x20000282, 0x20000283, 0x20000284, 0x20000286, 0x20000288, 0x2000028a, 0x2000028c)
BUFFER, ATTRIBUTES, SETTINGS = 0x20002f30, 0x11000, 0x200024f8
KEYS, MENU, EXIT = 0x08008c94, 17, 18
FIXTURE_SIZE = 0x400000
BLUETOOTH_NAME = slice(0x13118, 0x13128)
SOURCE_NAME = b'SOURCE-K10'.ljust(16, b'\0')
TARGET_NAME = b'TARGET-K10'.ljust(16, b'\0')


class Radio(Original):
    def start(self, nor):
        # Use the same scatter loader and modeled NOR boundaries as the settings replay.
        self.nor = nor
        self.run(0x08002ab8, registers=zip(R, (0x0801f768, 0x20000000, 0x4c8)))

    def __init__(self, raw, nor):
        super().__init__(raw, nor)
        self.frames = []
        self.fifo_out = []
        self.fifo_in = deque()
        self.tx_frequencies = []
        self.bk_status = 0
        for address, handler in ((0x08014954, self.skip), (0x0801d6ec, self.skip),
                                 (0x08006a98, self.tx_rf), (0x08011a04, self.skip)):
            self.uc.hook_add(UC_HOOK_CODE, handler, begin=address, end=address)

    @staticmethod
    def skip(uc, *_):
        uc.reg_write(UC_ARM_REG_PC, uc.reg_read(UC_ARM_REG_LR))

    def tx_rf(self, uc, *_):
        self.tx_frequencies.append(uc.reg_read(R[0]) * 10)
        self.skip(uc)

    def read(self, uc, *_):
        register = uc.reg_read(R[0])
        if register == 0x5f:
            value = self.fifo_in.popleft()
        else:
            value = {0x0b: self.bk_status, 0x0c: 1}.get(register, self.radio.get(register, 0))
        uc.reg_write(R[0], value)
        self.skip(uc)

    def write(self, uc, *args):
        register, value = (uc.reg_read(r) for r in R[:2])
        super().write(uc, *args)
        if register == 0x5f:
            self.fifo_out.append(value)
        if (register, value) == (0x59, 0x2868):
            assert len(self.fifo_out) == 36
            self.frames.append(struct.pack('<36H', *self.fifo_out))
            self.fifo_out.clear()

    def put(self, address, value, width=1):
        self.uc.mem_write(address, value.to_bytes(width, 'little'))

    def get(self, address, width=1):
        return int.from_bytes(self.uc.mem_read(address, width), 'little')

    def key(self, key):
        self.run(KEYS, registers=zip(R, (key, 1, 0)), max_instructions=200000)

    def send(self):
        self.put(0x2000018c, 0x20002a98, 4)
        self.put(0x20002a98 + 92, 0x20003000, 4)
        self.put(0x20003000, 14552500, 4)
        self.run(0x08018430)
        self.key(MENU)
        assert self.get(PHASE) == 1 and self.get(TIMER) == 30
        timer_ticks = 0
        while self.get(PHASE) == 1:
            # Execute just the actual AirCopy branch of the periodic dispatcher.
            self.run(0x0800ccc0, 0x0800ccfe, ((UC_ARM_REG_R6, 0x20000198),), max_instructions=200000)
            timer_ticks += 1
            assert timer_ticks <= 30 * (sum(count for _, count in GROUPS) + 1)
        assert self.get(PHASE) == 2 and self.get(GROUP) == 15 and self.get(INDEX, 2) == 1
        return timer_ticks

    def receive(self, frame, bk_status=0, fifo_count=36):
        self.bk_status = bk_status
        self.put(FIFO_COUNT, fifo_count)
        self.uc.mem_write(BUFFER, bytes(frame))
        self.run(0x08012278, max_instructions=200000)

    def receive_fifo(self, frame):
        self.bk_status = 0
        self.fifo_in.extend(struct.unpack('<36H', frame))
        for _ in range(9):
            self.run(0x08008320, 0x08008344, max_instructions=200000)
        assert not self.fifo_in

    def screen_text(self):
        text = []

        def draw(uc, *_):
            buffer = uc.reg_read(R[0])
            text.append(bytes(uc.mem_read(buffer, 32)).split(b'\0', 1)[0].decode('ascii'))
            self.skip(uc)

        # Keep the original string selection and formatting. Replace only the raster output.
        self.put(0x20000184, 0x20002afc, 4)
        self.put(0x20002afc + 64, 41002500, 4)
        hooks = [self.uc.hook_add(UC_HOOK_CODE, callback, begin=address, end=address)
                 for address, callback in ((0x08014834, draw), (0x08013500, self.skip),
                                           (0x080146f4, self.skip), (0x08019acc, self.skip))]
        try:
            self.run(0x080149b8, max_instructions=100000)
        finally:
            for hook in hooks:
                self.uc.hook_del(hook)
        return text


def boot_entry(raw):
    radio = Radio(raw, b'\xff' * FIXTURE_SIZE)
    radio.put(0x20000184, 0x20002afc, 4)
    radio.put(0x2000018c, 0x20002afc, 4)

    def matrix(uc, *_):
        uc.reg_write(R[0], 23)  # 原厂 SK2 键码，由矩阵扫描边界注入。
        radio.skip(uc)

    def pin(uc, *_):
        uc.reg_write(R[0], int(uc.reg_read(R[0]) == 0x50000400))
        radio.skip(uc)

    for address, callback in ((0x08019340, matrix), (0x0801b7fa, pin), (0x0800572c, radio.skip),
                              (0x080066cc, radio.skip)):
        radio.uc.hook_add(UC_HOOK_CODE, callback, begin=address, end=address)
    mode = radio.run(0x08005fd8, max_instructions=50000)
    assert mode == 2
    radio.run(0x0800dba8, registers=((R[0], mode),), max_instructions=100000)
    pointer = radio.get(0x20000184, 4)
    assert radio.get(0x20000198) == 4 and radio.get(PHASE) == 0
    assert radio.get(pointer + 64, 4) == radio.get(pointer + 76, 4) == 41002500
    assert not radio.log and not radio.frames
    assert radio.screen_text()[0] == 'AIR COPY(RDY)'
    return dict(key='SK2', application_boot_mode=mode, screen=4, default_frequency_hz=410025000,
                initial_state='ready', nor_write_requests=0)


def parse(raw, frame):
    assert len(frame) == 72
    assert struct.unpack_from('<H', frame)[0] == 0xabcd
    assert struct.unpack_from('<H', frame, 70)[0] == 0xdcba
    mask = struct.unpack_from('<8H', raw, 0x0801eeec - 0x08002000)
    words = struct.unpack_from('<34H', frame, 2)
    data = struct.pack('<34H', *(word ^ mask[(i + 1) % 8] for i, word in enumerate(words)))
    crc = 0xffff
    for byte in data[:-2]:
        crc ^= byte
        for _ in range(8):
            crc = (crc >> 1) ^ (0x8408 if crc & 1 else 0)
    assert (crc ^ 0xffff) == struct.unpack_from('<H', data, 66)[0]
    tag = struct.unpack_from('<H', data)[0]
    return (tag >> 12, tag & 0xfff), data[2:-2]


def transmit(raw, data, bands=None):
    radio = Radio(raw, data)
    table = radio.uc.mem_read(0x20000110, 72)
    assert list(struct.iter_unpack('<HHI', table)) == [(i, count, base) for i, (base, count) in enumerate(GROUPS)]
    if bands is None:
        StockStartup.start(radio, radio.nor)
        enabled = list(radio.uc.mem_read(0x2000019b, 7))
        repeat = radio.get(SETTINGS + 25)
    else:
        enabled = [int(i in bands) for i in range(7)]
        radio.uc.mem_write(0x2000019b, bytes(enabled))
        repeat = 2
        radio.put(SETTINGS + 25, repeat)
    assert repeat > 0
    radio.put(0x20000198, 4)  # already on the wireless-copy page
    ticks = radio.send()
    frames = radio.frames[::repeat]
    assert radio.frames == [copy for frame in frames for copy in [frame] * repeat]
    fixed = [(group, index) for group, (_, count) in enumerate(GROUPS[:-1]) for index in range(count)]
    slots = [i for i in range(999) if (data[ATTRIBUTES + i] & 15) < 7 and enabled[data[ATTRIBUTES + i] & 15] == 1]
    expected = fixed + [(8, i) for i in slots] + [(15, 0)]
    parsed = [parse(raw, frame) for frame in frames]
    assert [tag for tag, _ in parsed] == expected
    for (group, index), payload in parsed[:-1]:
        start = GROUPS[group][0] + index * 64
        expected_payload = data[start:start + 64]
        if group == 8:
            expected_payload = expected_payload[:63] + bytes((data[ATTRIBUTES + index],))
        assert payload == expected_payload
    assert parsed[-1][1] == struct.pack('<H', len(frames)) + b'\xff' * 62
    assert ticks == (len(frames) - 1) * 30
    assert not radio.log and not radio.sectors and radio.nor == data
    assert radio.tx_frequencies == [145525000] * len(radio.frames)
    return dict(fixed_blocks=len(fixed), channel_numbers=[i + 1 for i in slots], enabled_bands=enabled,
                unique_frames_including_end=len(frames), fsk_fifo_packets=len(radio.frames),
                copies_per_frame=repeat, inter_frame_timer_ticks=ticks, nor_write_requests=len(radio.log)), frames


def fixture():
    source = bytearray(b'\xff' * FIXTURE_SIZE)
    for group, (base, count) in enumerate(GROUPS[:-1]):
        for index in range(count * 64):
            source[base + index] = (group * 19 + index) % 251
    for index in (2, 64, 128, 998):
        source[ATTRIBUTES + index] = 5 if index == 128 else 0x82
        source[index * 64:(index + 1) * 64] = bytes(range(64))
    target = bytearray(b'\xa5' * FIXTURE_SIZE)
    source[BLUETOOTH_NAME], target[BLUETOOTH_NAME] = SOURCE_NAME, TARGET_NAME
    source[0x1301c] = target[0x1301c] = 1  # 蓝牙启用
    return source, target


def bluetooth_name_exchange(raw, before, after):
    # 两次都模拟同一个目标模块。主控从各自的 NOR 镜像重新加载配置。
    address = bytes.fromhex('1122334455c1')
    request = bluetooth_frame(0x320, b'AirCopy test'.ljust(16, b'\0') + address + b'\0\0')
    reply_names = []
    for image, expected_name in ((before, TARGET_NAME), (after, SOURCE_NAME)):
        radio = StockBluetooth(raw, image)
        command, payload = unpack_bluetooth(radio.send(request))
        assert command == 0x321 and payload == expected_name + b'\0' * 4
        assert radio.uc.mem_read(0x200002d4, 6) == address
        reply_names.append(payload[:16].rstrip(b'\0').decode('ascii'))
    return dict(nor_offset='0x13118', field_bytes=16, aircopy_group=0, aircopy_block_index=4,
                reply_command='0x0321', name_before=reply_names[0], name_after=reply_names[1],
                module_address_from_target_report=True)


def receive(raw, target, frames):
    radio = Radio(raw, target)
    radio.key(EXIT)
    assert radio.get(PHASE) == 1
    corrupt = bytearray(frames[0])
    corrupt[8] ^= 4
    radio.receive(frames[0], fifo_count=32)
    radio.receive(frames[0], bk_status=0x10)
    radio.receive(corrupt)
    assert radio.get(ERRORS, 2) == 2 and radio.get(COUNT, 2) == 0 and not radio.log
    radio.receive_fifo(frames[0])
    radio.receive_fifo(frames[0])
    assert radio.get(COUNT, 2) == 1 and radio.log == [(0x13000, 64, 1)]
    assert radio.nor[0x13000:0x13040] == parse(raw, frames[0])[1]
    assert radio.nor[0x13040:0x14000] == b'\xff' * (4096 - 64)

    # One configuration frame has already overwritten the target while reception is still in progress.
    for frame in frames[1:-1]:
        radio.receive(frame)
    assert radio.get(PHASE) == 1 and radio.get(COUNT, 2) == len(frames) - 1
    assert radio.nor[0x113e6] == 0xff  # final attribute batch remains in RAM until end
    assert radio.nor[0x10380:0x11000] == b'\xff' * (0x11000 - 0x10380)
    radio.receive(frames[-1])
    assert radio.get(PHASE) == 2 and radio.get(COUNT, 2) == radio.get(TOTAL, 2) == len(frames)

    expected = bytearray(target)
    first_write = {ATTRIBUTES: ATTRIBUTES}
    decoded = [parse(raw, frame) for frame in frames[:-1]]
    for (group, index), _ in decoded:
        start = GROUPS[group][0] + index * 64
        first_write.setdefault(start & ~4095, start)
    assert sorted(radio.sectors) == sorted(first_write)
    for sector, start in first_write.items():
        expected[start:sector + 4096] = b'\xff' * (sector + 4096 - start)
    for (group, index), payload in decoded:
        start = GROUPS[group][0] + index * 64
        if group == 8:
            expected[ATTRIBUTES + index] = payload[-1]
            payload = payload[:-1] + b'\xff'
        expected[start:start + 64] = payload
    if radio.nor != expected:
        mismatch = next(i for i, (actual, want) in enumerate(zip(radio.nor, expected)) if actual != want)
        raise AssertionError((hex(mismatch), radio.nor[mismatch], expected[mismatch], radio.log[-8:]))
    assert radio.nor[0x113e6] == 0x82 and radio.nor[0x113e7:0x113ee] == b'\xff' * 7
    assert radio.nor[:0x80] == target[:0x80] and radio.nor[0x11000:0x11002] == b'\xff' * 2
    assert radio.nor[0x1000:0x1040] == bytes(range(63)) + b'\xff'
    assert radio.nor[0x1040:0x1080] == b'\xff' * 64
    assert radio.nor[0x2000:0x2040] == target[0x2000:0x2040] and radio.nor[0x11080] == 0xff
    assert decoded[4][0] == (0, 4) and decoded[4][1][0x18:0x28] == SOURCE_NAME
    assert radio.nor[BLUETOOTH_NAME] == SOURCE_NAME

    dropped = Radio(raw, target)
    dropped.key(EXIT)
    for frame in frames[1:]:
        dropped.receive(frame)
    assert dropped.get(PHASE) == 2 and dropped.get(TOTAL, 2) == len(frames)
    assert dropped.get(COUNT, 2) == len(frames) - 1
    assert dropped.nor[0x13000:0x13040] == target[0x13000:0x13040]
    assert dropped.nor[0x13040:0x13080] == radio.nor[0x13040:0x13080]
    assert radio.screen_text()[:2] == ['AIR COPY(CMP)', 'RCV:150 ALL:150']
    assert dropped.screen_text()[:2] == ['AIR COPY(CMP)', 'RCV:149 ALL:150']

    return dict(unique_frames_received=radio.get(COUNT, 2), end_total=radio.get(TOTAL, 2),
                duplicate_ignored=True, bk_fifo_words_per_interrupt=4, bk_fifo_interrupts_per_frame=9,
                short_fifo_not_dispatched=True, rejected_bad_frames=2,
                write_requests=len(radio.log), erased_sectors=[hex(n) for n in sorted(set(radio.sectors))],
                writes_before_end=True, attributes_flushed_at_end=True,
                vfo_attributes_in_final_attribute_batch_cleared=True,
                bluetooth_name=bluetooth_name_exchange(raw, target, radio.nor),
                dropped_first_frame=dict(received=dropped.get(COUNT, 2), expected=dropped.get(TOTAL, 2),
                                         lcd='AIR COPY(CMP) / RCV:149 ALL:150',
                                         original_first_block_retained=True, next_block_overwritten=True),
                full_nor_matches_expected=True, scope_bytes=len(expected))


def empty_batch(raw, source, target):
    source = bytearray(source)
    source[ATTRIBUTES:ATTRIBUTES + 999] = b'\xff' * 999
    sender, frames = transmit(raw, source, bands=range(7))
    assert not sender['channel_numbers'] and len(frames) == 147
    radio = Radio(raw, target)
    radio.key(EXIT)
    for frame in frames:
        radio.receive(frame)
    assert radio.get(PHASE) == 2 and radio.get(COUNT, 2) == radio.get(TOTAL, 2) == 147
    assert radio.nor[:0x10000] == target[:0x10000]
    assert radio.nor[ATTRIBUTES:ATTRIBUTES + 4096] == b'\xff' * 4096
    return dict(fixed_blocks=146, channel_frames=0, end_total=147,
                channel_record_region_preserved=True, target_attribute_sector_erased=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('stock', type=Path)
    parser.add_argument('--nor', type=Path, help='optional read-only stock 4 MiB or USB NOR archive')
    args = parser.parse_args()
    container = args.stock.read_bytes()
    raw = unpack_firmware(container).raw
    assert sha256(raw).hexdigest() == STOCK_HASH
    source, target = fixture()
    tx, frames = transmit(raw, source, bands=(2,))
    rx = receive(raw, target, frames)
    report = dict(stock_cps_sha256=sha256(container).hexdigest(), stock_app_sha256=STOCK_HASH,
                  group_table=[dict(group=i, start=hex(base), blocks=count, limit=hex(base + count * 64))
                               for i, (base, count) in enumerate(GROUPS)], synthetic_sender=tx,
                  synthetic_receiver=rx, no_eligible_channels=empty_batch(raw, source, target),
                  boot_entry=boot_entry(raw), hardware='not tested')
    if args.nor:
        data = args.nor.read_bytes()
        archive, _ = transmit(raw, data)
        report['archive_sender'] = dict(nor_sha256=sha256(data).hexdigest(), **archive)
    print(json.dumps(report, indent=2, ensure_ascii=False))


if __name__ == '__main__':
    main()
