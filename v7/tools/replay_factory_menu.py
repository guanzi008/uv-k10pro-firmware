#!/usr/bin/env python3
"""用原厂资源读取指令和设置装载器，核对 v7 菜单的标签、确认、取消及重启读回。"""
import argparse
import hashlib
import json
from pathlib import Path
import struct

from unicorn import UC_HOOK_CODE
from unicorn.arm_const import UC_ARM_REG_R0, UC_ARM_REG_R1, UC_ARM_REG_R2, UC_ARM_REG_R3, UC_ARM_REG_PC, UC_ARM_REG_LR
from compare_stock import STOCK_HASH
from fwtool import unpack_firmware
from replay_arm import FRAME, USART, nmea_sentence
from replay_aprs import CFG, DATA, OUT, DeviceTx, Official as StockAPRS, candidate_message, render_text, sample_nor
from replay_aprs_history import BASE as HISTORY_BASE, SIZE as RING_SIZE, OriginalHistory, framed
from replay_dtmf import five_rx_coefficients
from replay_settings import ArmSettings, BOOK, END, GENERAL, MEMORY, OWNER
from replay_startup_channels import NOR_HASH, RUNTIME, StockStartup
from replay_startup_screen import stock_screen, v7_screen
from spectrum_fixture import lcd_preview

ARGS = (UC_ARM_REG_R0, UC_ARM_REG_R1, UC_ARM_REG_R2, UC_ARM_REG_R3)
BUF = 0x20001000
GROUPS = {
    0: [(0,11,2),(1,13,6),(2,16,0),(3,9,3),(4,22,1),(5,7,3),(6,23,1),(7,41,17),(8,17,4),(9,18,5),(10,19,1),(11,20,10),
        (12,46,3),(13,47,7),(14,36,76),(15,37,55),(16,38,43),(17,33,1),(18,30,18),(19,35,1),(20,None,None)],
    1: [(0,23,8),(1,14,8),(2,16,1),(3,10,(1,1035)),(4,10,(2,0o465)),(5,11,(3,0o023)),
        (6,12,1),(7,4,60000),(8,13,1),(9,15,6),
        (10,17,1),(11,21,2),(12,60,1),(13,20,3),(14,19,1),(15,22,12),(16,61,1),(17,8,2),(18,9,8),
        (19,24,'上海无线电中继台')],
    2: [(0,5,0),(1,12,1),(2,34,9),(3,2,4),(4,27,0),(5,26,2),(6,14,999),(7,29,1),(8,25,2),(9,24,1),(10,40,0),(11,50,987),(12,32,0),(13,48,0),(14,43,1),(15,44,3)],
    3: [(0,21,2)] + [(2*band+1+end,48+4*end,center + (17 if end else 2500))
                      for band,center in enumerate((5500000,11900000,14500000,24500000,36000000,43500000,49000000))
                      for end in (0,1)],
    4: [],  # 列表有二级槽位选择，单独核对编辑过程及原厂滤除空成员后的运行表。
    5: [(0,120,'007'),(1,136,'12ABCD*#012345'),(2,168,'#*D3'),(3,96,'#'),(4,64,'-'),
        (5,100,47),(6,104,311),(7,108,117),(8,112,103),(9,116,137),(10,None,None),(11,None,None),(12,None,None),(13,66,793)],
    6: [(0,128,'081'),(1,152,'001ABCDE'),(2,184,'EE9'),(3,98,'D'),(4,80,'B'),
        (5,101,36),(6,106,702),(7,110,197),(8,114,199),(9,118,0),(10,None,None),(11,None,None),(12,None,None),(13,82,5),(14,244,3456)],
    7: [(0,3,0),(1,1,7)],
    8: [(0,3,48),(1,34,6013),(2,36,1),(3,5,2),(4,8,1),(5,4,1),(6,37,1),(7,38,7),
        (8,9,1),(9,10,(3,0o465)),(10,11,1),(11,12,731),(12,40,'AA1XYZ'),(13,14,13),(14,48,'APTEST'),(15,15,11),
        (16,56,'WIDE1-1,WIDE2-2'),(17,6,123)],
    9: [(0,39,0),(1,None,None),(2,28,0),(3,None,None),(4,None,None)],
    10: []}


class Factory(StockStartup):
    def contact_record(self, slot, five, name, number):
        """执行原厂槽位写入函数，到 NOR 驱动边界取实际地址和 24 B 数据。"""
        self.uc.mem_write(BUF,name)
        self.uc.mem_write(BUF+16,number)
        writes = []
        def capture(uc,*unused):
            address, data, size = (uc.reg_read(reg) for reg in ARGS[:3])
            writes.append((address,bytes(uc.mem_read(data,size))))
            uc.reg_write(UC_ARM_REG_PC,uc.reg_read(UC_ARM_REG_LR))
        hook = self.uc.hook_add(UC_HOOK_CODE,capture,begin=0x08019d80,end=0x08019d80)
        try:
            self.run(0x08010630,registers=zip(ARGS,(slot,five,BUF+16,BUF)))
        finally:
            self.uc.hook_del(hook)
        (write,) = writes
        return write

    def pair(self, group, item=None):
        entry = 0x0800f474 if item is None else 0x0801014c
        args = [group] + ([] if item is None else [item]) + [BUF, BUF + 32]
        self.run(entry, registers=zip(ARGS, args))
        return [bytes(self.uc.mem_read(buf, 16)).split(b'\0')[0].split(b'\xff')[0].decode('gb2312')
                for buf in (BUF, BUF + 32)]

    def loaded(self, nor, group, offset, size):
        self.start(nor)
        base = 0x200029c8 if group == 8 else 0x200023e8
        return int.from_bytes(self.uc.mem_read(base + offset, size),'little')


class Menu(ArmSettings):
    def __init__(self, elf, nor):
        super().__init__(elf, nor)
        self.labels = {}
        self.time = 10
        ptr = self.symbol['display_channel_name'] & ~1
        def capture(uc, *unused):
            ptr = uc.reg_read(UC_ARM_REG_R2)
            data = bytearray()
            while len(data) < 48:
                c = uc.mem_read(ptr+len(data),1)[0]
                if not c: break
                data.append(c)
            self.labels[uc.reg_read(UC_ARM_REG_R1)] = data.decode('gb2312')
        self.uc.hook_add(UC_HOOK_CODE, capture, begin=ptr, end=ptr)

    def key(self, *keys):
        for key in keys:
            self.time += 10
            self.call('panel_key',key,self.time)

    def draw(self):
        self.labels.clear()
        self.call('panel_draw',FRAME,self.time)
        return self.labels.copy()

    def open(self):
        self.key(17)
        self.call('panel_key_long',17,self.time + 1280)
        assert self.call('factory_menu_active') and self.call('panel_side_blocked')
        assert not self.call('panel_idle_for_lock')


def edit_callsign(dev, value):
    dev.key(*([13]*6))
    keypad = ('','','ABC','DEF','GHI','JKL','MNO','PQRS','TUV','WXYZ')
    for c in value:
        if c.isdigit():
            dev.key(10,int(c),10)
        else:
            key = next(i for i,letters in enumerate(keypad) if c in letters)
            dev.key(*([key]*(keypad[key].index(c)+1)),12)
    assert dev.draw()[4] == value


def edit_aprs_text(dev, text):
    # 完整长字段含 48 B。所有编辑均经过面板，分隔符和连续同键字符也走实际输入路径。
    keypad = (' 0','.,-/_1','ABC2','DEF3','GHI4','JKL5','MNO6','PQRS7','TUV8','WXYZ9')
    dev.key(*([13]*48))
    for c in text:
        key = next(i for i,letters in enumerate(keypad) if c in letters)
        dev.key(*([key]*(keypad[key].index(c)+1)),12)
    assert dev.draw()[4] == text


def gps_info(dev, label):
    assert dev.draw()[0] == label and dev.draw()[2] == 'GPS off'
    dev.key(17,12,17,1,17,13,17)  # 从同一附件菜单打开 GPS，再进入只读页。
    assert dev.draw()[2] == 'Wait for fix'
    writes, frequency = len(dev.changes), dev.freq
    for sentence in ('GPGSA,A,3,03,11,,,,,,,,,,,1.6,0.9,1.3',
                     'GNGGA,123530.00,4807.038,N,01131.000,E,1,08,0.9,545.4,M,46.9,M,,',
                     'GNRMC,123530.00,A,4807.038,N,01131.000,E,13.99,215.75,291124,,,A'):
        for char in nmea_sentence(sentence):
            dev.write32(USART,0x20)
            dev.write32(USART+4,char)
            dev.call('USART1_IRQHandler')
        dev.time += 20
        dev.call('panel_poll',dev.time)
    lines = []
    def capture(uc,*unused):
        ptr = uc.reg_read(UC_ARM_REG_R3)
        lines.append(bytes(uc.mem_read(ptr,22)).split(b'\0')[0].decode('ascii',errors='replace'))
    addr = dev.symbol['frontpanel_draw_text_at'] & ~1
    hook = dev.uc.hook_add(UC_HOOK_CODE,capture,begin=addr,end=addr)
    try:
        dev.draw()
    finally:
        dev.uc.hook_del(hook)
    for value in ('3D','13KT','215DEG','LAT +48.1173','LON +11.5167'):
        assert value in lines, lines
    dev.time += 3100
    assert dev.call('panel_redraw',dev.time)
    assert dev.draw()[2] == 'Wait for fix' and frequency == dev.freq
    dev.key(18)
    assert dev.draw()[2] == label and len(dev.changes) == writes
    return dict(group=9,row=1,label=label,expired_fix_hidden=True,read_only=True,rx_hz=frequency)


def callsign_edges(dev, nor):
    # 通过正常菜单重新进入 APRS，本机呼号最多六位，TOCALL 擦除时仍按原厂默认值显示。
    dev.open()
    dev.key(12,12,12,17)  # 从基本设置向上经过主机信息、附件，再进入 APRS。
    for _ in range(30):
        if dev.draw()[2] == 'TOCALL CALLSIGN':
            break
        dev.key(13)
    assert dev.draw()[2] == 'TOCALL CALLSIGN'
    dev.key(17)
    assert dev.draw()[4] == 'APQSK8'
    before = bytes(nor)
    dev.key(17)
    assert nor == before and not dev.changes
    dev.key(17)
    edit_callsign(dev,'K1')
    dev.key(18,17)
    assert dev.draw()[4] == 'APQSK8' and not dev.changes
    edit_callsign(dev,'K1')
    dev.key(17)
    assert nor[0x1e030:0x1e038] == b'K1\0\0\0\0\x81\xa5'
    assert nor[0x1e028:0x1e030] == before[0x1e028:0x1e030]


def saved_packet_rows(dev):
    rows = {}
    def capture(uc,*unused):
        ptr = uc.reg_read(UC_ARM_REG_R2)
        rows[uc.reg_read(UC_ARM_REG_R1)] = bytes(uc.mem_read(ptr,22)).split(b'\0')[0].decode('ascii')
    addr = dev.symbol['frontpanel_draw_text'] & ~1
    hook = dev.uc.hook_add(UC_HOOK_CODE,capture,begin=addr,end=addr)
    try:
        dev.draw()
    finally:
        dev.uc.hook_del(hook)
    return rows


def compose_sms(elf, raw, title):
    nor = sample_nor(b'WIDE1-1')
    dev = DeviceTx(elf,nor)
    now = 100
    def key(*keys):
        nonlocal now
        for k in keys:
            now += 30
            dev.call('panel_key',k,now)
    for send in (False,True):
        key(17)
        dev.call('panel_key_long',17,now+1280)
        now += 1280
        key(12,12,12,17,*([13]*19),17)
        assert not dev.call('factory_menu_active') and dev.call('receiver_current') == 9
        assert 'CALLSIGN-SSID' in render_text(dev)
        key(2,12,2,1,17,4,4,12,4,4,4,17)  # AA1，正文 HI，先进入预览。
        assert 'MENU SEND   * EDIT' in render_text(dev)
        dev.call('panel_poll',now)
        assert not dev.read32(0x40014400) and not dev.rf_register[0x33]&32
        key(17 if send else 18)
        dev.call('panel_poll',now+10)
        if not send:
            assert dev.call('receiver_current') == 0 and not dev.rf_register[0x33]&32
    assert dev.read32(0x40014400)
    owner = dev.read32(dev.symbol['owner'])
    ptr, count = dev.read32(owner), dev.uc.mem_read(owner+4,1)[0]
    wire = bytes(dev.uc.mem_read(ptr,count))
    assert wire == StockAPRS(raw,nor).message(b'AA1',b'HI',0)
    key(18)
    assert not dev.rf_register[0x33]&32
    return dict(group=8,row=19,label=title,review_cancelled_without_tx=True,
                confirmed_frame_matches_stock=True,frame_bytes=len(wire))


def fixed_position_menu(elf, raw, initial, title):
    # 仅提供固定位置模式；两端分别运行真实选择位置源、编码帧和提交调制器的指令。
    nor = sample_nor(b'WIDE1-1')
    nor[0x9c000:0xa0000] = initial[0x9c000:0xa0000]
    nor[GENERAL+35] = 1
    dev = Menu(elf,nor)
    dev.open()
    dev.key(12,12,12,17,*([13]*18))
    assert dev.draw()[2] == title
    before = bytes(nor)
    for confirm in (False,True):
        dev.key(17,*map(int,'300001'),17)
        assert dev.draw()[6] == 'Check value / NOR'
        dev.key(16,16,16,16,16,16,*map(int,'731'),17,*map(int,'31600000'),17)
        assert dev.draw()[6] == 'Check value / NOR' and dev.draw()[4] == 'Lat 3160.0000'
        dev.key(*([16]*8),*map(int,'34567890'),17,*map(int,'180000001'),17)
        assert dev.draw()[6] == 'Check value / NOR'
        dev.key(16,0)
        assert dev.draw()[4] == 'Lon 18000.0000'
        dev.key(17,1,17,1)
        assert dev.draw()[4] == 'E/W W'
        assert nor == before
        dev.key(17 if confirm else 18)
        assert dev.draw()[2] == title
        if not confirm: assert nor == before and not dev.changes
    expected = bytearray(before[:OWNER])
    expected[0x1e014:0x1e022] = struct.pack('<IIIcc',731,34567890,180000000,b'S',b'W')
    assert nor[:OWNER] == expected and nor[END:] == before[END:]
    frames = {}
    for mode in (0,1):
        nor[0x1e024] = mode
        stock = StockAPRS(raw,nor)
        stock.run(0x08005280,0x080052cc,registers=[(ARGS[0],1)],max_instructions=400000)
        ptr, count = [stock.uc.reg_read(reg) for reg in ARGS[:2]]
        assert ptr == 0x2000336c and count > 20
        wire = bytes(stock.uc.mem_read(ptr,count))
        candidate = DeviceTx(elf,nor)
        candidate.call('side_keys_init')
        candidate.call('side_key_event',25,1,0,10)
        candidate.call('side_key_event',25,0,0,20)
        candidate.call('panel_poll',100)
        owner = candidate.read32(candidate.symbol['owner'])
        assert owner and candidate.read32(0x40014400)
        ptr, count = candidate.read32(owner),candidate.uc.mem_read(owner+4,1)[0]
        assert wire == bytes(candidate.uc.mem_read(ptr,count))
        frames['Mic-E' if mode else 'APRS'] = wire.hex()
    return dict(group=8,row=18,label=title,cancel_preserves_all_fields=True,
                altitude_and_coordinate_limits_checked=True,frames_from_saved_nor=frames)


def aprs_operator_menu(elf, raw, initial, catalog):
    # 同一份原厂配置上替换三个历史表。用自造文本核对收件与发件方向，不归档私信。
    nor = bytearray(initial)
    nor[0x1e007] = 0xaa
    header = bytes.fromhex('82a0a88aa6a866848ea88aa6a87903f0')
    rings = ((20,1),(22,2),(25,0))
    populated = bytearray(b'\xff'*(3*RING_SIZE))
    for row,ring in rings:
        for slot in range(2):
            page = bytearray(256)
            struct.pack_into('<I',page,0,slot)
            page[8:14] = f'TEST0{slot}'.encode()
            body = (f'>REPORT {slot}' if not ring else f':TEST     :MAIL {slot}').encode()
            wire = header+body
            page[24:24+len(wire)] = wire
            offset = ring*RING_SIZE+slot*256
            populated[offset:offset+256] = page
    outcomes = []
    for filled in (False,True):
        # 空表用中文，有记录时用英文，同时执行两套原厂标题的机身入口。
        nor[GENERAL+35] = int(filled)
        titles = [pair[0 if filled else 1] for pair in catalog]
        nor[HISTORY_BASE:HISTORY_BASE+len(populated)] = populated if filled else b'\xff'*len(populated)
        dev = Menu(elf,nor)
        stock = OriginalHistory(raw,nor)
        dev.open()
        dev.key(12,12,12,17)
        for _ in range(30):
            if dev.draw()[2] == titles[20]:
                break
            dev.key(13)
        before = bytes(nor)
        for row,ring in rings:
            title = titles[row]
            assert dev.draw()[2] == title
            dev.key(17)
            assert dev.draw()[0] == title
            stock.execute(0x080070d8,HISTORY_BASE+ring*RING_SIZE,0x20001300,0x20001304,0x20001308)
            count = int.from_bytes(stock.uc.mem_read(0x20001300,2),'little')
            assert count == (2 if filled else 0)
            if filled:
                newest = stock.uc.mem_read(0x20001308,1)[0]
                for key,slot in ((12,newest),(13,newest-1),(13,newest-1),(12,newest)):
                    dev.key(key)
                    drawn = saved_packet_rows(dev)
                    assert drawn[2] == (f'TEST0{slot}' if ring == 2 else 'BGTEST-12'), drawn
                    assert drawn[3] == (f':TEST     :MAIL {slot}' if ring else f'>REPORT {slot}')
                outcomes.append(dict(group=8,row=row,label=title,stock_ring_count=count,
                                     empty_page_checked=True,read_only=True))
            else:
                dev.key(13,12)
                assert dev.draw()[2] == '暂无记录'
            dev.key(18 if row == 22 else 17)
            assert dev.draw()[2] == title
            dev.key(13)
            assert dev.draw()[2] == titles[row+1]
            dev.key(17)
            assert dev.draw()[4] == ('Clear all records?' if filled else '清空全部记录？')
            dev.key(18,13)
            if row == 22:
                assert dev.draw()[2] == titles[24]
                dev.key(13)
        if not filled:
            assert dev.draw()[2] == titles[27]
            dev.key(17)
            for i,kind in enumerate(('位置','Mic-E','短信','对象','项目','天气','NMEA','状态')):
                enabled = nor[0x1e007] & (1 << i)
                assert dev.draw()[4] == kind + (' 开' if enabled else ' 关')
                dev.key(0)
                assert dev.draw()[4] == kind + (' 关' if enabled else ' 开')
                dev.key(13)
            dev.key(18)
        assert nor == before and not dev.changes
    assert dev.draw()[2] == titles[27]
    kinds = ('Position','Mic-E','Message','Object','Item','Weather','NMEA','Status')
    mask = 0x84
    for confirm in (False,True):
        dev.key(17)
        for i,kind in enumerate(kinds):
            bit = 1 << i
            assert dev.draw()[4] == kind+(' ON' if nor[0x1e007]&bit else ' OFF')
            if (nor[0x1e007]^mask)&bit:
                dev.key(0)
            dev.key(13)
        assert nor == before
        dev.key(17 if confirm else 18)
    expected = bytearray(before[:OWNER])
    expected[0x1e007] = mask
    assert nor[:OWNER] == expected and nor[END:] == before[END:]
    # 使用刚刚写下的位图。实际执行两版解包和筛选，截取原厂及 v7 即将提交的历史页。
    stock = OriginalHistory(raw,nor)
    # 三张表已经各有两帧，先让原厂开机代码从 NOR 恢复实际收发所用的环索引。
    stock.run(0x0800df74,0x0800df9e,max_instructions=400000)
    assert stock.uc.mem_read(0x200029cf,1)[0] == mask
    pages = []
    def collect(uc,*unused):
        addr,ptr = (uc.reg_read(reg) for reg in ARGS[:2])
        pages.append((addr,bytes(uc.mem_read(ptr,256))))
        uc.reg_write(UC_ARM_REG_R0,1)
        uc.reg_write(UC_ARM_REG_PC,uc.reg_read(UC_ARM_REG_LR))
    address = dev.symbol['settings_aprs_history_page'] & ~1
    hook = dev.uc.hook_add(UC_HOOK_CODE,collect,begin=address,end=address)
    try:
        for info,accepted in ((b'>READY',True),(b'_WX',False),(b'!4512.00N/12015.00E>',False)):
            wire = framed(header+info)
            pages.clear()
            stock.pages.clear()
            stock.receive(wire)
            dev.uc.mem_write(DATA,wire)
            assert dev.call('aprs_unpack',OUT,DATA,len(wire))
            assert dev.call('aprs_history_receive',OUT,DATA,len(wire))
            assert len(pages) == len(stock.pages) == int(accepted)
            if accepted:
                assert pages[0][0] == stock.pages[0][0] == HISTORY_BASE + 2*256
                assert pages[0][1][24:24+len(wire)-2] == stock.pages[0][1][24:24+len(wire)-2] == wire[:-2]
    finally:
        dev.uc.hook_del(hook)
    outcomes.append(dict(group=8,row=27,label=titles[27],address=0x1e007,mask=mask,
                         checked_types=len(kinds),cancel_preserved=True,stock_packet_filter_matches=3,
                         next_report_address=HISTORY_BASE+2*256,checked_languages=['中文','English']))
    dev.key(13)
    assert dev.draw()[2] == titles[28]
    dev.key(17)
    answer = 'AUTO REPLY FROM K10 PRO '+ '1234567890'*2 + 'DONE'
    assert len(answer) == 48
    edit_aprs_text(dev,answer)
    dev.key(2)
    assert dev.draw()[4] == answer
    sector = bytearray(nor[0x1e000:0x1f000])
    sector[200:248] = answer.encode()
    dev.key(17)
    assert nor[0x1e000:0x1f000] == sector
    stock = OriginalHistory(raw,nor)
    assert bytes(stock.uc.mem_read(0x200029c8+200,48)) == answer.encode()
    outcomes.append(dict(group=8,row=28,label=titles[28],address=0x1e0c8,stock_readback_bytes=48))
    return outcomes


def clear_history_menu(elf, raw, initial, catalog):
    nor = bytearray(initial)
    nor[GENERAL+35] = 1
    # 原厂每个历史表包括四个扇区。各扇区均植入数据，区分空表跳过与真实擦除。
    for offset in range(4*RING_SIZE):
        nor[HISTORY_BASE+offset] = (offset + offset//4096) % 253
    stock = Factory(raw)
    stock.nor = nor
    erases = []
    def erase(uc,*unused):
        erases.append(uc.reg_read(ARGS[0]))
        uc.reg_write(UC_ARM_REG_PC,uc.reg_read(UC_ARM_REG_LR))
    stock.uc.hook_add(UC_HOOK_CODE,erase,begin=0x08019c74,end=0x08019c74)
    dev = Menu(elf,nor)
    dev.open()
    dev.key(12,12,12,17)
    outcomes = []
    for row,ring in ((21,1),(23,2),(26,0)):
        title = catalog[row][0]
        for _ in range(30):
            if dev.draw()[2] == title: break
            dev.key(13)
        assert dev.draw()[2] == title
        before = bytes(nor)
        dev.key(17,0,18)
        assert nor == before
        erases.clear()
        stock.uc.mem_write(0x20002f2c,bytes([row]))
        stock.run(0x0800658c)
        base = HISTORY_BASE + ring*RING_SIZE
        assert erases == list(range(base,base+RING_SIZE,4096))
        dev.changes.clear()
        dev.key(17,17)
        assert dev.draw()[2] == title
        assert [a for a in dev.changes if HISTORY_BASE <= a < HISTORY_BASE+4*RING_SIZE] == erases
        assert nor[base:base+RING_SIZE] == b'\xff'*RING_SIZE
        assert nor[:base] == before[:base] and nor[base+RING_SIZE:OWNER] == before[base+RING_SIZE:OWNER]
        assert nor[END:] == before[END:]
        stock.run(0x080070d8,registers=zip(ARGS,(base,BUF,BUF+4,BUF+8)),max_instructions=300000)
        assert stock.uc.mem_read(BUF,2) == bytes(2)
        dev.changes.clear()
        dev.key(17,17)
        assert not dev.changes
        outcomes.append(dict(group=8,row=row,label=title,stock_erase_addresses=erases.copy(),
                             cold_start_count=0,cancel_checked=True,empty_clear_no_writes=True))
    return outcomes


def preset_sms_menu(elf, raw, initial, title):
    nor = sample_nor(b'WIDE1-1')
    nor[0x9c000:0xa0000] = initial[0x9c000:0xa0000]
    nor[GENERAL+35] = 1
    base = 0x2e000
    nor[base:base+RING_SIZE] = b'\xff'*RING_SIZE

    def open_presets(dev):
        dev.open()
        dev.key(12,12,12,17,*([13]*24))
        assert dev.draw()[2] == title
        dev.key(17)

    # 首槽为空时，误留在第二槽的正文不能作为已配置短信，也不能触发编写或发送。
    struct.pack_into('<I',nor,base+256,1)
    dev = Menu(elf,nor)
    open_presets(dev)
    assert dev.draw()[4] == 'No presets'
    dev.key(17)
    assert dev.draw()[2] == title and not dev.changes
    text = '上海中继' * 6
    body = text.encode('gb2312')
    assert len(body) == 48
    for slot in range(64):
        page = bytearray(256)
        struct.pack_into('<I',page,0,slot)
        msg = b'TEST' if slot < 63 else body
        page[24:24+len(msg)] = msg
        nor[base+256*slot:base+256*(slot+1)] = page
    before = bytes(nor)
    dev = Menu(elf,nor)
    open_presets(dev)
    assert dev.draw()[4] == 'TEST' and dev.draw()[6] == '1/64  MENU'
    dev.key(12)
    assert dev.draw()[4] == text and dev.draw()[6] == '64/64  MENU'
    dev.key(13,12,18)
    assert nor == before and not dev.changes
    stock = StockAPRS(raw,nor)
    stock.run(0x0800df9e,0x0800dfac,max_instructions=200000)
    assert bytes(stock.uc.mem_read(0x20000306,2)) == b'\x40\0'
    stock.uc.mem_write(0x20002f2c,bytes([24]))
    stock.uc.mem_write(0x2000022c,bytes([63]))
    stock.run(0x0801752c,0x080175ee)
    assert bytes(stock.uc.mem_read(stock.uc.reg_read(ARGS[1]),24)) == b' '+body[:22]+b'\0'
    # 选择模板后先打开草稿。删除一个完整汉字，再用数字键追加英文，核对最终空口数据。
    tx = DeviceTx(elf,nor)
    now = 100
    def key(*keys):
        nonlocal now
        for number in keys:
            now += 30
            tx.call('panel_key',number,now)
    key(17)
    tx.call('panel_key_long',17,now+1280)
    now += 1280
    key(12,12,12,17,*([13]*24),17,12,17)
    assert 'CALLSIGN-SSID' in render_text(tx)
    key(2,12,2,1,17)
    displayed = []
    def observe(uc,*unused):
        ptr = uc.reg_read(ARGS[2])
        displayed.append(bytes(uc.mem_read(ptr,49)).partition(b'\0')[0])
    draw = tx.symbol['display_channel_name'] & ~1
    hook = tx.uc.hook_add(UC_HOOK_CODE,observe,begin=draw,end=draw)
    try:
        tx.frame(now)
        assert displayed[-1] == body
        key(14,2,17)
        tx.frame(now)
        assert displayed[-1] == body[:-2]+b'A'
        for _ in range(2): assert tx.call('receiver_refresh_needed')
    finally:
        tx.uc.hook_del(hook)
    tx.call('panel_poll',now)
    assert not tx.rf_register[0x33]&32 and nor == before
    key(17)
    tx.call('panel_poll',now+10)
    owner = tx.read32(tx.symbol['owner'])
    assert owner and tx.read32(0x40014400)
    ptr,count = tx.read32(owner),tx.uc.mem_read(owner+4,1)[0]
    assert bytes(tx.uc.mem_read(ptr,count)) == stock.message(b'AA1',body[:-2]+b'A',0)
    assert nor[base:base+RING_SIZE] == before[base:base+RING_SIZE]
    return dict(group=8,row=24,label=title,first_empty_hides_later_slots=True,
                stock_count=64,stock_preview_bytes=22,full_draft_bytes=48,
                whole_glyph_delete=True,confirmed_frame_matches_stock=True)


def scan_list_menu(dev, orig, nor, titles):
    group = 31
    base = 0x16000 + 128 * group
    sector = bytearray(nor[0x16000:0x17000])
    outcomes = []
    structbuf = 0x20002c34
    for row,label in enumerate(titles[:5]):
        assert dev.draw()[2] == label
        dev.key(17)
        if row == 0:
            dev.key(3,2)  # 面板序号 32，原厂运行索引 31。选择本身只修改 RAM。
            value = 32
        elif row == 1:
            dev.key(4,8,17)
            dev.key(9,9,9,17)  # 本机 CH999 未编程，确认后仍留在编辑且未写 NOR。
            assert dev.draw()[6] == 'Check value / NOR' and sector == nor[0x16000:0x17000]
            dev.key(18,17,1,6)
            value = 16
            struct.pack_into('<H',sector,group*128+118,15)
        elif row == 2:
            dev.key(1,0,0,0)
            value = 1000
            struct.pack_into('<H',sector,group*128+16,0x5a5a)
        elif row == 3:
            dev.key(1,5,17)  # CH015 有效，但尚未列入此组，不能成为优先台。
            assert dev.draw()[6] == 'Check value / NOR' and sector == nor[0x16000:0x17000]
            dev.key(18,17,1,6)
            value = 16
            struct.pack_into('<H',sector,group*128+18,15)
        else:
            value = '短波中继试验列表'
            dev.key(*([13]*16),10,10,10)
            for byte in value.encode('gb2312'):
                dev.key(*map(int,f'{byte-0xa0:02d}'))
            assert dev.draw()[4] == value
            sector[group*128:group*128+16] = value.encode('gb2312')
        dev.paint_stack()
        dev.key(17)
        assert sector == nor[0x16000:0x17000]
        # 从原厂机身「选择列表」确认例程进入装载器，独立检查当前组及有效成员、优先台与名字。
        orig.start(nor)
        orig.uc.mem_write(0x20002f28,b'\x00')
        orig.uc.mem_write(0x20000228,bytes([group]))
        orig.run(0x080111bc)
        assert orig.uc.mem_read(0x2000010e,1) == bytes([group])
        if row >= 1:
            assert orig.uc.mem_read(0x20000190,1) == b'\x01'
            assert orig.uc.mem_read(structbuf+24,2) == b'\x0f\x00'
        if row >= 2:
            assert orig.uc.mem_read(structbuf+16,2) == b'ZZ'
        if row >= 3:
            assert orig.uc.mem_read(structbuf+18,2) == b'\x0f\x00'
        if row == 4:
            assert orig.uc.mem_read(structbuf,10) == value.encode('gb2312')[:10]
        outcomes.append(dict(group=4,row=row,label=label,list=group+1,value=value,stack_bytes=dev.stack_watermark()))
        dev.key(13)
    return outcomes


def contact_menu(dev, stock, nor, group, row, label):
    # 两张表共用一个扇区，分别编辑最后一个槽。核对号码查找、取消及相邻的另外 31 槽。
    five = int(group == 6)
    address = 0x1a000 + 0x800*five + 15*24
    offset = address & 4095
    sector = bytearray(nor[0x1a000:0x1b000])
    digits = '0AB' if five else '0*#'
    name = '上海中继'
    dev.key(1,6,17)
    if row == 11:
        dev.key(*([13]*8),10,10,10)
        for byte in name.encode('gb2312'):
            dev.key(*map(int,f'{byte-0xa0:02d}'))
        assert dev.draw()[4] == name
        dev.key(17)
        keys = '0123456789ABCDE' if five else '0123456789ABCD*#'
        dev.key(*(keys.index(c) for c in digits))
        assert dev.draw()[4] == digits
        dev.key(18)
        assert dev.draw()[2] == label and nor[0x1a000:0x1b000] == sector
        dev.key(17,1,6,17,*([13]*8),10,10,10)
        for byte in name.encode('gb2312'):
            dev.key(*map(int,f'{byte-0xa0:02d}'))
        dev.key(17,*(keys.index(c) for c in digits),17)
        name_field, number_field = name.encode('gb2312')+b'\0',digits.encode()+b'\0'
    else:
        assert name in dev.draw()[4] and digits in dev.draw()[4]
        dev.key(18)
        assert nor[0x1a000:0x1b000] == sector
        dev.key(17,1,6,17,17)
        name_field, number_field = b'\xff'*9,b'\xff'*4
    stock_addr, stock_bytes = stock.contact_record(15,five,name_field,number_field)
    assert stock_addr == address and len(stock_bytes) == 24
    sector[offset:offset+24] = stock_bytes
    assert dev.draw()[2] == label and nor[0x1a000:0x1b000] == sector
    stock.nor = nor
    assert stock.run(0x08006f6e,registers=zip(ARGS,(five,15,BUF))) == (row == 11)
    if row == 11:
        stock.uc.mem_write(BUF+32,digits.encode()+b'\0')
        assert stock.run(0x08006f1c,registers=zip(ARGS,(five,BUF+32,BUF+48)))
        assert bytes(stock.uc.mem_read(BUF+48,9)) == name.encode('gb2312')+b'\0'
    return dict(group=group,row=row,label=label,address=address,slot=16,cancel_preserves_table=True,
                stock_slot_valid=row == 11,stock_write_matches_all_24_bytes=True)


def contact_edges(elf, initial):
    # PC 可写入比原厂手台界面更长的名称和号码，并在同槽剩余空间留有其他数据。
    nor = bytearray(initial)
    nor[GENERAL+35] = 1
    base = 0x1a000
    slot = b'LONG CONTACT TAG' + b'12345678'
    assert len(slot) == 24
    nor[base:base+24] = slot
    sector = bytearray(nor[base:base+4096])
    dev = Menu(elf,nor)
    dev.open()
    dev.key(*([13]*5),17)
    while dev.draw()[2] != 'EDIT CONTACT':
        dev.key(13)
        assert dev.time < 2000
    dev.key(17,0,17)
    assert dev.draw()[6] == 'Check value / NOR'
    dev.key(1,17)
    assert dev.draw()[4] == 'LONG CON'
    dev.key(17,8,7,6,17)
    sector[16:20] = b'876\0'
    assert nor[base:base+4096] == sector
    # 仅编辑名称，号码终止符后面的 PC 数据照旧保留。
    dev.key(17,17,*([13]*8),2,17,17)
    sector[:9] = b'A'+bytes(8)
    assert nor[base:base+4096] == sector
    dev.key(17,17,17,16,16,16,17)
    assert dev.draw()[6] == 'Check value / NOR' and nor[base:base+4096] == sector
    changes = len(dev.changes)
    dev.call('panel_ptt_input',1,0,dev.time+20)
    dev.call('panel_ptt_input',1,4,dev.time+70)
    assert not dev.call('factory_menu_active') and not dev.rf_register[0x33] & 32
    assert len(dev.changes) == changes and nor[base:base+4096] == sector
    return dict(long_pc_fields_preserved=True,empty_id_rejected=True,slot_zero_rejected=True,
                ptt_exit_preserves_sector=True)


def host_info_menu(dev, nor, titles, raw, elf):
    outcomes = []
    sector = bytearray(nor[GENERAL:GENERAL+4096])
    # 机身用户名独立于两行开机文字。八个双字节汉字用满 16 B，官方 BLE 也读取整个字段。
    word = '上海无线电中继台'
    assert dev.draw()[2] == titles[0]
    dev.key(17,*([13]*16),10,10,10)
    for byte in word.encode('gb2312'):
        dev.key(*map(int,f'{byte-0xa0:02d}'))
    assert dev.draw()[4] == word
    dev.key(17)
    sector[280:296] = word.encode('gb2312')
    assert sector == nor[GENERAL:GENERAL+4096]
    stock = Factory(raw)
    stock.start(nor)
    assert bytes(stock.uc.mem_read(0x20002500,16)) == word.encode('gb2312')
    outcomes.append(dict(group=10,row=0,label=titles[0],address=GENERAL+280,value=word))
    dev.key(13)
    for row,word in ((1,'泉盛手台测试台'), (2,'欢迎使用对讲机')):
        addr = GENERAL + 248 + (row-1)*16
        assert dev.draw()[2] == titles[row]
        dev.key(17,*([13]*16),10,10,10)
        for byte in (word + '站').encode('gb2312'):  # 第八个汉字必须完整拒绝。
            dev.key(*map(int,f'{byte-0xa0:02d}'))
        dev.key(10,10,10,7)
        assert dev.draw()[4] == word + '7'
        dev.paint_stack()
        dev.key(17)
        sector[addr-GENERAL:addr-GENERAL+16] = word.encode('gb2312') + b'7\0'
        assert sector == nor[GENERAL:GENERAL+4096]
        frame = stock_screen(raw,nor,760)
        assert frame and any(frame) and frame == v7_screen(elf,nor,760)
        outcomes.append(dict(group=10,row=row,label=titles[row],address=addr,value=word+'7',
                             boot_frame_sha256=hashlib.sha256(frame).hexdigest(),stack_bytes=dev.stack_watermark()))
        dev.key(13)
    assert dev.draw()[2] == titles[3]
    dev.write32(0x4002105c,0x8103)
    dev.write32(0x40002804,0x28)
    def clock_registers():
        return dev.read32(0x40002818), dev.read32(0x4000281c)
    before_rtc = clock_registers()
    before_nor = bytes(nor)
    dev.key(17,2,0,2,17)
    assert dev.draw()[4] == '202_____' and clock_registers() == before_rtc
    dev.key(18)
    dev.key(17,*map(int,"20230229"),17)
    assert dev.draw()[4] == '20230229' and clock_registers() == before_rtc
    dev.key(*map(int,"20240229"),17,*map(int,"246060"),17)
    assert dev.draw()[4] == '246060' and clock_registers() == before_rtc
    dev.key(18)
    dev.key(17,*map(int,"20240229"),17,*map(int,"235959"),18)
    assert clock_registers() == before_rtc
    dev.key(17,*map(int,"20240229"),17,*map(int,"000001"),17)
    assert bytes(nor) == before_nor and clock_registers() != before_rtc
    assert dev.draw()[2] == titles[3]
    dev.key(17)
    assert dev.draw()[4] == '20240229'
    dev.key(17)
    assert dev.draw()[4] == '000001'
    dev.key(18,13)
    outcomes.append(dict(group=10,row=3,label=titles[3],rtc_local="2024-02-29 00:00:01",invalid_partial_cancel_preserved=True))
    assert dev.draw()[2] == titles[4]
    dev.key(17,2,3)
    assert dev.draw()[4] == dev.version
    changes = len(dev.changes)
    dev.key(17)
    assert len(dev.changes) == changes
    outcomes.append(dict(group=10,row=4,label=titles[4],value=dev.version,read_only=True))
    return outcomes


def memory_actions(dev, orig, nor, titles, language):
    """原厂菜单直接选择动作，回读 CH999 的整条记录、属性及重启装载结果。"""
    target = 998
    addr = target * 64
    attr = 0x11000 + target
    source = bytes(nor[15*64:16*64])
    untouched = bytes(nor[END:])
    assert nor[attr] == 255
    outcomes = []
    for row in (20, 21):
        title = titles[row][language]
        assert dev.draw()[2] == title
        initial = bytes(nor)
        writes = len(dev.changes)
        dev.key(17,0,0,0,17)
        assert dev.draw()[4] == 'CH-___'
        dev.key(9,9,9)
        assert dev.draw()[4] == 'CH-999'
        dev.key(18)
        assert not dev.call('memory_menu_active') and dev.draw()[2] == title
        assert len(dev.changes) == writes and nor == initial
        dev.key(17,9,9,9)
        dev.paint_stack()
        dev.key(17)
        stack = dev.stack_watermark()
        assert dev.draw()[4] == 'Done' and len(dev.changes) > writes
        expected = bytearray(initial[:OWNER])
        if row == 20:
            expected[addr:addr+64] = source
        expected[attr] = nor[0x11000 + 15] & 15 if row == 20 else 255
        assert nor[:OWNER] == expected and nor[END:] == untouched
        booked = bytearray(nor)
        struct.pack_into('<H',booked,BOOK+2,target)
        restored = orig.start(booked)
        assert (restored['sides'][1] == 999) == (row == 20)
        if row == 20:
            assert orig.uc.mem_read(RUNTIME+124+24,10) == source[24:34]
        dev.key(17)
        assert not dev.call('memory_menu_active') and dev.draw()[2] == title
        outcomes.append(dict(group=1,row=row,label=title,target=999,stack_bytes=stack,
                             cancel_preserved=True,stock_reboot_b=restored['sides'][1]))
        dev.key(13)
    return outcomes


def memory_selection_cases(elf, orig, initial):
    """两侧共用被删槽、VFO 作源、PTT 取消以及无可用记忆时的回退。"""
    target = 998
    data = bytearray(initial)
    data[GENERAL+35] = 0
    data[GENERAL+8], data[0x1900a] = 1,0
    struct.pack_into('<2H',data,BOOK,1004,1004)
    dev = Menu(elf,data)
    dev.open()
    dev.key(13,17,12,12,17,9,9,9)
    assert dev.draw()[2] == '存储信道' and dev.draw()[6] == 'MENU确认 EXIT取消'
    before = bytes(data)
    dev.call('panel_ptt_input',0,0,10)
    dev.call('panel_ptt_input',1,0,40)
    dev.call('panel_ptt_input',1,4,90)
    assert not dev.call('memory_menu_active') and not dev.call('factory_menu_active')
    assert not dev.rf_register[0x33] & 0x20 and data == before and not dev.changes
    dev.call('panel_ptt_input',0,0,110)
    occupied = bytearray(data)
    occupied[MEMORY+2000] = 0x7e
    blocked = Menu(elf,occupied)
    before = bytes(occupied)
    blocked.open()
    blocked.key(13,17,12,12,17,9,9,9,17)
    assert blocked.draw()[4] == '写入失败' and not blocked.changes and occupied == before
    blocked.key(17)
    assert blocked.draw()[2] == '存储信道' and not blocked.call('memory_menu_active')
    # B 侧手调后尚未松键触发书签持久化；存台取屏上频率，保留 VFO 的其余字段。
    vfo_before = bytes(data)
    dev.key(4,3,5,1,2,5,17)
    assert dev.freq == 435125000 and data == vfo_before
    dev.open()
    dev.key(13,17,12,12,17,9,9,9,17)
    assert dev.draw()[4] == '已完成'
    expected_record = bytearray(vfo_before[0x102c0:0x10300])
    struct.pack_into('<I',expected_record,0,43512500)
    assert data[target*64:(target+1)*64] == expected_record
    assert data[0x10280:0x10300] == vfo_before[0x10280:0x10300]
    struct.pack_into('<2H',data,BOOK,target,target)
    restored = orig.start(data)
    assert restored['sides'] == [999,999] and restored['hz'] == [435125000]*2
    for empty in (False, True):
        nor = bytearray(data)
        if empty:
            nor[0x11000:0x11000+target] = bytes([255])*target
        dev = Menu(elf,nor)
        dev.open()
        dev.key(13,17,12,17,9,9,9,17,17)
        assert dev.draw()[2] == '删除信道'
        # 保留菜单，继续编辑静噪和存台。两种操作都应指向回退后的新源。
        record = bytes(nor[target*64:(target+1)*64])
        dev.key(13,17,8,17)
        address = 0x102c0 if empty else 0
        assert nor[address+23] == 8 and nor[target*64:(target+1)*64] == record
        dev.key(12,12,17,9,9,8,17)
        assert dev.draw()[4] == '已完成'
        dev.key(17,18,18)
        state = dev.state()
        expected = ['VFO','VFO'] if empty else [1,1]
        assert state['sides'] == expected
        assert dev.call('settings_flush') and orig.start(nor)['sides'] == expected
    return dict(vfo_b_saved_hz=435125000,both_sides_follow_deleted=True,last_channel_restores_vfo=True,
                next_edit_uses_restored_slot=True,ptt_cancel_no_write_or_tx=True,occupied_journal_preserved=True)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    for name in ('stock','elf','nor'):
        p.add_argument(name,type=Path)
    p.add_argument('--screen',type=Path)
    args = p.parse_args()
    raw = unpack_firmware(args.stock.read_bytes()).raw
    nor = bytearray(args.nor.read_bytes())
    assert hashlib.sha256(raw).hexdigest() == STOCK_HASH and hashlib.sha256(nor).hexdigest() == NOR_HASH
    orig = Factory(raw)
    orig.nor = nor
    names = {g: orig.pair(g) for g in range(12)}
    catalog = {g:[orig.pair(g,i) for i in range(30)] for g in range(12)}
    assert names[0] == ['GENERAL','基本设置'] and catalog[0][1] == ['ABR','亮屏设置']
    dev = Menu(args.elf,nor)
    dev.open()
    assert dev.draw()[2] == '基本设置'
    dev.key(17,13,17)   # 选中背光，修改后 EXIT 必须保留原值。
    dev.key(1,8)
    assert dev.draw()[4] == '1 s'
    before = bytes(nor[GENERAL:GENERAL + 4096])
    dev.key(18)
    assert before == nor[GENERAL:GENERAL+4096] and not dev.changes
    if args.screen:
        dev.draw()
        lcd_preview(dev.uc.mem_read(FRAME,1024)).save(args.screen)
    dev.key(18)
    groups = [g for g in GROUPS if (g != 7 or 'channels_weather' in dev.symbol)
              and (g != 8 or 'aprs_position_frame' in dev.symbol)]
    outcomes = []
    callsign_frame = None
    language = 1  # 双语表由英文/中文两项组成，原厂 language=0 选择中文。
    for g in groups:
        assert dev.draw()[2] == names[g][language]
        dev.key(17)
        if g == 4:
            outcomes += scan_list_menu(dev,orig,nor,[title[language] for title in catalog[g]])
            dev.key(18,13)
            continue
        if g == 10:
            outcomes += host_info_menu(dev,nor,[title[language] for title in catalog[g]],raw,args.elf)
            dev.key(18,13)
            continue
        has_fm = bool(dev.symbol.keys() & {"si4732_fm_tune", "bk1080_tune"})
        enabled = [e for e in GROUPS[g] if ((g,e[0]) not in ((2,12),(2,13)) or has_fm)
                   and ((g,e[0]) not in ((1,16),(1,17),(1,18)) or "aprs_position_frame" in dev.symbol)
                   and (g != 9 or e[0] >= 2 or 'gnss_feed' in dev.symbol)]
        for row,offset,input_value in enabled:
            expected_label = catalog[g][row][language]
            assert dev.draw()[2] == expected_label, (g,row,dev.labels,expected_label)
            dev.key(17)
            if (g,row) == (0,20):
                before = bytes(nor)
                writes = len(dev.changes)
                dev.key(13,17)
                assert 'MENU' in dev.draw()[6]
                dev.key(18)
                assert dev.draw()[2] == expected_label and bytes(nor) == before and len(dev.changes) == writes
                outcomes.append(dict(group=g,row=row,label=expected_label,confirmation_cancel=True,
                                     reset_replay='replay_factory_reset.py'))
                dev.key(13)
                continue
            if g in (5,6) and row == 10:
                before = bytes(nor)
                dev.key(1,6,17,18)
                assert dev.draw()[2] == expected_label and bytes(nor) == before
                outcomes.append(dict(group=g,row=row,label=expected_label,picker_cancel=True,
                                     ptt_replay='replay_selected_contact.py'))
                dev.key(13)
                continue
            if g in (5,6) and row in (11,12):
                outcomes.append(contact_menu(dev,orig,nor,g,row,expected_label))
                dev.key(13)
                continue
            if g == 9 and row in (3,4):
                before = len(dev.changes)
                assert dev.draw()[4] == ('' if row == 3 else 'NULL')
                dev.key(13,12,17)
                assert dev.draw()[2] == expected_label and len(dev.changes) == before
                outcomes.append(dict(group=g,row=row,label=expected_label,read_only=True))
                dev.key(13)
                continue
            if (g,row) == (9,1):
                outcomes.append(gps_info(dev,expected_label))
                dev.key(13)
                continue
            tone = isinstance(input_value,tuple)
            is_name = isinstance(input_value,str)
            signal_code = g in (5,6) and row <= 2
            signal_char = g in (5,6) and row in (3,4)
            call = g == 8 and row in (12,14)
            path = (g,row) == (8,16)
            five_frequency = (g,row) == (6,14)
            if five_frequency:
                old_coeff = five_rx_coefficients(dev)
                before = bytes(nor)
                dev.key(1,5,17,3,4,9,17)
                assert dev.draw()[6] == 'Check value / NOR'
                dev.key(18)
                assert dev.draw()[4] == 'Tone E' and bytes(nor) == before
                dev.key(17,*map(int,str(input_value)))
                assert dev.draw()[4] == 'Tone E 3456 Hz'
            elif signal_code:
                keys = '0123456789ABCDE' if g == 6 else '0123456789ABCD*#'
                before = bytes(nor)
                dev.key(0,18,17)
                assert bytes(nor) == before
                if not row:
                    dev.key(0,17)
                    assert dev.draw()[6] == 'Check value / NOR' and bytes(nor) == before
                    dev.key(16)
                dev.key(*(keys.index(c) for c in input_value))
                assert dev.draw()[4] == input_value
            elif signal_char:
                keys = 'ABCDE' if g == 6 else '-ABCD*#' if row == 4 else 'ABCD*#'
                dev.key(keys.index(input_value))
                assert dev.draw()[4] == ('Off' if input_value == '-' else input_value)
            elif path:
                before = bytes(nor)
                edit_aprs_text(dev,'WIDE1-16')
                dev.key(17)
                assert dev.draw()[6] == 'Check value / NOR' and bytes(nor) == before
                dev.key(18,17)
                edit_aprs_text(dev,input_value)
            elif call:
                edit_callsign(dev,input_value)
                dev.key(9)
                assert dev.draw()[4] == input_value
            elif is_name:
                dev.key(*([13]*16),10,10,10)
                for c in input_value + '站':
                    keycode = ''.join(f'{b-0xa0:02d}' for b in c.encode('gb2312'))
                    dev.key(*map(int,keycode))
                assert dev.draw()[4] == input_value
            elif tone:
                kind, code = input_value
                dev.key(kind,17)
                dev.key(*map(int, format(code,'o') if kind in (2,3) else str(code)))
                expected_text = f'{code//10}.{code%10} Hz' if kind == 1 else f'D{code:03o}{"N" if kind==2 else "I"}'
                assert dev.draw()[4] == expected_text
            else:
                dev.key(*map(int,str(input_value)))
            base = 15 * 64 if g == 1 else 0x1e000 if g == 8 else GENERAL  # 快照开机在 B 侧 CH016。
            scan_limit = g == 3 and row != 0
            if scan_limit:
                band = (row - 1) // 2
                base = 0x10000 + band * 128 + 64
                assert dev.draw()[4] == f'{input_value//100000}.{input_value%100000:05d} MHz'
            half = (g,offset) in ((0,30),(2,14),(2,50),(8,34),(8,12)) or (g in (5,6) and (6 <= row <= 9 or (g,row)==(5,13)))
            size = 4 if scan_limit or (g,offset) == (1,4) else 2 if half else 1
            sector = base & ~4095
            wanted = bytearray(nor[sector:sector+4096])
            pos = base - sector + offset
            if signal_code:
                size = 14 if row else 3
                wanted[pos:pos+size] = input_value.encode().ljust(size,b'\0')
            elif signal_char:
                wanted[pos] = 0 if input_value == '-' else ord(input_value)
            elif path:
                wanted[pos:pos+48] = input_value.encode().ljust(48,b'\0')
            elif call:
                wanted[pos:pos+6] = input_value.encode('ascii')
            elif is_name:
                wanted[pos:pos+16] = input_value.encode('gb2312')
            elif tone:
                if g == 8:
                    wanted[pos] = kind
                    struct.pack_into('<I',wanted,base-sector+16,code)
                else:
                    directions = [0,1] if row == 3 else [row - 4]
                    for d in directions:
                        wanted[base-sector+10+d] = kind
                        struct.pack_into('<I',wanted,base-sector+40+4*d,code)
            else:
                if five_frequency: size = 2
                stored = input_value-1 if (g,row)==(2,6) else input_value
                wanted[pos:pos+size] = stored.to_bytes(size,'little')
            attrib = bytes(nor[0x11000:0x12000])
            dev.paint_stack()
            dev.key(17)
            stack = dev.stack_watermark()
            assert nor[sector:sector+4096] == wanted and nor[0x11000:0x12000] == attrib, (g,row,dev.draw())
            if scan_limit:
                saved = bytearray(nor)
                saved[GENERAL+8], saved[0x1900a] = 1,0
                struct.pack_into('<H',saved,0x15002,999+band)
                assert orig.start(saved)['sides'][1] == 'VFO'
                actual = int.from_bytes(orig.uc.mem_read(RUNTIME+124+offset,4),'little')
            elif g == 1:
                orig.start(nor)
                # +60/+61 在原厂 124 B 运行结构的 +60/+61，用 SP+84 保存的子块指针写入。
                actual = int.from_bytes(orig.uc.mem_read(RUNTIME + 124 + offset,size),'little')
                if is_name:
                    assert bytes(orig.uc.mem_read(RUNTIME+124+24,10)) == input_value.encode('gb2312')[:10]
                    actual = input_value
                elif tone:
                    for d in directions:
                        param = RUNTIME+124+64+12*d
                        assert orig.uc.mem_read(param+4,1)[0] == kind
                        assert int.from_bytes(orig.uc.mem_read(param+8,4),'little') == code
                    actual = (kind,code)
            elif five_frequency:
                orig.start(nor)
                orig.run(0x0800dfb4,0x0800dfd0,max_instructions=800000)
                stock_coeff = bytes(orig.uc.mem_read(0x20001d78,15))
                new_coeff = five_rx_coefficients(dev)
                assert old_coeff != new_coeff == stock_coeff
                actual = orig.loaded(nor,g,offset,size)
            elif g == 8 and tone:
                actual = (orig.loaded(nor,8,10,1),orig.loaded(nor,8,16,4))
            elif signal_code or signal_char:
                orig.start(nor)
                ptr = 0x200023e8+offset
                if signal_code:
                    actual = bytes(orig.uc.mem_read(ptr,size)).split(b'\0')[0].decode()
                else:
                    symbol = orig.uc.mem_read(ptr,1)[0]
                    actual = chr(symbol) if symbol else '-'
            elif path:
                orig.start(nor)
                actual = bytes(orig.uc.mem_read(0x200029c8+offset,48)).split(b'\0')[0].decode()
            elif call:
                orig.start(nor)
                actual = bytes(orig.uc.mem_read(0x200029c8+offset,6)).decode('ascii')
            else:
                actual = orig.loaded(nor,g,offset,size)
            if (g,row)==(2,6): actual += 1
            assert actual == input_value, (g,row,offset,input_value,actual)
            outcomes.append(dict(group=g,row=row,label=expected_label,address=base+offset,value=input_value,stack_bytes=stack))
            if offset == 35:
                language = 0
            dev.key(13)
        if g == 1:
            outcomes += memory_actions(dev,orig,nor,catalog[g],language)
        if g == 8:
            assert dev.call('aprs_load_config',CFG)
            frame = candidate_message(dev,b'AA1YZ-15',b'MENU',42)
            assert frame and frame == StockAPRS(raw,nor).message(b'AA1YZ-15',b'MENU',42)
            for address,call,ssid in ((0,b'APTEST',11),(7,b'AA1XYZ',13)):
                assert bytes(b >> 1 for b in frame[address:address+6]) == call
                assert (frame[address+6] >> 1) & 15 == ssid
            callsign_frame = frame.hex()
        dev.key(18,13)
    dev.call('panel_ptt_input',1,0,dev.time + 20)
    dev.call('panel_ptt_input',1,4,dev.time + 70)
    assert not dev.call('factory_menu_active') and not dev.rf_register[0x33] & 0x20
    reopened = Menu(args.elf,nor)
    reopened.open()
    assert reopened.draw()[2] == 'GENERAL'
    vfo_nor = bytearray(args.nor.read_bytes())
    vfo_nor[GENERAL], vfo_nor[GENERAL+8], vfo_nor[GENERAL+12], vfo_nor[0x1900a] = 1,1,0,0
    struct.pack_into('<2H',vfo_nor,0x15000,1004,1004)
    vfo = Menu(args.elf,vfo_nor)
    vfo.open()
    vfo.key(13,17,17,6)
    pair = bytearray(vfo_nor[0x10280:0x10300])
    pair[64+23] = 6
    vfo.key(17)
    assert pair == vfo_nor[0x10280:0x10300]
    assert orig.start(vfo_nor)['active'] == 'B' and orig.uc.mem_read(RUNTIME+124+23,1) == b'\x06'
    if 'aprs_load_config' in dev.symbol:
        defaults = bytearray(args.nor.read_bytes())
        defaults[GENERAL+35] = 1
        defaults[0x1e030:0x1e038] = bytes([255])*6 + b'\x81\xa5'
        callsign_edges(Menu(args.elf,defaults),defaults)
        outcomes.append(fixed_position_menu(args.elf,raw,defaults,catalog[8][18][0]))
        outcomes.append(compose_sms(args.elf,raw,catalog[8][19][0]))
        outcomes += aprs_operator_menu(args.elf,raw,args.nor.read_bytes(),catalog[8])
        outcomes += clear_history_menu(args.elf,raw,args.nor.read_bytes(),catalog[8])
        outcomes.append(preset_sms_menu(args.elf,raw,args.nor.read_bytes(),catalog[8][24][0]))
    tested = {(r['group'],r['row']) for r in outcomes}
    coverage = []
    for g,titles in catalog.items():
        named = [(i,title[1]) for i,title in enumerate(titles) if title[1] not in ('','未定义')]
        coverage.append(dict(group=names[g][1],original_named=len(named),verified=sum((g,i) in tested for i,_ in named),
                             remaining_menu_rows=[name for i,name in named if (g,i) not in tested]))
    assert sum(c['verified'] for c in coverage) == len(outcomes)
    print(json.dumps(dict(original_groups=len(names), original_bilingual_item_slots=sum(map(len,catalog.values())),
                          named_item_coverage=coverage,
                          aprs_menu_message_frame_hex=callsign_frame,
                          compared=outcomes, contacts=contact_edges(args.elf,args.nor.read_bytes()),
                          memory_selection=memory_selection_cases(args.elf,orig,args.nor.read_bytes()),
                          cancel_preserved=True, ptt_exit_to_rx=True,
                          reboot_language='English',vfo_b_edit_preserves_a=True),indent=2,ensure_ascii=False))


if __name__ == '__main__':
    main()
