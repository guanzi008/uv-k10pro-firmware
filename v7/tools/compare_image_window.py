#!/usr/bin/env python3
"""离线核对原厂、已验证 v6 和 v7 的应用区与官方封包长度边界。"""
import argparse
import hashlib
import json
from pathlib import Path

from fwtool import pack_firmware, unpack_firmware
from verify_image import APP_BASE, APP_LIMIT, DEVICE_FLASH_END, VerificationError


def compare(stock, v6, candidate):
    images = {}
    for name, path, expected in (
        ('stock',stock,'5f548e8be22ae5547e542a571dc3acfb164f77772abc9222db34072bcdec42d3'),
        ('v6',v6,'3805e2e1b8a8d1dbd2eeabd8fd1e8a4de04e6228e14ac7c407748f127acb8c36'),
        ('v7',candidate,None),
    ):
        raw = unpack_firmware(path.read_bytes()).raw
        digest = hashlib.sha256(raw).hexdigest()
        assert expected is None or digest == expected
        images[name] = dict(bytes=len(raw),end=hex(APP_BASE+len(raw)),sha256=digest,
                            cps_256_byte_blocks=(len(raw)+255)//256)
    v6_end = APP_BASE + images['v6']['bytes']
    assert v6_end <= APP_LIMIT
    assert APP_BASE + images['v7']['cps_256_byte_blocks'] * 256 <= APP_LIMIT
    # 用 v7 的真实向量填充至边界，验证最后一个合法字节和超出一个字节的情况。
    padded = raw.ljust(APP_LIMIT-APP_BASE,b'\xff')
    assert unpack_firmware(pack_firmware(padded,'K10V7')).raw == padded
    try:
        pack_firmware(padded+b'\xff','K10V7')
    except VerificationError:
        pass
    else:
        raise AssertionError('超过项目应用区上限的镜像仍能封包')
    return dict(images=images,bytes_after_v6=DEVICE_FLASH_END-v6_end,
                reserved_after_project_limit=DEVICE_FLASH_END-APP_LIMIT,
                last_valid_length_accepted=True,one_extra_byte_rejected=True,physical_flash=False)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('stock','v6','candidate'):
        parser.add_argument(name,type=Path)
    args = parser.parse_args()
    print(json.dumps(compare(args.stock,args.v6,args.candidate),indent=2))
