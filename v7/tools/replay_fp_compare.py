#!/usr/bin/env python3
"""比较 ARM 映像实际保留的 EABI 浮点谓词，覆盖无序值、带符号零、非正规数与随机位型。"""
import argparse
import json
import math
import operator
from pathlib import Path
import random
import struct
from replay_arm import Lab

PREDICATES = {'eq':operator.eq, 'lt':operator.lt, 'le':operator.le, 'gt':operator.gt,
              'ge':operator.ge, 'un':lambda a,b:math.isnan(a) or math.isnan(b)}


def verify(elf,baseline=None):
    new = Lab(elf)
    old = Lab(baseline) if baseline else None
    rng = random.Random(4829)
    results = {}
    for bits, exp, tag, fmt in ((32,8,'f','f'),(64,11,'d','d')):
        sign = 1 << (bits-1)
        infinity = sign - (1 << (bits-exp-1))
        half_nan = 1 << (bits-exp-2)
        seeds = (0,1,half_nan*2-1,half_nan*2,infinity-1,infinity,infinity+1,infinity+half_nan,sign-1)
        bounds = [value|s for value in seeds for s in (0,sign)]
        pairs = [(a,b) for a in bounds for b in bounds]
        pairs.extend((rng.getrandbits(bits),rng.getrandbits(bits)) for _ in range(1024))
        for suffix, predicate in PREDICATES.items():
            name = '__aeabi_' + tag + 'cmp' + suffix
            if name not in new.symbol: continue
            for a,b in pairs:
                packed = a.to_bytes(bits//8,'little') + b.to_bytes(bits//8,'little')
                words = struct.unpack('<'+'I'*(bits//16),packed)
                x,y = struct.unpack('<'+fmt*2,packed)
                actual = new.call(name,*words)
                assert actual == predicate(x,y), (name,hex(a),hex(b),actual)
                if old:
                    assert old.call(name,*words) == actual, (name,hex(a),hex(b))
            results[name] = len(pairs)
    return results


if __name__ == '__main__':
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('elf',type=Path)
    p.add_argument('--baseline',type=Path)
    args = p.parse_args()
    print(json.dumps({'predicate_comparisons':verify(args.elf,args.baseline)},indent=2))
