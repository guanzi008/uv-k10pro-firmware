#!/usr/bin/env python3
"""从真实机身菜单逐项翻转双语选项，核对重构前后的 1,024 字节 LCD 帧。"""
import argparse
import hashlib
import json
from pathlib import Path
from compare_stock import STOCK_HASH
from fwtool import unpack_firmware
from replay_arm import FRAME
from replay_factory_menu import Factory, Menu
from replay_startup_channels import NOR_HASH

# 每种选项类型取一个普通机身入口；同一格式的其余项目常规菜单回放另行核对。
CASES = ((0,2,2),(0,3,4),(0,6,5),(0,8,13),(0,19,2),
         (1,6,3),(1,8,2),(1,11,4),(1,12,2),(1,13,4),
         (2,1,3),(2,9,2),(2,12,2),(2,13,2),(2,15,4),
         (3,0,3),(6,13,6),(8,2,2),(8,3,3))


def compare(raw, prior, current, initial):
    stock = Factory(raw)
    stock.nor = initial
    results = {}
    for language in (0,1):
        nor = bytearray(initial)
        nor[0x13023] = language
        before = bytes(nor)
        machines = [Menu(elf,bytearray(nor)) for elf in (prior,current)]
        for d in machines: d.open()
        def press(*keys):
            for d in machines: d.key(*keys)
        def seek(labels, limit):
            for _ in range(limit):
                seen = [d.draw()[2] for d in machines]
                assert seen[0] == seen[1],seen
                if seen[0] in labels: return
                press(13)
            raise AssertionError(labels)
        frames = 0
        for group,row,count in CASES:
            seek(stock.pair(group),12)
            press(17)
            seek(stock.pair(group,row),30)
            press(17)
            values = set()
            for _ in range(count):
                pages = [d.draw() for d in machines]
                assert pages[0] == pages[1], (language,group,row,pages)
                assert bytes(machines[0].uc.mem_read(FRAME,1024)) == bytes(machines[1].uc.mem_read(FRAME,1024))
                values.add(pages[0][4])
                frames += 1
                press(12)
            assert len(values) == count,(language,group,row,values)
            press(18,18)
        assert all(bytes(d.nor) == before for d in machines)
        results['English' if language else '中文'] = frames
    return dict(value_types=len(CASES), identical_lcd_frames=results)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('stock','prior','current','nor'):
        parser.add_argument(name,type=Path)
    args = parser.parse_args()
    raw = unpack_firmware(args.stock.read_bytes()).raw
    nor = args.nor.read_bytes()
    assert hashlib.sha256(raw).hexdigest() == STOCK_HASH and hashlib.sha256(nor).hexdigest() == NOR_HASH
    print(json.dumps(compare(raw,args.prior,args.current,nor),ensure_ascii=False,indent=2))
