#!/usr/bin/env python3
"""在两个实际 ARM 映像中逐位比较同一星历和地面观测所产生的五个双精度值和频率。"""
import argparse
import json
from pathlib import Path
import random
import struct
from replay_arm import FRAME, Lab


def calculate(lab, satellite, fix, hz, look):
    # 旧映像合并了三步；新映像分别运行正式接收页使用的三个阶段。
    if 'doppler_calculate' in lab.symbol:
        return lab.call('doppler_calculate', satellite, fix, hz, look)
    orbit, state = FRAME + 0x900, FRAME + 0xb00
    return (lab.call('doppler_prepare_orbit', satellite, orbit) and
            lab.call('doppler_propagate', orbit, fix, state) and
            lab.call('doppler_observe', state, fix, hz, look))


def evaluate(lab,sat,fix,hz):
    lab.uc.mem_write(FRAME,struct.pack('<8d',*sat))
    lab.uc.mem_write(FRAME+80,struct.pack('<4d?7x',*fix))
    lab.uc.mem_write(FRAME+128,b'\xa5'*48)
    ok = calculate(lab,FRAME,FRAME+80,hz,FRAME+128)
    return ok,bytes(lab.uc.mem_read(FRAME+128,48))


def compare(old,new):
    rng = random.Random(4829)
    epoch = 1732881600.
    counts = [0,0]
    for i in range(128):
        sat = (epoch,rng.uniform(-0.0001,0.0001),
               (0,51.6,98,179.999,180)[i%5],rng.uniform(0,360),
               (0,1e-7,.001,.1,.7)[i//5%5],rng.uniform(0,360),
               rng.uniform(0,360),(6.4,12.,15.5,17.,18.)[i//3%5])
        fix = ((-90,-60,0,45,90)[i%5],rng.uniform(-180,180),
               rng.uniform(-400,6000),epoch+rng.uniform(-7,7)*86400,bool(i%2))
        hz = (145000000,435000000)[i%2]
        previous = evaluate(old,sat,fix,hz)
        assert previous == evaluate(new,sat,fix,hz), i
        counts[bool(previous[0])] += 1
    assert all(counts)
    return dict(identical_observations=counts[1],identical_rejections=counts[0],bytes_per_observation=48)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('baseline',type=Path)
    parser.add_argument('candidate',type=Path)
    args = parser.parse_args()
    print(json.dumps(compare(Lab(args.baseline),Lab(args.candidate)),indent=2))
