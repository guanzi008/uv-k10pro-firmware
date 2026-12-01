#!/usr/bin/env python3
"""验证原厂附件版本/手机位置的只读菜单，以及普通主屏 UART 收包和写频页所有权。"""
import argparse
import hashlib
import json
import struct
from pathlib import Path
from unicorn import UC_HOOK_CODE

from replay_bluetooth import CH, DMA, RCC, UART, DMAWire, Factory, R, SESSION, config, frame, unpack
from replay_factory_menu import Menu
from replay_startup_channels import NOR_HASH
from compare_stock import STOCK_HASH
from fwtool import unpack_firmware


class Original(Factory):
    def __init__(self, raw, nor):
        super().__init__(raw,nor)
        self.run(0x08002ab8, registers=zip(R,(0x0801f768, 0x20000000, 0x4c8)))
        self.run(0x0800f704)

    def display(self, item, axis=0, chinese=False):
        buf = 0x20001000
        self.uc.mem_write(buf, bytes(100))
        self.write32(buf,buf+20)
        self.write32(buf+4,buf+60)
        self.uc.mem_write(0x20002f2d,bytes((item,)))
        self.write32(0x20000228,axis)
        self.run(0x08013758,registers=zip(R,(buf,buf+4,buf+8)),max_instructions=180000)
        pointer = self.read32(buf+4*int(chinese and self.uc.mem_read(buf+8,1)[0]))
        return bytes(self.uc.mem_read(pointer,16)).split(b'\0')[0].decode('gb2312')


    def confirm(self, item):
        self.uc.mem_write(0x20002f2d,bytes((item,)))
        pcs = []
        h = self.uc.hook_add(UC_HOOK_CODE,lambda uc,pc,*_: pcs.append(pc))
        try:
            self.run(0x08010910)
        finally:
            self.uc.hook_del(h)
        # 原厂确认程序只对 0/GNSS 和 2/BT 两个开关执行设置动作。
        assert pcs == [0x08010910,0x08010912,0x08010914,0x08010916,0x08010918,
                       0x0801091a,0x0801091c,0x0801091e,0x08010920,0x08010928]
        return [hex(pc) for pc in pcs]


class View(DMAWire,Menu):
    def send(self, data):
        self.wire.clear()
        for at in range(0,len(data),16):
            self.inject(data[at:at+16])
            self.call('panel_poll',self.time)
        for _ in range(72):
            self.call('cps_bt_background_poll')
        return bytes(self.wire)

    def locate(self, item):
        self.open()
        self.key(12,12,17)  # 基本 → 主机信息 → 附件
        for _ in range(6):
            name = self.draw()[2]
            if name == item:
                self.key(17)
                return
            self.key(13)
        raise AssertionError(item)


def hello(ns=b'S',ew=b'W',lat=31123456,lon=120490123,alt=257,valid=True):
    b = bytearray(24)
    struct.pack_into('<I',b,0,SESSION)
    b[8:11] = bytes((int(valid),)) + ns + ew
    struct.pack_into('<III',b,12,lat,lon,alt)
    return frame(700,b)


def check(raw, elf, initial):
    nor=bytearray(initial)
    nor[0x1301c]=1
    stock=Original(raw,nor)
    confirm = {row:stock.confirm(row) for row in (3,4)}
    d=View(elf,nor)
    d.attach()
    d.call('side_keys_init')
    assert d.read32(CH) & 1 and d.read32(UART+8)==417
    d.locate('蓝牙固件')
    assert d.draw()[4] == stock.display(3) == ''
    d.key(17,13,17)
    assert d.draw()[4] == stock.display(4,chinese=True) == '无定位信息'
    d.key(17,12,17)
    versions=[]
    info=frame(0x320,b'UVK-BT.1.2.3'.ljust(16,bytes(1))+bytes(range(8)))
    for version in ('UVK-BT.1.2.3','UVK-BT-012345678'):
        info=frame(0x320,version.encode().ljust(16,bytes(1))+bytes(range(8)))
        assert d.send(info)==stock.send(info)
        versions.append(d.draw()[4])
        assert versions[-1] == stock.display(3) == version
    bad=bytearray(frame(0x320,b'BAD'.ljust(16,bytes(1))+bytes(8)))
    bad[-4]^=1
    assert not d.send(bad) and d.draw()[4]==versions[-1]
    d.key(17,13,17)
    assert not d.send(hello())  # 未有模块连接通知。
    assert d.draw()[4]=='无定位信息'
    for p in (frame(0x322),frame(0x323,b'\1\0\0\0')):
        assert not stock.send(p) and not d.send(p)
    axes=[]
    for p in (hello(),hello(b'N',b'E',0,0),hello(b'N',b'E',90000000,180000000),
              hello(b'S',b'W',123599999,145599999,5,False)):
        assert unpack(d.send(p))[0] == unpack(stock.send(p))[0] == 701
        latitude = d.draw()[4]
        assert latitude==stock.display(4,0)
        d.key(13)
        longitude = d.draw()[4]
        assert longitude==stock.display(4,1)
        axes.append([latitude,longitude])
        d.key(12)
    old=bytes(nor)
    for p in (config(0,64),config(0,64,bytes(64))):
        assert not d.send(p)
    assert bytes(nor)==old and not d.changes and not d.rf_register[0x33]&32
    # 过载不能使只读流取得配置权限，断线撤销位置更新的入口，已显示的位置保留。
    d.write32(DMA,1<<23)
    d.call('cps_bt_background_poll')
    assert not d.send(config(0,64,bytes(64)))
    assert not d.send(frame(0x323,bytes(4))) and not d.send(hello())
    d.key(18,18,18)
    assert not d.call('factory_menu_active') and d.call('receiver_current')==0
    # 切到写频界面后先释放后台 UART/DMA，显式选择蓝牙使用原通道。退出后恢复只读监听。
    passive=d.read32(CH+12)
    d.key(17,13)
    assert d.call('receiver_current')==7 and not d.read32(CH)&1
    d.key(2)
    assert d.read32(CH)&1 and d.read32(CH+12)!=passive
    d.key(18)
    assert d.call('receiver_current')==0 and d.read32(CH)&1 and d.read32(CH+12)==passive
    assert not d.send(config(0,64,bytes(64))) and not d.rf_register[0x33]&32
    # 受保护机身不回答主屏写频握手、配置及公开名称；其自身模块仍可显示自报版本。
    nor[0x18000]=1
    assert not d.send(info)
    d.send(frame(0x322));d.send(frame(0x323,b'\1\0\0\0'))
    assert not d.send(hello()) and not d.send(config(0,64))
    # 按原常规设置关闭蓝牙；已经被其它业务占有的 DMA 不受再次开启影响。
    nor[0x1301c]=0
    d.call('side_keys_reload')
    assert not d.read32(CH)&1
    d.write32(CH,0x81)
    d.write32(CH+12,0x20001110)
    nor[0x1301c]=1
    d.call('side_keys_reload')
    assert d.read32(CH)==0x81 and d.read32(CH+12)==0x20001110
    return dict(original_confirm_path=confirm,versions=versions, lat_lon_as_drawn=axes, crc_invalid_rejected=True, no_fix='无定位信息',
                full_version_bytes=16, background_config_read_write=False, cps_page_dma_owner_restored=True,
                busy_dma_preserved=True, protected_responds_to_handshake=False, nor_operations=len(d.changes),
                physical_transmission=False)


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    for arg in ('stock','elf','nor'):
        parser.add_argument(arg,type=Path)
    a=parser.parse_args()
    raw=unpack_firmware(a.stock.read_bytes()).raw
    image=a.nor.read_bytes()
    assert hashlib.sha256(raw).hexdigest()==STOCK_HASH and hashlib.sha256(image).hexdigest()==NOR_HASH
    print(json.dumps(check(raw,a.elf,image),ensure_ascii=False,indent=2))
