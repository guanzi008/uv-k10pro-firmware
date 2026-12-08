#!/usr/bin/env python3
"""不连接串口：回放原厂 USB 回复、v7 CDC 寄存器和正式 NOR 日志。"""
import argparse
import base64
import ctypes as ct
import hashlib
import json
from pathlib import Path
import struct
import subprocess
import tempfile

from unicorn import UC_HOOK_CODE
from unicorn.arm_const import UC_ARM_REG_PC, UC_ARM_REG_LR
from compare_stock import STACK, STOCK_HASH
from replay_settings import Original, R
from fwtool import unpack_firmware
from replay_startup_channels import NOR_HASH

ROOT = Path(__file__).resolve().parents[1]
LINE_CODE = bytes.fromhex('16 6c 14 e6 2e 91 0d 40 21 35 d5 40 13 03 e9 80')


def FRAME(body):
    crc = 0xffff
    for byte in body:
        crc ^= byte
        for _ in range(8):
            crc = (crc >> 1) ^ (0x8408 if crc & 1 else 0)
    payload = body + struct.pack('<H', crc ^ 0xffff)
    wire = bytes(v ^ LINE_CODE[i % 16] for i,v in enumerate(payload))
    return b'\xab\xcd' + struct.pack('<H',len(body)) + wire + b'\xdc\xba'


ATTR, COUNT, END = 0x11000, 999, 0xc4000
SESSION = 0x12345678
HELLO = struct.pack('<HHII16x', 700, 4, SESSION, 0)


def request(address, count, data=None, session=SESSION):
    head = struct.pack('<HHIHHI', 707 if data is None else 709, 12, address, count, 0, session)
    return head if data is None else head + data.ljust(128, b'\0')


class Stock(Original):
    def start(self,nor):
        # 原厂正常问答仅依赖启动数据和显示/RF 记录指针。外设分支由硬件边界截住。
        self.nor = nor
        self.run(0x08002ab8,registers=zip(R,(0x0801f768,0x20000000,0x4c8)))
        self.uc.mem_write(0x20000184,struct.pack('<I',0x20002afc))

    def __init__(self, raw, image):
        super().__init__(raw, image)
        self.reply = None
        self.tail = 0
        self.uc.mem_write(0x2000000c, struct.pack('<II',0x20000d78,0x20000df8))
        assert self.uc.mem_read(0x2000005c,16) == struct.pack('<IIII',2,0x0801db85,0x81,0x0801db61)
        for address,callback in ((0x0801de78,self.rearm),(0x0801dee4,self.capture),
                                 (0x0801a1b4,self.skip),(0x08019acc,self.skip)):
            self.uc.hook_add(UC_HOOK_CODE, callback, begin=address, end=address)

    @staticmethod
    def skip(uc,*unused):
        uc.reg_write(UC_ARM_REG_PC, uc.reg_read(UC_ARM_REG_LR))

    def rearm(self,uc,*unused):
        assert tuple(uc.reg_read(r) for r in R[:3]) == (2,0x20001f28,256)
        self.skip(uc)

    def capture(self,uc,*unused):
        assert uc.reg_read(R[0]) == 0x81
        self.reply = bytes(uc.mem_read(uc.reg_read(R[1]),uc.reg_read(R[2])))
        self.skip(uc)

    def send(self, body):
        self.reply = None
        packet = FRAME(body)
        # 执行注册的 EP02 回调，实走 384 B 环形队列，滚动跨回卷边界。
        for off in range(0, len(packet), 64):
            fragment = packet[off:off+64]
            self.uc.mem_write(0x20001f28, fragment)
            self.run(0x0801db84,registers=zip(R,(2,len(fragment))))
        head, = struct.unpack('<H',self.uc.mem_read(0x20000054,2))
        self.uc.mem_write(STACK,struct.pack('<III',0x200004c8,STACK+100,1))
        self.run(0x0800ebd4,registers=zip(R,(0x20001da6,384,self.tail,head)),max_instructions=100000)
        self.tail = self.uc.reg_read(R[0])
        assert self.uc.mem_read(STACK+100,1) == b'\x01' and self.tail == head
        self.run(0x08003468, registers=zip(R,(1,)),max_instructions=100000)
        assert self.reply is not None
        return self.reply


class USB:
    def __init__(self, directory, image):
        bsp = ROOT / 'third_party/k10pro'
        so = directory / 'cps.so'
        subprocess.run(['cc','-std=c11','-O2','-fPIC','-shared','-DK10_FEATURE_WX=1','-Werror','-Wall','-Wextra',
                        '-I'+str(bsp/'tests/mocks'),'-I'+str(bsp/'firmware/include'),
                        '-I'+str(ROOT/'include'),'-I'+str(ROOT/'board'),
                        str(ROOT/'tests/cps_usb_model.c'),str(ROOT/'board/cps_protocol.c'),str(ROOT/'board/cps_bluetooth.c'), str(ROOT/'board/serial_gpio.c'),
                        str(ROOT/'board/companion.c'),
                        str(ROOT/'src/settings.c'), str(ROOT/'board/cps_layout.c'), str(ROOT/'board/cps_picture.c'), str(ROOT/'board/checksum.c'),str(ROOT/'tests/settings_nor.c'),
                        str(bsp/'firmware/src/spi_nor.c'),'-o',str(so)], check=True)
        self.lib = ct.CDLL(str(so))
        self.flash = (ct.c_uint8 * END).in_dll(self.lib, 'flash_model')
        ct.memmove(self.flash, image, END)
        self.lib.model_open.restype = ct.c_bool
        self.lib.cps_usb_configured.restype = ct.c_bool
        self.lib.cps_usb_modified.restype = ct.c_bool
        self.lib.cps_usb_settings_modified.restype = ct.c_bool
        assert self.lib.simulate_boot()
        self.in_packets = []

    def push(self, ep, p):
        self.lib.model_push(ep, p, len(p))

    def pop(self, ep):
        buf = (ct.c_uint8 * 64)()
        n = self.lib.model_pop(ep, buf)
        return None if n < 0 else bytes(buf[:n])

    def control(self, kind, command, value=0, index=0, count=0):
        self.push(0, struct.pack('<BBHHH', kind, command, value, index, count))
        data = b''
        while True:
            packet = self.pop(0)
            if packet is None:
                return data
            data += packet

    def enumerate(self, raw):
        self.lib.model_reset()
        got = self.control(0x80, 6, 0x0100, count=64)
        assert got == raw[0x1c680:0x1c692], got
        cfg = self.control(0x80, 6, 0x0200, count=255)
        assert cfg == raw[0x1c692:0x1c692+75]
        p = 0x1c692 + 75
        for i in range(4):
            want = self.control(0x80, 6, 0x0300+i, 0x409 if i else 0, 255)
            assert want == raw[p:p+raw[p]]
            p += raw[p]
        self.control(0, 5, 7)
        assert self.lib.model_address() == 0
        self.lib.model_status()
        assert self.lib.model_address() == 7
        self.control(0, 9, 1)
        assert self.lib.cps_usb_configured()
        self.control(0x21, 0x20, count=7)
        coding = struct.pack('<IBBB', 38400, 0, 0, 8)
        self.push(0, coding)
        assert self.control(0xa1, 0x21, count=7) == coding
        self.control(0x21, 0x22, 3)
        for ep in (0x81,2,0x83):
            self.control(2,3,0,ep)
            assert self.control(0x82,0,0,ep,2) == b'\1\0'
            self.control(2,1,0,ep)
            assert self.control(0x82,0,0,ep,2) == b'\0\0'

    def wire(self, wire, widths=(64,)):
        out = b''
        self.in_packets.clear()
        ct.c_uint.in_dll(self.lib, "op_count").value = 0
        for i in range(len(wire)):
            if not wire:
                break
            n = widths[i % len(widths)]
            self.push(2, wire[:n])
            wire = wire[n:]
        for _ in range(8):
            self.lib.cps_usb_poll()
            data = self.pop(1)
            if data is not None:
                self.in_packets.append(len(data))
                out += data
        return out

    def send(self, body, widths=(64,)):
        return self.wire(FRAME(body), widths)


def layout_boundaries(lib):
    # PC 合法表来自正常读机线程。遍历 4 MiB 每个对齐页及全部常见包长。
    windows = [
        (0x10000, 896, 0), (0x12000, 2832, 1), (0x13000, 296, 2),
        (0x15000, 16, 3), (0x16000, 4096, 4), (0x1a000, 384, 5),
        (0x1a800, 384, 5), (0x1e000, 256, 6), (0x2e000, 16384, 7),
    ]
    pages = {(base + start, min(size-start, 128)): group for base, size, group in windows
             for start in range(0, size, 128)}
    category = lib.cps_config_group
    category.argtypes = [ct.c_uint32, ct.c_uint]
    category.restype = ct.c_int
    for address in range(0, 4*1024*1024, 128):
        for count in range(153):
            assert category(address, count) == pages.get((address, count), 8), (address, count)
    for (address, count), group in pages.items():
        assert category(address, count) == group
        assert category(address, 0xffffffff) == 8
        for misalignment in range(1,128):
            assert category(address + misalignment, count) == 8
        for high in (0x00400000, 0x08000000, 0x10000000, 0xff000000):
            assert category(address | high, count) == 8
    # PC 保留字段和 Android 单字段请求的形状独立核对。
    allowed = [(0,10),(11,31),(32,34),(35,42),(43,49),(50,52),(64,68),(80,83),
               (96,102),(104,200),(216,246),(248,296)]
    singles = [(0,10),(11,14),(16,30),(32,34),(35,48),(82,83),(100,102)]
    lib.cps_fields_valid.restype = ct.c_bool
    for offset in range(296):
        addr = 0x13000 + offset
        assert bool(lib.cps_fields_valid(2, addr, b'B', b'A', 1)) == any(a <= offset < b for a,b in allowed)
        assert (lib.cps_phone_group(addr, 1) == 2) == any(a <= offset < b for a,b in singles)
    for offset, size in ((7,1), (34,2), (40,8), (112,56), (168,4), (200,56)):
        assert lib.cps_phone_group(0x1e000 + offset, size) == 6
        assert lib.cps_phone_group(0x1e000 + offset, size + 1) == 8
    for offset in (0,1,2,39,169):
        assert lib.cps_phone_group(0x1e000 + offset, 1) == 8
    return len(range(0, 4*1024*1024, 128)) * 153


def verify(directory, raw, data, vectors=None):
    stock = Stock(raw, data)
    s = USB(directory, data)
    shape_cases = layout_boundaries(s.lib)
    for address in (0x17000, 0x1800f):
        old = s.flash[address]
        s.flash[address] = 0
        assert not s.lib.model_open()
        s.flash[address] = old
    s.lib.usb_model_clock(16000000)
    assert not s.lib.model_open()
    s.lib.usb_model_clock(48000000)
    assert s.lib.model_open()
    s.enumerate(raw)
    assert not s.send(request(0,64))
    v7_hello = s.send(HELLO, (1,7,2,13))
    original_hello = stock.send(HELLO)
    assert len(v7_hello) == len(original_hello) == 64 and s.in_packets == [64,0]
    assert v7_hello[:8] == original_hello[:8] and v7_hello[24:28] == original_hello[24:28]
    reads = []
    for first in range(0, COUNT, 128):
        reads.append(request(ATTR+first, min(128, COUNT-first)))
    active = [i for i in range(COUNT) if data[ATTR+i] < 7]
    reads.extend(request(i*64,64) for i in active)
    exchanged = []
    def compare(body):
        reply = s.send(body, (2,1,19,64))
        assert reply == stock.send(body)
        exchanged.append((body, FRAME(body), reply))
    for body in reads:
        compare(body)
    # 一笔 USB bulk 携带两个连续请求：先送完第一笔回复，再从余下输入恢复。
    first, second = request(0,64), request(64,64)
    assert s.wire(FRAME(first)+FRAME(second)) == stock.send(first)+stock.send(second)
    assert not s.lib.cps_usb_modified()
    changed = bytearray(data[0:64])
    changed[24:40] = b'V7 CPS'.ljust(16,b'\0')
    write = request(0,64,changed)
    compare(write)
    assert s.lib.cps_usb_modified() and not s.lib.cps_usb_settings_modified()
    assert bytes(s.flash[:64]) == bytes(stock.nor[:64])
    assert s.send(first) == stock.send(first)
    # 新建 CH999 时保留原槽 CPS 的无名保留位。随后按 PC 顺序提交属性表和删除。
    index = COUNT - 1
    source = 10*64
    block = bytearray(data[source:source+64])
    dest = index * 64
    block[48:60], block[62:64] = data[dest+48:dest+60], data[dest+62:dest+64]
    b = request(dest,64,block)
    compare(b)
    target = bytearray(data[ATTR:ATTR+1024])
    target[index] = data[ATTR+10]
    target[1] = 255
    for off in range(0,1024,128):
        b = request(ATTR+off,128,target[off:off+128])
        compare(b)
    assert bytes(s.flash[ATTR:ATTR+1024]) == bytes(stock.nor[ATTR:ATTR+1024])
    assert bytes(s.flash[dest:dest+64]) == bytes(stock.nor[dest:dest+64])
    assert bytes(s.flash[64:128]) == data[64:128]
    # CPS 普通线程相继读取的 VFO、广播和第一组通用设置。
    sections = [(0x10000,896),(0x12000,2832),(0x13000,296),(0x15000,16),(0x16000,4096),
                (0x1a000,384),(0x1a800,384),(0x1e000,256),(0x2e000,16384)]
    public_frames = 0
    for base,length in sections:
        for off in range(0,length,128):
            n = min(length-off,128)
            addr = base+off
            compare(request(addr,n))
            payload = bytearray(stock.nor[addr:addr+n])
            if addr == 0x10100:
                struct.pack_into('<I',payload,64,14555000)
            if addr == 0x12100:
                struct.pack_into('<I',payload,16,9850000)
            if addr == 0x12700:
                struct.pack_into('<I',payload,8,612000)
            if addr == 0x13000:
                payload[13] = 3 if payload[13] != 3 else 4
            if addr == 0x13100:
                payload[8:16] = b'V7 Radio'
            if addr == 0x15000:
                struct.pack_into('<H',payload,0,15)
            if addr == 0x16f80:
                payload[:16] = b'V7 list 32'.ljust(16,b'\0')
                struct.pack_into('<H',payload,24,998)
            if addr in (0x1a000,0x1a800):
                payload[:16] = b'V7 CONTACT'.ljust(16,b'\0')
                payload[16:24] = b'123'.ljust(8,b'\0')
            if addr == 0x1e000:
                payload[40:48] = b'TEST'.ljust(8,b'\0')
            if addr == 0x2e000:
                payload[24:72] = b'V7 replay'.ljust(48,b'\0')
            if addr == 0x31f00:
                payload[:] = bytes(128)
                struct.pack_into('<I',payload,0,63)
                payload[24:32] = b'LAST MSG'
            if addr == 0x31f80:
                payload[:] = bytes(128)
            compare(request(addr,n,payload))
            assert bytes(s.flash[addr:addr+n]) == bytes(stock.nor[addr:addr+n])
            public_frames += 1
    assert s.lib.cps_usb_settings_modified()
    before = bytes(s.flash)
    # 公开数据窗口内的 CPS 保留字段、附加保护设置及广播第三方内容。
    for addr,n,within in [(0x10100,128,24),(0x12100,128,21),(0x13000,128,42),(0x16f80,128,120),(0x1e000,128,39),(0x2e000,128,5)]:
        invalid = bytearray(s.flash[addr:addr+n])
        invalid[within] ^= 1
        assert not s.send(request(addr,n,invalid))
    assert not s.send(request(0x14000,112))
    s.flash[0x12038] = 51
    assert not s.send(request(0x12000,128))
    s.flash[0x12038] = before[0x12038]
    bad = bytearray(FRAME(first)); bad[-4] ^= 1
    assert not s.wire(bytes(bad)) and not s.send(request(0,64,session=0))
    for addr, count in ((1,64),(COUNT*64,64),(0x11001,128),(0x13000,64),(0x50000,128),
                        (0xc0000,128),(0x08000000,64),(0xffffffc0,64)):
        assert not s.send(request(addr,count))
        assert not s.send(request(addr,count,b'\0'*count))
    bad = bytearray(target[-128:]); bad[-1] ^= 1
    assert not s.send(request(ATTR+896,128,bad))
    assert bytes(s.flash) == before
    s.lib.model_reset()
    assert not s.lib.cps_usb_configured() and s.lib.cps_usb_modified()
    s.enumerate(raw)
    assert not s.send(first)
    s.lib.cps_usb_close()
    assert not s.lib.cps_usb_configured() and not s.lib.cps_usb_modified()
    assert s.lib.model_open() and not s.lib.cps_usb_modified()
    s.lib.cps_usb_close()
    # 官方可选图片的九次 128/8 字节请求。v7 先应答暂存，最后整图验证后发布。
    assert s.lib.model_open()
    s.enumerate(raw)
    assert s.send(HELLO)
    art = struct.pack('<IHH',0x9abc5a5a,1024,0)+bytes((i*53+9)&255 for i in range(1024))
    start = 0x45000
    original_picture = bytes(s.flash[start:start+4096])
    wrong = bytearray(art[:128]); wrong[0] ^= 1
    assert not s.send(request(start,128,wrong))
    assert not s.send(request(start+128,128,art[128:256]))
    for off in range(0,len(art),128):
        chunk = art[off:off+128]
        compare(request(start+off,len(chunk),chunk))
        if off < 1024:
            assert bytes(s.flash[start:start+4096]) == original_picture
    assert bytes(s.flash[start:start+len(art)]) == bytes(stock.nor[start:start+len(art)]) == art
    assert bytes(s.flash[start+len(art):start+4096]) == original_picture[len(art):]
    assert s.send(request(start+1024,8,art[1024:])) and s.lib.cps_usb_modified()
    assert not s.send(request(start,128))
    stock.run(0x08010180,registers=zip(R,(0x20000d78,)))
    assert stock.uc.reg_read(R[0]) == 1
    assert bytes(stock.uc.mem_read(0x20000d78,1024)) == art[8:]
    s.lib.cps_usb_close()
    # 对已经持有日志的机器逐个 SPI 擦除/页写操作注入三种掉电结果。
    base = bytes(s.flash)
    address = 0x13080
    edit = bytearray(base[address:address+128])
    edit[0] ^= 1
    edit[100] ^= 1
    expected = bytearray(base[:0xc0000])
    expected[address:address+128] = edit
    assert s.lib.simulate_boot() and s.lib.settings_import_public(address,bytes(edit),128)
    writes = ct.c_uint.in_dll(s.lib,'op_count').value
    for fault in range(1,writes+1):
        for tear in range(3):
            ct.memmove(s.flash,base,END)
            assert s.lib.simulate_boot()
            ct.c_uint.in_dll(s.lib,'trip').value = fault
            ct.c_uint.in_dll(s.lib,'tear').value = tear
            assert not s.lib.settings_import_public(address,bytes(edit),128)
            assert s.lib.simulate_boot()
            assert bytes(s.flash[:0xc0000]) in (base[:0xc0000], expected)
            assert s.lib.settings_import_public(address,bytes(edit),128)
            assert bytes(s.flash[:0xc0000]) == expected
    picture_cuts = picture_faults(s,data,art)
    if vectors:
        vectors.write_text(''.join(' '.join(base64.b64encode(part).decode() for part in row)+'\n'
                                   for row in exchanged), encoding='ascii')
    return dict(aligned_public_shape_cases=shape_cases, usb_device='36b7:0001', endpoints=['0x02 bulk 64','0x81 bulk 64','0x83 interrupt 8'],
                stock_configuration_bytes=75, cdc_line_baud=38400, stock_matched_read_frames=len(reads),
                stock_matched_write_frames=10, public_group_read_frames=public_frames, public_group_write_frames=public_frames, snapshot_active_channels=len(active), upper_channel=999,
                omitted_table_tail_bytes=25, malformed_or_out_of_scope_rejections=27,
                public_block_power_loss_cases=3*writes, image_write_frames=9, image_power_loss_cases=picture_cuts, hello_version='K10V7', hello_bulk_packets=[64,0], actual_device_connected=False)


def picture_faults(s, image, art):
    flash = s.flash
    start = 0x45000
    data = bytearray(image[:END])
    # 原目标各页均非空，含末页相邻散布数据；方便逐字节比对掉电恢复。
    data[start:start+4096] = bytes((i*17+211)&255 for i in range(4096))
    data[start:start+8] = art[:8]
    foreign = bytearray(data)
    foreign[start] ^= 1
    ct.memmove(flash,bytes(foreign),END)
    assert s.lib.simulate_boot()
    assert not s.lib.settings_picture_block(0,art[:128],128) and bytes(flash)==foreign
    foreign = bytearray(data); foreign[0xc3000] = 0x42
    ct.memmove(flash,bytes(foreign),END)
    assert s.lib.simulate_boot()
    assert not s.lib.settings_picture_block(0,art[:128],128) and bytes(flash)==foreign
    # 以已登记三扇区和第四扇区的机器为阶段起点。
    ct.memmove(flash,bytes(data),END)
    assert s.lib.simulate_boot() and s.lib.settings_picture_workspace(True)
    old = bytes(flash[:0xc0000])
    expected = bytearray(old); expected[start:start+len(art)] = art
    tests=0
    for off in range(0,len(art),128):
        chunk = art[off:off+128]
        stage = bytes(flash)
        assert s.lib.simulate_boot()
        assert s.lib.settings_picture_block(off,chunk,len(chunk))
        complete = bytes(flash)
        writes = ct.c_uint.in_dll(s.lib,'op_count').value
        for point in range(1,writes+1):
            for tear in range(3):
                ct.memmove(flash,stage,END)
                assert s.lib.simulate_boot()
                ct.c_uint.in_dll(s.lib,'trip').value=point
                ct.c_uint.in_dll(s.lib,'tear').value=tear
                assert not s.lib.settings_picture_block(off,chunk,len(chunk))
                assert s.lib.simulate_boot(), (off,point,tear)
                assert bytes(flash[:0xc0000]) in ((old,expected) if off==1024 else (old,)), (off,point,tear)
                assert s.lib.settings_picture_block(off,chunk,len(chunk)), ('retry',off,point,tear)
                assert bytes(flash[:0xc0000]) == (expected if off==1024 else old)
                tests += 1
        ct.memmove(flash,complete,END)
    return tests


def main():
    p=argparse.ArgumentParser()
    p.add_argument('--stock', type=Path, required=True); p.add_argument('--nor',type=Path,required=True)
    p.add_argument('--vectors',type=Path,help='向指定临时文件导出官方 PC 离线比对向量')
    a=p.parse_args()
    raw=unpack_firmware(a.stock.read_bytes()).raw
    data=a.nor.read_bytes()
    assert hashlib.sha256(raw).hexdigest()==STOCK_HASH and hashlib.sha256(data).hexdigest()==NOR_HASH
    with tempfile.TemporaryDirectory(prefix='k10-cps-model-') as work:
        print(json.dumps(verify(Path(work),raw,data,a.vectors),ensure_ascii=False,indent=2))
if __name__ == '__main__':
    main()
