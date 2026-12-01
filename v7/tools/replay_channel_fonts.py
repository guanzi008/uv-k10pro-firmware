#!/usr/bin/env python3
"""逐像素读取已链接 v7 的 LCD 输出，对照整份原厂字库与 v6 全字库。"""
import argparse
import hashlib
import json
from pathlib import Path
from zipfile import ZipFile

from replay_arm import FRAME
from replay_startup_channels import PanelStartup, fixture
from spectrum_fixture import lcd_preview

BASE = 0x56c00
ANCHOR = 0x96a22


def slots():
    for lead in range(0xa1, 0xf8):
        for trail in range(0xa1, 0xff):
            code = bytes((lead, trail))
            try:
                code.decode('gb2312')
            except UnicodeDecodeError:
                continue
            yield code, BASE + 32 * (94 * (lead - 0xa1) + trail - 0xa1)


def verify(elf, nor, name, crop, shift, out):
    lab = PanelStartup(elf)
    lab.nor = nor
    x0, width = crop
    lost_old, examined, all_pixels = 0, 0, 0
    def render(code):
        lab.uc.mem_write(FRAME + 2048, code + b'\0')
        lab.uc.mem_write(FRAME, bytes(1024))
        lab.call('display_channel_name', FRAME, 1, FRAME + 2048, 0)
        return lab.uc.mem_read(FRAME + 128, 256)

    for code, start in slots():
        g = nor[start:start + 32]
        columns = [g[j] | g[j+16] << 8 for j in range(16)]
        old_count = sum((col & 0x3ffc).bit_count() for col in columns[2:14])
        count = sum(col.bit_count() for col in columns)
        lost_old += count > old_count
        expected = bytearray(256)
        for j in range(width):
            bits = columns[j+x0] >> shift
            expected[j] = bits & 0xff
            expected[j + 128] = bits >> 8
        actual = render(code)
        assert actual == expected and sum(b.bit_count() for b in actual) == count, (name, code.hex())
        all_pixels += count
        examined += 1
    assert examined == 7445
    for c in range(0x21, 0x7f):
        g = nor[0x56300 + 6*(c-33):0x56300 + 6*(c-32)]
        actual = render(bytes([c]))
        assert all((actual[j] | actual[128+j] << 8) == val << 3 for j,val in enumerate(g))
    # 演示用的两条信道名，导入保留正式字库的原厂格式合成设置。
    image = fixture()
    image[0x50000:0xa0000] = nor[0x50000:0xa0000]
    for index, label in ((22, '上海无线电中继台'), (15, 'K10 Pro CH-016')):
        data = label.encode('gb2312')
        image[index*64+24:index*64+40] = data.ljust(16,b'\0')
    lab.start(image)
    frames = []
    for now in (0, 1350):
        lab.call('panel_draw', FRAME, now)
        fb = bytes(lab.uc.mem_read(FRAME, 1024))
        frames.append(fb)
        if out and now == 0:
            lcd_preview(fb).save(out / f'channel-font-{name}-{now}.png')
    assert frames[0][128:384] == frames[1][128:384] and frames[0][384:512] == frames[1][384:512]
    # 八字一次完整显示；第八字的列数据已经出现在旧 96 像素窗口以外。
    last = 128 + 7 * (width + 1)
    assert any(frames[0][last:last+width]) or any(frames[0][last+128:last+128+width])
    return dict(gb2312=examined, ascii=94, lcd_ink_pixels=all_pixels, previously_clipped=lost_old,
                ink_preserved=True, full_eight_character_name=True, anchor=nor[ANCHOR:ANCHOR+8].hex())


def apply_v6_fonts(nor, path):
    with ZipFile(path) as archive:
        for file in archive.namelist():
            if file.startswith('bitmaps/') and file.endswith('.bin'):
                address = int(Path(file).stem,16)
                data = archive.read(file)
                assert 0 <= address <= len(nor) - len(data)
                nor[address:address+len(data)] = data


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('elf', type=Path)
    p.add_argument('nor', type=Path)
    p.add_argument('--v6', type=Path, help='已归档的 v6 全字库 ZIP')
    p.add_argument('--screens', type=Path, help='已有目录，保存实际 LCD 帧')
    args = p.parse_args()
    nor = bytearray(args.nor.read_bytes())
    assert nor[ANCHOR:ANCHOR+8].hex() == 'c07c54d6547cc048'
    results = {'stock': verify(args.elf,nor,'stock',(2,13),0,args.screens)}
    if args.v6:
        apply_v6_fonts(nor,args.v6)
        assert nor[ANCHOR:ANCHOR+8].hex() == '80f098f08080d0b0'
        results['v6'] = verify(args.elf,nor,'v6',(2,12),1,args.screens)
        results['v6_zip_sha256'] = hashlib.sha256(args.v6.read_bytes()).hexdigest()
    # 未知资源逐列保留 16×16，边缘有墨点也须出现。
    nor[ANCHOR:ANCHOR+8] = b'\xee' * 8
    nor[BASE:BASE+32] = bytes([1] + [0]*30 + [128])
    candidate = PanelStartup(args.elf)
    candidate.nor = nor
    candidate.uc.mem_write(FRAME + 2048, b'\xa1\xa1\0')
    candidate.call('display_channel_name', FRAME, 1, FRAME + 2048, 0)
    assert candidate.uc.mem_read(FRAME + 128,1)[0] == 1
    assert candidate.uc.mem_read(FRAME + 256 + 15,1)[0] == 128
    # 未识别的 16 列资源保留字间距，8 个字需要 136 像素，按整字滚动。
    for i in range(8):
        nor[BASE+32*i:BASE+32*(i+1)] = bytes([i+1]*32)
    candidate.uc.mem_write(FRAME + 2048, b''.join(bytes((0xa1,0xa1+i)) for i in range(8)) + b'\0')
    for now, first, last in ((0,1,7),(1350,2,8),(2700,1,7)):
        candidate.uc.mem_write(FRAME, bytes(1024))
        candidate.call('display_channel_name', FRAME, 1, FRAME + 2048, now)
        assert candidate.uc.mem_read(FRAME+128,1)[0] == first
        assert candidate.uc.mem_read(FRAME+128+6*17,1)[0] == last
    results['unknown_font_whole_glyph_scroll'] = True
    print(json.dumps(results, indent=2))


if __name__ == '__main__':
    main()
