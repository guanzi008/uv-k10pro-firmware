#!/usr/bin/env python3
"""在同一临时构建目录切换全部功能组合，核对产物、链接符号和面板。"""

import argparse
import itertools
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

from fwtool import unpack_firmware
from replay_arm import APP_BASE, BUILD_FEATURES
from replay_panel import PanelModel

ROOT = Path(__file__).resolve().parents[1]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--make", default="make")
    parser.add_argument("--cross-compile", default="arm-none-eabi-")
    parser.add_argument("--keypad", choices=("0", "1"), default="1")
    parser.add_argument("--bk1080", choices=("0", "1"), default="0")
    parser.add_argument("--shard", default="1/1", metavar="I/N",
                        help="只运行第 I 组，I 从 1 开始。各组使用独立构建目录。")
    args = parser.parse_args()
    features = tuple(f for f in BUILD_FEATURES if args.bk1080 == "0" or f != "SI4732")
    count = 1 << len(features)
    try:
        part, total = (int(value) for value in args.shard.split("/"))
    except ValueError:
        parser.error("--shard 格式为 I/N")
    if not 1 <= part <= total <= count:
        parser.error(f"--shard 须满足 1 <= I <= N <= {count}")
    flags_all = itertools.product((0, 1), repeat=len(features))
    # 子构建自带明确的配置和输出位置，脱离外层 make 的变量覆盖和并发任务池。
    env = os.environ.copy()
    for key in ("MAKEFLAGS", "MFLAGS", "GNUMAKEFLAGS", "MAKEOVERRIDES"):
        env.pop(key, None)
    rows = []
    with tempfile.TemporaryDirectory(prefix="uvk10pro-v7-matrix-") as temporary:
        build = Path(temporary)
        for flags in itertools.islice(flags_all, (part-1)*count//total, part*count//total):
            selected = dict(zip(features, flags))
            selected["BK1080"] = int(args.bk1080)
            if args.bk1080 == "1":
                selected["SI4732"] = 0
            enabled = {name for name, value in selected.items() if value}
            command = [args.make, "-s", "--no-print-directory", "-j2", "arm", "cps", "test",
                       f"BUILD={build}", f"CROSS_COMPILE={args.cross_compile}", f"PYTHON={sys.executable}",
                       f"KEYPAD={args.keypad}", "HSE_HZ=16000000"]
            result = subprocess.run(command + [f"{k}={v}" for k, v in selected.items()], cwd=ROOT,
                                    env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            if result.returncode:
                sys.exit(f"{selected}\n{result.stdout}")
            lab = PanelModel(build / "k10pro-v7.elf", False, enabled)
            raw = (build / "k10pro-v7.raw.bin").read_bytes()
            decoded = unpack_firmware((build / "K10PRO_V7_CPS.bin").read_bytes())
            assert decoded.version == lab.version and decoded.raw == raw
            assert lab.symbol["_flash_image_end"] - APP_BASE == len(raw)
            assert bytes(lab.uc.mem_read(APP_BASE, len(raw))) == raw
            outcome = lab.boot()
            rows.append({"enabled": sorted(enabled), "app_bytes": len(raw),
                         "static_ram_with_fault_stack": lab.symbol["_ram_used_end"] - 0x20000000,
                         "checked_keys_and_exits": outcome["feature_key_checks"]})
    print(json.dumps(rows, indent=2))


if __name__ == "__main__":
    main()
