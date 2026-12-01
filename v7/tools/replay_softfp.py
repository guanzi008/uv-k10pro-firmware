#!/usr/bin/env python3
"""执行 Cortex-M0+ 的八种单/双精度运算，检验边界、舍入和符号位。"""
import argparse
import itertools
import json
import math
import operator
import random
import struct
from pathlib import Path

from unicorn.arm_const import UC_ARM_REG_R1
from replay_arm import Lab


def divide(x, y):
    if y != 0:
        return x / y
    if x == 0 or math.isnan(x):
        return math.nan
    return math.copysign(math.inf, math.copysign(1, x) * math.copysign(1, y))


def verify(lab, name, width, fmt, mantissa, operation):
    if name not in lab.symbol:
        return 0
    sign = 1 << (width - 1)
    exp = sign - (1 << mantissa)
    mask = (1 << width) - 1
    common = (0,1,(1<<mantissa)-1,1<<mantissa,exp-1,exp,exp+1,exp+(1<<(mantissa-1)))
    values = [n|s for n in common for s in (0,sign)]
    rng = random.Random(4829)
    pairs = [*itertools.product(values, repeat=2), *((rng.getrandbits(width),rng.getrandbits(width)) for _ in range(2048))]
    for a,b in pairs:
        args = [a,b] if width == 32 else [a&0xffffffff, a>>32, b&0xffffffff, b>>32]
        actual = lab.call(name,*args)
        if width == 64:
            actual |= lab.uc.reg_read(UC_ARM_REG_R1) << 32
        x,y = [struct.unpack(fmt,k.to_bytes(width//8,'little'))[0] for k in (a,b)]
        wanted = operation(x, y)
        if math.isnan(wanted):
            assert actual & exp == exp and actual & (mask>>1 ^ exp), (name,a,b,actual)
        else:
            try:
                encoded = struct.pack(fmt,wanted)
            except OverflowError:
                encoded = struct.pack(fmt,math.copysign(math.inf,wanted))
            assert actual == int.from_bytes(encoded,'little'), (name,a,b,actual,encoded.hex())
    return len(pairs)


if __name__ == '__main__':
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('elf',type=Path)
    lab = Lab(p.parse_args().elf)
    outcomes = {}
    for prefix, width, fmt, mantissa in (('f',32,'<f',23), ('d',64,'<d',52)):
        for suffix, operation in (('add',operator.add), ('sub',operator.sub), ('mul',operator.mul), ('div',divide)):
            name = '__aeabi_' + prefix + suffix
            outcomes[name] = verify(lab, name, width, fmt, mantissa, operation)
    print(json.dumps(outcomes, indent=2))
