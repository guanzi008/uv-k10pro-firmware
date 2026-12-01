#!/usr/bin/env python3
"""检查 ELF 内共用的十进制输出和帧字段边界，频率显示到 10 Hz。"""
import argparse
import hashlib
import json
from pathlib import Path
import random

from replay_arm import FRAME, Lab


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('elf', type=Path)
    args = parser.parse_args()
    lab = Lab(args.elf)
    randomizer = random.Random(80149)
    values = {0,1,0xffffffff}
    for n in range(1,10):
        values.update((10**n-1,10**n,10**n+1))
    values.update(randomizer.getrandbits(32) for _ in range(64))
    frequencies = values | {136000000,145003040,435012345,999999,1000000,1000001}
    guard = bytes([0xb3])*32
    addr = FRAME + 1
    counts = {}
    digest = hashlib.sha256()

    def check(fn, value, want, end, *args):
        lab.uc.mem_write(FRAME,guard)
        result = lab.call(fn,addr,value,*args)
        actual = bytes(lab.uc.mem_read(FRAME,len(guard)))
        assert actual == guard[:1] + want + guard[1+len(want):], (fn,value,args,actual,want)
        assert result == end
        counts[fn] = counts.get(fn,0) + 1
        digest.update(actual)

    for value in sorted(values):
        digits = str(value).encode()
        check('format_decimal',value,digits+b'\0',addr+len(digits))
        for width in (0,1,2,3,4,5,6,8,10,13):
            data = digits.rjust(width,b'0')
            check('decimal_bytes',value,data,len(data),width)
            check('format_number',value,data+b'\0',addr+len(data),width)
    for hz in sorted(frequencies):
        display = f'{hz//1000000}.{hz%1000000//10:05d}'.encode()
        check('format_frequency',hz,display+b'\0',addr+len(display))
    print(json.dumps({'cases':counts, 'guarded_bytes_sha256':digest.hexdigest()},indent=2))


if __name__ == '__main__':
    main()
