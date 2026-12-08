#!/usr/bin/env python3
"""以原厂 USART3 DMA 与 v7 ELF 核对正常蓝牙模块状态、名称、已连接手机的配置读写。"""
import argparse
import hashlib
import io
import json
from pathlib import Path
import struct
import tempfile
import zipfile

from elftools.elf.elffile import ELFFile
from unicorn import Uc, UC_ARCH_ARM64, UC_MODE_ARM, UC_HOOK_CODE, UC_HOOK_MEM_WRITE
from unicorn import arm64_const as a64
from compare_stock import STACK, STOCK_HASH
from fwtool import unpack_firmware
from replay_cps import SESSION, Stock
from replay_cps_panel import PanelCDC
from replay_settings import R, Storage, END, OWNER
from replay_startup_channels import NOR_HASH

UART, DMA, CH, MAP = 0x40004800, 0x40020000, 0x4002006c, 0x4001000c
PB, RCC, RING = 0x50000400, 0x40021000, 200
WORD = struct.Struct('<I')


def crc16(data):
    crc = 0xffff
    for v in data:
        crc ^= v
        for _ in range(8):
            crc = (crc >> 1) ^ (0x8408 if crc & 1 else 0)
    return crc ^ 0xffff


def frame(command, data=b''):
    body = struct.pack('<HH', command, len(data)) + data
    return b'\xab\xcd' + struct.pack('<H', len(body)) + body + struct.pack('<H', crc16(body)) + b'\xdc\xba'


def unpack(p):
    assert p[:2] == b'\xab\xcd' and p[-2:] == b'\xdc\xba', p
    n, cmd, size = struct.unpack_from('<HHH', p, 2)
    assert n == len(p)-8 == size+4
    assert crc16(p[4:-4]) == struct.unpack_from('<H',p,len(p)-4)[0]
    return cmd, p[8:-4]


def config(address, count, data=None, session=SESSION):
    write = data is not None
    payload = struct.pack('<IHBBI',address,count,int(write),0,session)
    return frame(709 if write else 707,payload + (data.ljust(128,b'\0') if write else b''))


class DMAWire:
    def attach(self):
        self.wire = bytearray()
        self.wraps = 0
        self.uc.hook_add(UC_HOOK_MEM_WRITE, self.uart_sent, begin=UART+4,end=UART+4)
        self.write32(UART, 0x40)

    def read32(self, address):
        return WORD.unpack(self.uc.mem_read(address,4))[0]

    def write32(self, address, value):
        self.uc.mem_write(address, WORD.pack(value))

    def uart_sent(self, uc, access, address, size, value, context):
        self.wire.append(value & 255)

    def inject(self,p):
        base = self.read32(CH+12)
        left = self.read32(CH+4)
        assert self.read32(CH) & 1 and self.read32(CH+8)==UART+4 and 0 < left <= RING
        flags = self.read32(DMA)
        for byte in p:
            self.uc.mem_write(base + RING-left,bytes([byte]))
            left -= 1
            if left == RING//2:
                flags |= 4 << 20
            if not left:
                self.wraps += 1
                flags |= 2 << 20
                left = RING
        self.write32(CH+4,left)
        self.write32(DMA,flags)


class Factory(DMAWire,Stock):
    def __init__(self, raw, nor):
        super().__init__(raw,nor)
        self.uc.mem_map(0x40000000,0x30000)
        self.uc.mem_map(0x50000000,0x2000)
        self.run(0x0800f704)
        assert self.uc.mem_read(0x20002500,16) == nor[0x13118:0x13128]
        def clocks(uc,*unused):
            uc.mem_write(uc.reg_read(R[0]),WORD.pack(48000000)*3)
            self.skip(uc)
        self.uc.hook_add(UC_HOOK_CODE,clocks,begin=0x0801b88c,end=0x0801b88c)
        self.uc.hook_add(UC_HOOK_CODE,self.skip,begin=0x0801d6ec,end=0x0801d6ec)
        self.run(0x0801923a,0x08019242)
        self.run(0x0801b224,registers=zip(R,(1,)))
        self.attach()

    def send(self,p):
        self.wire.clear()
        self.inject(p)
        head = self.run(0x0801b068)
        self.uc.mem_write(STACK,struct.pack('<III',0x200004c8,STACK+128,2))
        self.tail = self.run(0x0800ebd4,registers=zip(R,(0x20002300,RING,self.tail,head)),max_instructions=100000)
        if self.uc.mem_read(STACK+128,1) == b'\1':
            self.run(0x08003468,registers=zip(R,(2,)),max_instructions=100000)
        return bytes(self.wire)


class Radio(DMAWire,PanelCDC):
    def bluetooth(self):
        self.call('panel_key',2,35)
        assert self.call('cps_usb_bluetooth_state') == 1 and not self.call('cps_usb_configured')
        self.attach()

    def send(self,p):
        self.wire.clear()
        for i in range(0,len(p),20):
            self.inject(p[i:i+20])
            self.call('panel_poll',40)
        for _ in range(160):
            self.call('cps_usb_poll')
        return bytes(self.wire)


def verify(raw,elf,initial):
    image = bytearray(initial)
    image[0x11000+22] = 0xa5
    image[0x1301c] = 1
    image[0x13118:0x13128] = b'UV-K10 Pro TEST\0'
    stock = Factory(raw,image)
    dev = Radio(elf,image)
    dev.enter()
    # 先模拟占用的 DMA 资源，失败后当前 USB 会话仍可继续读机。
    dev.write32(RCC+0x38,dev.read32(RCC+0x38)|1)
    dev.write32(CH,1)
    assert not dev.call('cps_usb_select_bluetooth',1) and dev.call('cps_usb_configured')
    dev.write32(CH,0)
    dev.write32(UART+8,53)
    dev.write32(UART+16,0x10)
    dev.bluetooth()
    for reg in (CH,CH+4,CH+8,MAP,UART+8,UART+12,UART+16,UART+20,PB,PB+0x24):
        mask = (15<<8 | 15<<12) if reg==PB+0x24 else (15<<20) if reg==PB else 0xffffffff
        assert dev.read32(reg)&mask == stock.read32(reg)&mask,(hex(reg),hex(dev.read32(reg)),hex(stock.read32(reg)))
    hello = frame(700,struct.pack('<II16x',SESSION,0))
    assert not dev.send(hello)
    info = frame(0x320,b'Test module 1.0'.ljust(16,b'\0') + bytes(range(6)) + b'\0\0')
    assert unpack(dev.send(info)) == unpack(stock.send(info)) == (0x321, bytes(image[0x13118:0x13128])+b'\0'*4)
    for body,stage in ((frame(0x322),2),(frame(0x323,b'\1\0\0\0'),3)):
        assert not stock.send(body) and not dev.send(body)
        assert stock.uc.mem_read(0x20000162,1)[0] == dev.call('cps_usb_bluetooth_state') == stage
    assert unpack(stock.send(hello))[0] == 701
    kind,device = unpack(dev.send(hello))
    assert kind == 701 and device.split(b'\0',1)[0] == dev.version.encode('ascii') and len(device)==52
    index = 22
    address = index*64
    assert unpack(dev.send(config(address,64))) == unpack(stock.send(config(address,64)))
    old = bytes(image[address:address+64])
    new = bytearray(old)
    struct.pack_into('<I',new,0,43312500)
    write = config(address,64,bytes(new))
    assert unpack(dev.send(write)) == unpack(stock.send(write)) == (710,WORD.pack(address))
    assert dev.call('cps_usb_modified')
    assert bytes(stock.nor[address:address+64]) == bytes(image[address:address+64]) == new
    assert image[0x11000+index] == stock.nor[0x11000+index] == 0xa5
    for group,count in ((address,64),(0x10000,128),(0x15000,16)):
        assert dev.send(config(group,count)) == stock.send(config(group,count))
    vfo = bytearray(image[0x10040:0x10080])
    vfo[16] = 1 if vfo[16] == 0 else 0
    mw = bytearray(image[0x12508:0x12588])
    struct.pack_into('<I',mw,0,93000)
    fields = {0x13011:b'\x0c',0x130f8:b'HELLO K10'.ljust(16,b'\0'),
              0x13118:b'K10 TEST'.ljust(16,b'\0'),0x1a0f0:b'CONTACT'.ljust(16,b'\0')+b'1234'.ljust(8,b'\0'),
              0x10040:bytes(vfo),0x12508:bytes(mw),0x15000:bytes(image[0x15000:0x15002])}
    for group,data in fields.items():
        p = config(group,len(data),data)
        assert unpack(dev.send(p)) == unpack(stock.send(p)) == (710,WORD.pack(group)), hex(group)
        assert dev.send(config(group,len(data))) == stock.send(config(group,len(data))),hex(group)
        assert bytes(image[group:group+len(data)]) == bytes(stock.nor[group:group+len(data)]) == data
    assert unpack(dev.send(info)) == (0x321, fields[0x13118]+b'\0'*4)
    # 原厂在收到全局设置后，需退出写频/重新装载后才会重新发布名称。
    assert not dev.send(config(0x13034,2,b'XY')) and not dev.send(config(0x130f9,15,b'Q'*15))
    assert not dev.send(config(address,64,session=0))
    bad = bytearray(write)
    bad[-4] ^= 1
    assert not dev.send(bad) and not stock.send(bad)
    assert not dev.send(config(0x20000,64))
    assert not dev.send(frame(0x323,b'\0\0\0\0'))
    assert not stock.send(frame(0x323,b'\0\0\0\0'))
    assert stock.uc.mem_read(0x20000162,1)[0] == dev.call('cps_usb_bluetooth_state') == 2
    assert not dev.send(write)
    assert not dev.send(frame(0x323,b'\1\0\0\0')) and not dev.send(write)
    assert unpack(dev.send(hello))[0] == 701
    dev.inject(b'\0'*RING)
    dev.call('cps_usb_poll')
    assert not dev.send(write)
    assert unpack(dev.send(hello))[0] == 701
    dev.write32(UART,0x48)
    dev.call('cps_usb_poll')
    dev.write32(UART,0x40)
    assert not dev.send(write)
    dev.call('panel_key',1,80)
    assert not dev.call('cps_usb_bluetooth_state') and not dev.call('cps_usb_configured')
    assert dev.read32(CH)==0 and dev.read32(UART+12)==0 and dev.call('cps_usb_modified')
    assert dev.read32(UART+8)==53 and dev.read32(UART+16)==0x10
    result = dev.exit()
    return dict(factory=STOCK_HASH,uart='USART3 / PB10 TX / PB11 RX / AF4',
                baud_brr_48mhz=stock.read32(UART+8),dma_channel=6,dma_bytes=RING,
                factory_ring_wraps=stock.wraps,v7_ring_wraps=dev.wraps,module_name_exchange=True,
                module_states=[1,2,3,2],normal_writes=1+len(fields),normal_readback_families=[
                    'channel','64-byte VFO','bookmark','side key','welcome text','BLE device name','contact','MW'],
                rehandshake_after_disconnect_and_uart_fault=True,usb_released_while_ble_active=True,
                panel_exit=result,hardware_capture=False)


def cuts(initial):
    with tempfile.TemporaryDirectory(prefix='k10-mobile-fields-') as tmp:
        s = Storage(Path(tmp))
        total=0
        for address,data in ((0x130f8,b'MOBILE WELCOME'.ljust(16,b'\0')),
                             (0x1a0f0,b'TESTCONTACT'.ljust(16,b'\0')+b'12345678')):
            baseline = bytearray(initial[:END])
            baseline[OWNER:END]=b'\xff'*(END-OWNER)
            s.start(baseline)
            assert s.lib.settings_import_public(address,data,len(data))
            ops = s.ops()
            expected = bytearray(baseline[:OWNER])
            expected[address:address+len(data)] = data
            for i in range(1,len(ops)+1):
                for tear in range(3):
                    s.start(baseline)
                    s.var('trip').value=i
                    s.var('tear').value=tear
                    assert not s.lib.settings_import_public(address,data,len(data))
                    assert s.lib.simulate_boot()
                    observed = bytes(s.data[:OWNER])
                    assert observed == expected or observed == baseline[:OWNER],(hex(address),i,tear)
                    total+=1
        return total


def check_android(apk):
    digest=hashlib.sha256(apk.read_bytes()).hexdigest()
    assert digest=='0395fa0332d025da73a39aad49b01eaedfe59e8296f17df56fa937ff9b83b326'
    with zipfile.ZipFile(apk) as package:
        table=json.loads(package.read('assets/flutter_assets/assets/K8.json'))['table']
        elf=ELFFile(io.BytesIO(package.read('lib/arm64-v8a/libapp.so')))
        code=next(s for s in elf.iter_segments() if s['p_type']=='PT_LOAD' and
                  s['p_vaddr'] <= 0x771bb0 < s['p_vaddr']+s['p_filesz'])
    assert (table['channel_list']['byteSize'],table['channel_list']['maxCount'])==(64,999)
    assert table['vfo']['byteSize']==64 and table['dtmfLinkman']['byteSize']==24
    f=next(f for f in table['startup_settings']['fields'] if f.get('key')=='bleDeviceName')
    assert int(f['addr'],16)+f['offset']==0x13118 and f['length']==16
    # 只代替 Dart List 的迭代器与下标读取。CRC 的循环、每一位移位和返回值运行 APK 的 ARM64。
    uc=Uc(UC_ARCH_ARM64,UC_MODE_ARM)
    uc.mem_map(0x771000,0x1000)
    start=0x771000-code['p_vaddr']
    uc.mem_write(0x771000,code.data()[start:start+4096])
    ram=0x1000000
    uc.mem_map(ram,0x10000)
    iterator,array=ram+0x101,ram+0x201
    uc.mem_write(iterator+11,WORD.pack(array))
    def make_iterator(uc,*unused):
        uc.reg_write(a64.UC_ARM64_REG_X0,iterator)
        uc.reg_write(a64.UC_ARM64_REG_PC,0x771be0)
    def element(uc,*unused):
        index=int.from_bytes(uc.mem_read(uc.reg_read(a64.UC_ARM64_REG_X15),8),'little')//2
        uc.reg_write(a64.UC_ARM64_REG_X0,payload[index]*2)
        uc.reg_write(a64.UC_ARM64_REG_PC,0x771c54)
    uc.hook_add(UC_HOOK_CODE,make_iterator,begin=0x771bd0,end=0x771bd0)
    uc.hook_add(UC_HOOK_CODE,element,begin=0x771c48,end=0x771c48)
    tests=(b'',b'123456789',frame(700,struct.pack('<II16x',SESSION,0))[4:-4],
           config(22*64,64)[4:-4],config(0x13011,1,b'\x0c')[4:-4],bytes(range(256)))
    for payload in tests:
        uc.mem_write(iterator+15,struct.pack('<Qq',len(payload),-1))
        for reg,value in ((a64.UC_ARM64_REG_X1,array),(a64.UC_ARM64_REG_X15,ram+0x9000),
                          (a64.UC_ARM64_REG_X26,ram+0x1000),(a64.UC_ARM64_REG_LR,ram+0xf000)):
            uc.reg_write(reg,value)
        uc.emu_start(0x771bb0,ram+0xf000,count=200000)
        assert uc.reg_read(a64.UC_ARM64_REG_PC)==ram+0xf000 and uc.reg_read(a64.UC_ARM64_REG_X0)==crc16(payload)
    return dict(apk_sha256=digest,profile='K8',native_crc_cases=len(tests))


def compare_android_nor(raw, elf, snapshot, apk):
    with zipfile.ZipFile(apk) as package:
        table = json.loads(package.read('assets/flutter_assets/assets/K8.json'))['table']
    stock = Factory(raw, bytearray(snapshot))
    dev = Radio(elf, bytearray(snapshot))
    dev.enter()
    dev.bluetooth()
    info = frame(0x320, b'Module'.ljust(24, b'\0'))
    assert dev.send(info) == stock.send(info)
    for message in (frame(0x322), frame(0x323, b'\1\0\0\0')):
        assert not dev.send(message) and not stock.send(message)
    hello = frame(700, struct.pack('<II16x', SESSION, 0))
    observed, reference = unpack(dev.send(hello)), unpack(stock.send(hello))
    assert observed[0] == reference[0] == 701 and observed[1][16:20] == reference[1][16:20]

    attrs = snapshot[0x11000:0x11000 + 999]
    active = [index for index, attr in enumerate(attrs) if (attr & 15) < 7]
    cases = {(64 * index, 64) for index in active}
    cases.update((0x11000 + offset, min(128, 999 - offset)) for offset in range(0, 999, 128))
    for key in ('vfo', 'scanning_list', 'dtmfLinkman', 'toenLinkman'):
        group = table[key]
        size = group['byteSize']
        cases.update((int(group['addr'], 16) + size * index, size) for index in range(group['maxCount']))
    cases.add((0x1e007, 1))
    for key in ('startup_settings', 'keyboard_settings', 'noaa', 'gen_freq', 'general_settings',
                'channel_settings', 'radio_settings', 'basic_settings', 'simulated_settings',
                'simulated_frequency_settings', 'tone', 'dtmf', 'FM_settings', 'LW_settings',
                'MW_settings', 'SW_settings'):
        for item in table[key]['fields']:
            addr = int(item['addr'], 16) + item['offset']
            if 0x14000 <= addr < 0x15000 and addr != 0x14060:
                continue
            for offset in range(0, item['length'], 128):
                cases.add((addr + offset, min(128, item['length'] - offset)))
    for addr, count in sorted(cases):
        request = config(addr, count)
        packet = dev.send(request)
        assert packet and packet == stock.send(request), (hex(addr), count)
        assert unpack(packet)[1][8:] == snapshot[addr:addr + count], (hex(addr), count)
    assert dev.nor == snapshot and stock.nor == snapshot

    # Copy a real frequency from another saved record in the same band.
    first, second = next((a, b) for a in active for b in active
                         if (attrs[a] & 15) == (attrs[b] & 15) and
                         snapshot[a*64:a*64+4] != snapshot[b*64:b*64+4])
    edited = snapshot[second*64:second*64 + 4] + snapshot[first*64 + 4:(first + 1)*64]
    fields = (
        (first*64, edited),
        (0x11000 + first, bytes([attrs[first] & 15])),
        (0x13010, bytes([0 if snapshot[0x13010] else 1])),
        (0x1e007, bytes([snapshot[0x1e007] ^ 4])),
        (0x1e0a8, edited[:4]),
    )
    for addr, data in fields:
        request = config(addr, len(data), data)
        assert unpack(dev.send(request)) == unpack(stock.send(request)) == (710, WORD.pack(addr))
        request = config(addr, len(data))
        packet = dev.send(request)
        assert packet == stock.send(request)
        assert unpack(packet)[1][8:] == data

    # Exercise the keep-high-nibble rule in a separate in-memory scenario.
    address = 0x11000 + first
    dev.nor[address] |= 0xa0
    request = config(address, 1, bytes([attrs[first] & 15]))
    assert unpack(dev.send(request)) == (710, WORD.pack(address))
    assert dev.nor[address] == (attrs[first] & 15) | 0xa0
    return dict(stock_nor_read_cases=len(cases), write_readbacks=len(fields),
                matching_band_preserves_high_bits=True)


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('stock',type=Path)
    p.add_argument('elf',type=Path)
    p.add_argument('nor',type=Path)
    p.add_argument('--apk',type=Path,help='可选的官方 Android 1.1.0-68 安装包')
    args=p.parse_args()
    raw=unpack_firmware(args.stock.read_bytes()).raw
    image=args.nor.read_bytes()
    assert hashlib.sha256(raw).hexdigest()==STOCK_HASH and hashlib.sha256(image).hexdigest()==NOR_HASH
    result=verify(raw,args.elf,image)
    result['cross_page_power_loss_cases']=cuts(image)
    if args.apk:
        result['android']=check_android(args.apk)
        result['android'].update(compare_android_nor(raw,args.elf,image,args.apk))
    print(json.dumps(result,ensure_ascii=False,indent=2))


if __name__=='__main__':
    main()
