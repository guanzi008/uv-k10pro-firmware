#!/usr/bin/env python3
"""由普通信道 ADC 或收件页输入定向短信，核对原厂应答帧、定时和取消条件。"""
import argparse
import hashlib
import json
from pathlib import Path
from unicorn import UC_HOOK_CODE
from unicorn.arm_const import UC_ARM_REG_LR, UC_ARM_REG_PC, UC_ARM_REG_R4, UC_ARM_REG_R5

from compare_stock import STOCK_HASH
from fwtool import unpack_firmware
from replay_aprs import Official, R, radio_audio, sample_nor
from replay_aprs_history import OriginalHistory, framed
from replay_aprs_schedule import complete, tick
from replay_voice_tx import DeviceTx

# SOURCE BGTEST-12, DEST APTEST-3，带 UI control 和无三层协议 PID。
HEADER = bytes.fromhex('82a0a88aa6a866848ea88aa6a87903f0')


class FactoryReplies(OriginalHistory):
    def __init__(self, raw, nor):
        super().__init__(raw, nor)
        self.sent = []
        self.uc.mem_write(0x200000b3, b'\1')  # 普通接收已开机。
    def observe(self, uc, address, *args):
        if address == 0x08005370:
            return  # 运行原厂发送准备和 AX.25/FCS 生成。
        if address == 0x0800542c:
            ptr, n = (uc.reg_read(r) for r in R[:2])
            self.sent.append(bytes(uc.mem_read(ptr, n)))
        super().observe(uc, address, *args)

    def replies(self, frame):
        self.receive(frame)
        countdown = self.uc.mem_read(0x20000167, 1)[0]
        for i in range(countdown):
            self.run(0x0800d3bc, 0x0800d376 if i+1 < countdown else 0x0800d3e2,
                     [(UC_ARM_REG_R4, 0), (UC_ARM_REG_R5, 1)])
        return self.sent


def wire(d):
    if not d.read32(0x40014400):
        return None
    owner = d.read32(d.symbol['owner'])
    ptr, n = d.read32(owner), d.uc.mem_read(owner+4, 1)[0]
    return bytes(d.uc.mem_read(ptr, n))


def scenario(raw, elf, name, *, message=b'HELLO{37', to=b'AA1ABC-12', delay=0,
             auto=True, mask=255, page=False, gate='', store=True):
    nor = sample_nor(b'', delay=80)
    nor[22*64+61] = 1
    nor[0x1300c] = 0
    nor[0x1e007] = mask
    nor[0x1e025:0x1e027] = bytes((auto, delay))
    nor[0x1e0c8:0x1e0cd] = b'HERE\0'
    d = DeviceTx(elf, nor)
    saved = []
    address = d.symbol['settings_aprs_history_page'] & ~1

    def commit(uc, *_):
        ptr, buf = (uc.reg_read(r) for r in R[:2])
        if store:
            nor[ptr:ptr+256] = bytes(uc.mem_read(buf, 256))
            saved.append(ptr)
        uc.reg_write(R[0], int(store))
        uc.reg_write(UC_ARM_REG_PC, uc.reg_read(UC_ARM_REG_LR))
    d.uc.hook_add(UC_HOOK_CODE, commit, begin=address, end=address)

    frame = framed(HEADER + b':' + to.ljust(9) + b':' + message)
    factory = FactoryReplies(raw, nor)
    expected = factory.replies(frame)
    if page:
        assert d.call('receiver_start', 9, 435550000, 2, 5) == 0
    d.event = 4
    tick(d, 20)
    tick(d, 21)
    samples = radio_audio(Official(raw, nor).air(frame, 80), 1200, start_phase=0.54, noise=150)
    for offset in range(0, len(samples), 96):
        now = 30 + offset // 96 * 12
        d.pcm(samples[offset:offset+96], now)
        tick(d, now)
        assert not wire(d), (name, 'carrier busy')
    if gate == 'cable':
        d.ptt(True, 0, now+1)
        d.ptt(True, 4, now+51)
    if gate == 'changed_channel':
        d.call('panel_key', 10, now+1)
    if gate == 'stale_carrier':
        now += 900
    d.event = 8
    for i in range(6):
        now += 10
        tick(d, now)
        if wire(d):
            break
    actual = []
    first = wire(d)
    if first:
        assert d.rf_register[0x33] & 32
        actual.append(first)
        bits = complete(d)
        now += (bits * 1000 + 1199) // 1200
        tick(d, now)
        assert not wire(d) and not d.rf_register[0x33] & 32
        if len(expected) == 2:
            after = delay*1000 or 100
            if gate == 'cancel_after_ack':
                d.ptt(True, 0, now+1)
                d.ptt(False, 0, now+40)
            tick(d, now+after-1)
            assert not wire(d)
            tick(d, now+after)
            if wire(d):
                actual.append(wire(d))
                complete(d)
                tick(d, now+after+1000)
    if gate or not store or name == 'malformed_id':
        # 显式取消、队列过期、落盘失败和畸形序号不触发后续自动发射。
        assert len(actual) == int(gate == 'cancel_after_ack'), (name, actual)
        if actual:
            assert actual == expected[:1]
        if name == 'malformed_id':
            assert expected and b':ack0' in expected[0]
    else:
        assert actual == expected, (name, actual, expected)
    assert not wire(d) and not d.rf_register[0x33] & 32, (name, actual, expected)
    return {'factory_frames': len(expected), 'v7_frames': len(actual), 'inbox_writes': len(saved)}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('stock', type=Path)
    p.add_argument('elf', type=Path)
    a = p.parse_args()
    raw = unpack_firmware(a.stock.read_bytes()).raw
    assert hashlib.sha256(raw).hexdigest() == STOCK_HASH
    cases = {'normal': {}, 'inbox': {'page': True}, 'delayed': {'delay': 3},
             'delay_inbox': {'page': True, 'delay': 2}, 'ack_only': {'auto': False},
             'leading_zero': {'message': b'HELLO{005'}, 'five_digits': {'message': b'TEST{98123'},
             'already_auto': {'message': b'AA:HERE{5'}, 'no_id': {'message': b'HELLO'},
             'ack_frame': {'message': b'ack2'}, 'foreign_call': {'to': b'AA1ABC-11'},
             'filtered': {'mask': 1}, 'malformed_id': {'message': b'HELLO{AZ0'},
             'store_failed': {'store': False}, 'cable': {'gate': 'cable'},
             'changed_channel': {'gate': 'changed_channel'}, 'stale': {'gate': 'stale_carrier'},
             'cancel_after_ack': {'gate': 'cancel_after_ack', 'delay': 2}}
    print(json.dumps({name: scenario(raw, a.elf, name, **opts) for name, opts in cases.items()}, indent=2))


if __name__ == '__main__':
    main()
