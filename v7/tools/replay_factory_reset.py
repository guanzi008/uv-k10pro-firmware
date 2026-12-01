#!/usr/bin/env python3
"""对照原厂中文 8.01.49 的普通复位菜单；原厂、v7 与 SPI 故障模型只修改内存副本。"""
import argparse
import ctypes as ct
import hashlib
import json
import struct
import tempfile
from pathlib import Path

from unicorn import UC_HOOK_CODE, UC_HOOK_MEM_WRITE
from unicorn.arm_const import UC_ARM_REG_LR, UC_ARM_REG_PC
from compare_stock import RETURN, STOCK_HASH
from fwtool import unpack_firmware
from replay_factory_menu import Menu
from replay_settings import END, IMAGE, MANIFEST, MEMORY, OWNER, R, Original, Storage
from replay_startup_channels import NOR_HASH

SECTOR = 4096
TARGETS = (0x10000,0x13000,0x15000,0x1e000,0,0x11000,0x12000,0x16000)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def original(raw, source, mode, cancel):
    dev = Original(raw, source)
    uc = dev.uc
    # 从基本设置分类的“复位”行进入。此处只替代物理 LCD 清屏与显示，不替代菜单处理。
    uc.mem_write(0x20000106,b'\0')
    uc.mem_write(0x20000108,b'\0')
    uc.mem_write(0x20002f24,b'\x14')
    def paint(uc,*unused):
        uc.reg_write(UC_ARM_REG_PC,uc.reg_read(UC_ARM_REG_LR))
    uc.hook_add(UC_HOOK_CODE,paint,begin=0x08015ffc,end=0x08015ffc)
    def key(number, end=RETURN):
        dev.run(0x0800ac1c,end,zip(R,(number,1,0)),max_instructions=8000000)
    key(17); key(17)
    before = len(dev.log)
    previous, = struct.unpack('<I',uc.mem_read(0x20000228,4))
    if previous != mode: key(13)
    assert int.from_bytes(uc.mem_read(0x20000228,4),'little') == mode
    key(17)
    for number in (1-mode,9,mode):
        key(number)
    assert int.from_bytes(uc.mem_read(0x20000228,4),'little') == mode
    assert before == 0 and not dev.log and not dev.sectors and dev.nor == source
    assert uc.mem_read(0x20000217,1)==b'\1'
    if cancel:
        key(18)
        assert not dev.log and not dev.sectors and dev.nor==source
        assert uc.mem_read(0x2000010a,1)==b'\0'
    else:
        key(17,0x08010254)
        assert uc.mem_read(0x20000217,1)==b'\2'
        assert len(dev.log)==(35 if mode else 17)
    return dev


def working_fixture(initial):
    data=bytearray(initial)
    # 区分合法用户配置、公开结构内的未识别字节和字库等不在复位范围的数据。
    for offset,value in ((4,1),(8,0),(22,1),(23,4),(30,13),(35,1),(48,0)):
        data[0x13000+offset]=value
    for offset,text in ((120,b'987'),(128,b'190'),(248,b'MY RADIO'),(264,b'SECOND LINE'),(280,b'RADIO TAG')):
        length=8 if offset<248 else 16
        data[0x13000+offset:0x13000+offset+length]=text.ljust(length,b'\0')
    for offset,value in ((14,6),(15,4),(32,ord('S')),(33,ord('W')),(38,12)):
        data[0x1e000+offset]=value
    struct.pack_into('<III',data,0x1e014,654,32220678,106790234)
    for offset,text,size in ((40,b'XY9ABC',6),(48,b'APTEST',6),(56,b'WIDE1-1',48),
                             (112,b'STATION STATUS',48),(200,b'STATION REPLY',48)):
        data[0x1e000+offset:0x1e000+offset+size]=text.ljust(size,b'\0')
    struct.pack_into('<II',data,0x1e0a8,43502500,59999999)
    for p in (0x17f,0x10038,0x11000+1023,0x12062,0x12115,0x13034,0x130f6,
              0x15017,0x16014,0x16078,0x1e027,0x1e0fa,0x14060,0x18000,0x200a8,0x50012,0x1e0100):
        data[p]=0x96
    # 前5个属性中的未知高位也应保留；低4位仍应成为默认频段。
    data[0x11000]=0x95
    return data


def stock_projection(source,vendor,mode):
    """独立于 C 的可修改范围。保留实际数据，不依赖全零或全 FF 的假设。"""
    out=bytearray(source)
    def copy(a,n): out[a:a+n]=vendor[a:a+n]
    for i in range(14):
        a=0x10000+i*64
        copy(a,56); copy(a+60,2)
    for lo,hi in ((0,10),(11,42),(43,49),(50,52),(64,68),(80,83),(96,102),(104,200),(216,246)):
        copy(0x13000+lo,hi-lo)
    copy(0x15000,16)
    for lo,hi in ((3,39),(40,46),(48,54),(56,104),(112,160),(168,248)):
        copy(0x1e000+lo,hi-lo)
    if mode:
        for i in range(5):
            a=i*64; copy(a,56); copy(a+60,2)
        for i in range(1006):
            a=0x11000+i
            if source[a]==255 or not source[a]&0xf0: copy(a,1)
            else: out[a]=(source[a]&0xf0)|(vendor[a]&15)
        copy(0x12000,1)
        for start,n in ((0x12100,272),(0x12300,272),(0x12500,272),(0x12700,1040)):
            for i in range(n):
                if i<8 or i%8!=5: copy(start+i,1)
        for i in range(32):
            a=0x16000+128*i; copy(a,20); copy(a+24,96)
    return out


def public_same(result,want):
    return result[:OWNER]==want[:OWNER] and result[END:]==want[END:len(result)]


def confirm_arm(elf,source,expected,mode):
    image=bytearray(source)
    lab=Menu(elf,image)
    lab.open(); lab.key(17,12)  # 第0组的第一行向上回绕到最后一行“复位”。
    label=lab.draw()[2]
    assert label in ('RESET','Reset','复位'), label
    lab.key(17)
    if mode: lab.key(13)
    lab.key(17); prompt=lab.draw()[6]
    lab.key(1-mode,9,mode)
    assert lab.draw()[6]==prompt
    assert 'MENU' in prompt and not lab.changes and image==source
    lab.key(18)
    assert not lab.changes and image==source
    lab.key(17)
    lab.key(1-mode,17,13)  # 原厂在确认提示页仍接受方向键和数字，最终选择才生效。
    assert not lab.changes
    lab.paint_stack()
    reboot=[]
    def aircr(uc,_access,_addr,_size,value,_ctx):
        assert value==0x05fa0004
        reboot.append(value); uc.emu_stop()
    hook=lab.uc.hook_add(UC_HOOK_MEM_WRITE,aircr,begin=0xe000ed0c,end=0xe000ed0c)
    try:
        try: lab.key(17)
        except (ValueError,RuntimeError,AssertionError):
            if not reboot: raise
    finally: lab.uc.hook_del(hook)
    assert len(reboot)==1 and public_same(image,expected)
    stack=lab.stack_watermark()
    cold=Menu(elf,image)
    assert not cold.changes
    return dict(row=label,prompt=prompt,reboot_aircr=hex(reboot[0]),commands=len(lab.changes),stack_bytes=stack,cold_state=cold.state())


def faults(model,source,wanted,mode):
    lib=model.lib
    lib.settings_factory_reset.restype=ct.c_bool
    # 先领用一份已经闲置四扇区的工作区；签名首次领用的中断另做测试。
    base=bytearray(source[:END])
    base[OWNER:OWNER+16]=b'K10V7-SETTINGS2\0'
    base[OWNER+16:OWNER+32]=b'K10V7-MEMORY-01\0'
    model.start(base)
    assert lib.settings_factory_reset(mode)
    ops=model.ops()
    assert public_same(bytes(model.data),wanted)
    assert lib.settings_factory_reset(mode) and model.ops()==ops
    successful=0
    for trip in range(1,len(ops)+1):
        for tear in (0,1,2):
            model.start(base)
            model.var('trip').value=trip
            model.var('tear').value=tear
            assert not lib.settings_factory_reset(mode)
            assert lib.simulate_boot(), (mode,trip,tear,'resume')
            data=bytes(model.data)
            assert public_same(data,wanted) or public_same(data,base),(mode,trip,tear,'partial')
            assert lib.settings_factory_reset(mode), (mode,trip,tear,'retry')
            assert public_same(bytes(model.data),wanted)
            successful+=1
    return dict(complete_operations=len(ops),cases=successful,patterns=['before','partial_bits','after'])


def abnormal(model,initial):
    from random import Random
    lib=model.lib
    base=bytearray(initial[:END])
    lib.settings_factory_reset.restype=ct.c_bool
    model.start(base)
    assert not lib.settings_factory_reset(2) and not model.ops()
    ct.c_bool.in_dll(lib,'protect').value=True
    assert not lib.settings_factory_reset(1) and not model.ops()
    rejected=[]
    for address in (OWNER,MANIFEST+100,IMAGE+4095,MEMORY+2048):
        foreign=bytearray(base)
        foreign[address]=0x39
        model.start(foreign)
        assert not lib.settings_factory_reset(1) and bytes(model.data)==foreign
        rejected.append(hex(address))
    for addr,signature in ((OWNER,b'K10V7-SETTINGS2\0'),(OWNER+16,b'K10V7-MEMORY-01\0')):
        base[addr:addr+16]=signature
    model.start(base)
    assert lib.settings_factory_reset(1)
    ops=model.ops()
    trip=next(i for i,(cmd,addr) in enumerate(ops,1) if cmd==0x20 and addr==TARGETS[0])
    guards=[]
    for damage,label in ((MEMORY+12,'task'),(MANIFEST+256+52,'proof'),(IMAGE+6,'image')):
        model.start(base)
        model.var('trip').value=trip
        model.var('tear').value=0
        assert not lib.settings_factory_reset(1)
        model.data[damage]^=1
        before=bytes(model.data)
        assert not lib.simulate_boot() and not model.ops() and bytes(model.data)==before
        guards.append(label)
    # 重启前另一套程序改动一个尚未开始的目标，拒绝对该扇区进行擦写。
    model.start(base)
    model.var('trip').value=trip
    assert not lib.settings_factory_reset(1)
    model.data[0x13035]^=3
    assert not lib.simulate_boot() and model.data[0x13035]==(base[0x13035]^3)
    assert all(addr&~4095 != 0x13000 for _,addr in model.ops())
    # 首次登记前发生位级断电：不重写残缺签名，区分可以恢复和仍需检修的输入。
    bootstrap=[]
    for op in (1,2):
        for tear in (0,1,2):
            model.start(initial)
            model.var('trip').value=op; model.var('tear').value=tear
            assert not lib.settings_factory_reset(0)
            assert public_same(bytes(model.data),initial)
            assert lib.simulate_boot()
            retry=bool(lib.settings_factory_reset(0))
            if not retry: assert public_same(bytes(model.data),initial) and not model.ops()
            bootstrap.append(dict(operation=op,tear=tear,retry=retry))
    return dict(invalid_mode_no_writes=True,write_protected_no_writes=True,foreign_workspaces=rejected,
                crc_rejects=guards,foreign_future_target_preserved=True,first_claim_power_cuts=bootstrap)


def preset_windows(raw,initial,model):
    # 选择第三段的 VFO 开机，待测第五段的变化不影响原厂载入活动侧。
    # 只在测试内存中设定边界，v7 复位不得向任何一张工程表写入。
    rows=[]
    for policy,group,flag,low,high in (
        (0,0,0,43000000,44000000),(0,1,1,43000000,44000000),
        (1,0,0,43000000,44000000),(1,0,2,43000000,44000000),
        (1,1,1,44000000,43000000),(1,1,1,0,0),(1,1,1,43000000,44000000)):
        source=bytearray(initial)
        source[0x19008:0x1900b]=bytes([policy,group,0])
        base=0x1c010 if policy and group else 0x19010
        source[base+8+5]=flag
        struct.pack_into('<I',source,base+80+20,low)
        struct.pack_into('<I',source,base+112+20,high)
        struct.pack_into('<4H',source,0x15000,1001,1001,1001,1001)
        struct.pack_into('<4I',source,0x1e0a8,42999999,43000000,44000000,44000001)
        factory=original(raw,source,0,False)
        model.start(source)
        assert model.lib.settings_factory_reset(0)
        want=stock_projection(source,factory.nor,0)
        assert public_same(bytes(model.data),want)
        rows.append(dict(custom=bool(policy),selected_group=group,flag=flag,low=low,high=high,
                         stored=list(struct.unpack_from('<4I',want,0x1e0a8))))
    return rows


def patterns(raw,initial,model):
    from random import Random
    rows=[]
    for seed in ('all_ff','zero',51,101,65001):
        source=bytearray(initial)
        rng=Random(seed)
        for addr,n in ((0x13000,296),(0x1e000,256),(0x15020,10),(0x16000,128),(0x11000,4)):
            if isinstance(seed,str): data=bytes([255 if seed=='all_ff' else 0])*n
            else: data=bytes(rng.randrange(256) for _ in range(n))
            source[addr:addr+n]=data
        for mode in (0,1):
            factory=original(raw,source,mode,False)
            want=stock_projection(source,factory.nor,mode)
            model.start(source)
            assert model.lib.settings_factory_reset(mode)
            assert public_same(bytes(model.data),want),(seed,mode)
        rows.append(seed)
    return dict(fixtures=rows,modes=[0,1],bytewise_matched=True)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('stock',type=Path); parser.add_argument('elf',type=Path); parser.add_argument('nor',type=Path)
    parser.add_argument('--skip-faults',action='store_true')
    args=parser.parse_args()
    raw=unpack_firmware(args.stock.read_bytes()).raw
    initial=args.nor.read_bytes()
    assert digest(raw)==STOCK_HASH and digest(initial)==NOR_HASH
    report={'stock_sha256':STOCK_HASH,'nor_sha256':NOR_HASH,'fixtures':[]}
    with tempfile.TemporaryDirectory() as directory:
        model=Storage(Path(directory))
        model.lib.settings_factory_reset.restype=ct.c_bool
        for name,source in (('archive',initial),('mixed',working_fixture(initial))):
            for mode in (0,1):
                original(raw, source,mode,True)
                factory=original(raw, source,mode,False)
                want=stock_projection(source,factory.nor,mode)
                model.start(source)
                assert model.lib.settings_factory_reset(mode)
                image=bytes(model.data)
                if not public_same(image,want):
                    diffs=[hex(i) for i in range(OWNER) if image[i]!=want[i]]
                    raise AssertionError((name,mode,diffs[:30],len(diffs)))
                row=dict(fixture=name,mode=mode,stock_erased=[hex(i) for i in sorted(set(factory.sectors))],
                         stock_write_requests=len(factory.log),
                         stock_changed={hex(a):sum(x!=y for x,y in zip(source[a:a+SECTOR],factory.nor[a:a+SECTOR]))
                                        for a in TARGETS if source[a:a+SECTOR]!=factory.nor[a:a+SECTOR]},
                         preserved_differences={hex(a):sum(x!=y for x,y in zip(want[a:a+SECTOR],factory.nor[a:a+SECTOR]))
                                                for a in TARGETS if want[a:a+SECTOR]!=factory.nor[a:a+SECTOR]},
                         projected_sha256=digest(want),cancel_no_write=True)
                row['arm']=confirm_arm(args.elf,source,want,mode)
                if name=='archive' and not args.skip_faults:
                    row['power_cut']=faults(model,source,want,mode)
                report['fixtures'].append(row)
        report['invalid_and_foreign']=abnormal(model,initial)
        report['mutated_patterns']=patterns(raw,initial,model)
        report['preset_windows']=preset_windows(raw,initial,model)
    print(json.dumps(report,ensure_ascii=False,indent=2))


if __name__=='__main__':
    main()
