#!/usr/bin/env python3
"""将当前构建启用的菜单项目编成四字节记录，并压缩 NOR 缺席时的英文标题。"""
from collections import Counter
from pathlib import Path
import re
import sys


def encode(titles):
    # 每个新符号表示两个已有符号。整张表连续压缩，分隔用的 NUL 也可以入词典。
    if any('\0' in name for name in titles):
        raise ValueError('menu title contains NUL')
    original = b'\0'.join(name.encode('ascii') for name in titles) + b'\0'
    encoded = original
    pairs = []
    depth = [0] * 128
    for index in range(128):
        counts = Counter(a * 256 + b for a, b in zip(encoded, encoded[1:]))
        best, pair = 2, b''
        for key, possible in counts.most_common():
            if possible <= best:
                break
            candidate = key.to_bytes(2, 'big')
            matches = encoded.count(candidate)
            if matches > best:
                best, pair = matches, candidate
        if not pair:
            break
        pairs.append(pair)
        depth.append(1 + max(depth[pair[0]], depth[pair[1]]))
        encoded = encoded.replace(pair, bytes([128 + index]))

    # 编译期验证每个标题与终止符，并测定 Thumb 解码器的展开栈上限。
    decoded = encoded
    for index in reversed(range(len(pairs))):
        decoded = decoded.replace(bytes([128 + index]), pairs[index])
    assert decoded == original
    return pairs, encoded, max(1, max(depth))


def array(name, payload):
    data = ','.join(map(str, payload))
    return f'static const uint8_t {name}[] = {{{data}}};'


def compile_menu(source):
    rows = []
    for line in source.splitlines():
        if not line.strip():
            continue
        match = re.fullmatch(r'\s*MENU\("([^"]+)",\s*(.*?)\)\s*', line)
        if not match:
            raise ValueError('invalid menu entry: '+line)
        fields = [value.strip() for value in match[2].split(',')]
        if len(fields) != 7:
            raise ValueError(line)
        rows.append((match[1], fields))
    limits = list(dict.fromkeys(tuple(fields[4:]) for _, fields in rows))
    if len(limits) > 256:
        raise ValueError('too many menu ranges')
    print('static const struct limits ranges[] = {')
    for lo, hi, initial in limits:
        print(f'  {{{lo}/SCALE({hi}),{hi}/SCALE({hi}),{initial}/SCALE({hi}),SCALE({hi})}},')
    print('};\nstatic const struct item items[] = {')
    for _, (group, row, offset, fmt, *bound) in rows:
        print(f'  {{{group},{row},{fmt},{offset},{limits.index(tuple(bound))}}},')
    print('};')
    names = [name for name, _ in rows]
    pairs, codes, depth = encode(names)
    print(array('title_pairs', b''.join(pairs)))
    print(array('title_codes', codes))
    print(f'#define MENU_TITLE_PENDING {depth}')
    print(f'#define MENU_TITLE_BYTES {max(map(len, names))+1}')


if __name__ == '__main__':
    compile_menu(Path(sys.argv[1]).read_text(encoding='ascii'))
