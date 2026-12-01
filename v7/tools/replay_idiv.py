#!/usr/bin/env python3
"""在 ARM 指令模型核对 32 位有符号除法的商、余数、零除数以及溢出端点。"""
import argparse
import itertools
import json
from pathlib import Path
import random

from unicorn.arm_const import UC_ARM_REG_R1
from replay_arm import Lab


def result(lab, a, b, symbol="__aeabi_idivmod"):
    q = lab.call(symbol,a & 0xffffffff,b & 0xffffffff)
    return q,lab.uc.reg_read(UC_ARM_REG_R1)


def verify(elf, reference=None):
    lab = Lab(elf)
    old = Lab(reference) if reference else None
    bounds = (-2**31,-2**31+1,-65536,-32768,-255,-2,-1,0,1,2,255,32767,65535,2**31-2,2**31-1)
    pairs = list(itertools.product(bounds,repeat=2))
    rng = random.Random(4829)
    pairs.extend((rng.randrange(-2**31,2**31),rng.randrange(-2**31,2**31)) for _ in range(4096))
    for a,b in pairs:
        q = abs(a)//abs(b) if b else 0
        if (a < 0) != (b < 0): q = -q
        got = result(lab,a,b)
        assert got == (q & 0xffffffff,(a-b*q) & 0xffffffff), (a,b,got)
        if old: assert got == result(old,a,b), (a,b,got)
    edges = (0,1,2,3,15,16,17,255,65535,1<<16,(1<<31)-1,1<<31,0xfffffffe,0xffffffff)
    unsigned = list(itertools.product(edges,repeat=2))
    for _ in range(2048):
        a = rng.getrandbits(32)
        unsigned.extend(((a,rng.getrandbits(32)),(a,rng.randrange(1,1025))))
    for a,b in unsigned:
        expected = divmod(a,b) if b else (0,a)
        assert result(lab,a,b,'__aeabi_uidivmod') == expected, (a,b)
        if old: assert result(old,a,b,'__aeabi_uidivmod') == expected
    return dict(signed_divmod_cases=len(pairs), unsigned_divmod_cases=len(unsigned),
                compared_toolchain_elf=bool(old))


if __name__ == '__main__':
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('elf',type=Path)
    p.add_argument('--reference',type=Path)
    args = p.parse_args()
    print(json.dumps(verify(args.elf,args.reference),indent=2))
