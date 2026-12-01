#!/usr/bin/env python3
"""在优化前后两份 ELF 上执行相同的双精度三角运算，逐位比较返回值。"""
import argparse
import json
import math
import random
import struct
from pathlib import Path

from unicorn.arm_const import UC_ARM_REG_R1
from replay_arm import Lab


def result(lab, function, *values):
    words = [word for value in values for word in struct.unpack('<II',struct.pack('<d',value))]
    low = lab.call(function,*words)
    return low | (lab.uc.reg_read(UC_ARM_REG_R1) << 32)


def compare(previous, current):
    old, new = Lab(previous), Lab(current)
    rng = random.Random(4829)
    angles = [k*math.pi/4+epsilon for k in range(-16,17) for epsilon in (0.,-1e-13,1e-13)]
    angles.extend(rng.uniform(-10000,10000) for _ in range(160))
    pairs = [(y,x) for y in (-1.,-0.,0.,1.) for x in (-1.,-0.,0.,1.)]
    pairs.extend((math.sin(angle),math.cos(angle)) for angle in angles)
    cases = {'orbit_sin':[(x,) for x in angles], 'orbit_cos':[(x,) for x in angles], 'orbit_atan2':pairs}
    for name, vectors in cases.items():
        for values in vectors:
            assert result(old,name,*values) == result(new,name,*values), (name,values)
    return {name:len(vectors) for name,vectors in cases.items()}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('previous',type=Path)
    parser.add_argument('current',type=Path)
    args = parser.parse_args()
    print(json.dumps(compare(args.previous,args.current),indent=2))
