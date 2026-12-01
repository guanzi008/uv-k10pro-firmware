#!/usr/bin/env python3
"""在两个版本的 FT8 消息入口比较非标准呼号、自由文本、字段类型和文字位置。"""
import argparse
import ctypes as C
import json
from pathlib import Path
import random
import subprocess
import tempfile


def decoder(root, target):
    src = root / 'third_party/ft8_lib'
    subprocess.run(['cc','-std=c11','-O2','-shared','-fPIC','-DFTX_NO_LOGGING',
                    str(src/'message.c'),str(src/'text.c'),'-o',str(target)],check=True)
    lib = C.CDLL(str(target))
    fn = lib.ftx_message_decode
    fn.argtypes = [C.c_void_p]*4
    def decode(payload):
        text = C.create_string_buffer(36)
        fields = C.create_string_buffer(20)
        msg = C.create_string_buffer(payload + bytes(2))
        rc = fn(msg,None,text,fields)
        return rc,text.value,fields.raw
    return decode


def cases(radix, chars, rng):
    limit = radix**chars
    values = {0,1,limit-1}
    for i in range(chars):
        values.update((radix**i-1,radix**i,radix**i+1))
    for i in range(limit.bit_length()):
        values.update(v for v in (2**i-1,2**i,2**i+1) if v < limit)
    values.update(rng.randrange(limit) for _ in range(1024))
    return sorted(values)


def compare(previous,current):
    rng = random.Random(38)
    out = {}
    for radix,width in ((38,11),(42,13)):
        count = 0
        for value in cases(radix,width,rng):
            if radix == 38:
                for flip,report,cq in ((0,0,1),(0,3,0),(1,1,0),(1,2,0)):
                    # 普通 type 4 的字段依次是 12 位散列、58 位呼号、翻转、2 位答语、CQ、i3。
                    payload = (rng.randrange(4096)<<68) | (value<<10) | (flip<<9) | (report<<7) | (cq<<6) | (4<<3)
                    data = payload.to_bytes(10,'big')
                    assert previous(data) == current(data) and current(data)[0] == 0
                    count += 1
            else:
                data = (value<<9).to_bytes(10,'big')
                assert previous(data) == current(data) and current(data)[0] == 0
                count += 1
        out['nonstandard_calls' if radix == 38 else 'free_texts'] = count
    return out


if __name__ == '__main__':
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('baseline',type=Path)
    p.add_argument('candidate',type=Path)
    a = p.parse_args()
    with tempfile.TemporaryDirectory(prefix='k10-ft8-payloads-') as temp:
        root = Path(temp)
        print(json.dumps(compare(decoder(a.baseline,root/'old.so'),decoder(a.candidate,root/'new.so')),indent=2))
