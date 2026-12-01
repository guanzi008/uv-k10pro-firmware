#!/usr/bin/env python3
"""以较早功能相同或较少的 ELF 为基线，比较全部机身设置在原厂标题不可读时的实绘帧。"""
import argparse
import hashlib
import json
from pathlib import Path

from replay_arm import FRAME
from replay_factory_menu import Menu
from replay_startup_channels import NOR_HASH


def catalog(elf, nor):
    # 实备份提供标题索引；第二台仿真机保留信道和字模，仅清空原厂双语标题。
    original, erased = bytearray(nor), bytearray(nor)
    erased[0x9c000:0x9ffc0] = bytes([255]) * 0x3fc0
    normal, backup = Menu(elf,original), Menu(elf,erased)
    normal.open()
    backup.open()

    def key(*codes):
        normal.key(*codes)
        backup.key(*codes)

    def shown():
        stock_titles = normal.draw()
        fallback = backup.draw()
        assert fallback[2].isascii() and fallback[2]
        return stock_titles[2], (fallback[2],fallback.get(4,''),bytes(backup.uc.mem_read(FRAME,1024)))

    groups, entries = {}, {}
    while True:
        group, screen = shown()
        if group in groups:
            assert group == next(iter(groups))
            break
        groups[group] = screen
        key(17)
        first = None
        while True:
            label, item = shown()
            name = (group, label)
            if name in entries:
                assert name == first
                break
            if first is None:
                first = name
            entries[name] = item
            key(13)
        key(18,13)
    return groups, entries


def compare(old, new, nor):
    prior, current = catalog(old,nor), catalog(new,nor)
    frames = 0
    for before, after in zip(prior,current):
        for name,(title,following,pixels) in before.items():
            now, successor, frame = after[name]
            assert title == now, (name,title,now)
            if following == successor:
                assert pixels == frame, name
                frames += 1
    return dict(prior_item_titles=len(prior[1]),current_item_titles=len(current[1]),
                prior_category_titles=len(prior[0]),identical_complete_frames=frames)


if __name__ == '__main__':
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('baseline',type=Path)
    p.add_argument('candidate',type=Path)
    p.add_argument('nor',type=Path)
    args = p.parse_args()
    snapshot = args.nor.read_bytes()
    assert hashlib.sha256(snapshot).hexdigest() == NOR_HASH
    print(json.dumps(compare(args.baseline,args.candidate,snapshot),indent=2))
