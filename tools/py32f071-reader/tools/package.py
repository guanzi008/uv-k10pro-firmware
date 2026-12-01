#!/usr/bin/env python3
"""Build the Windows x64 portable GUI and package a pinned upstream OpenOCD."""
import argparse
import hashlib
from pathlib import Path
import os
import subprocess
from tempfile import TemporaryDirectory
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

ROOT = Path(__file__).resolve().parents[1]
NAME = 'py32f071-reader-win-x64.zip'
BACKEND_ROOT = 'xpack-openocd-0.12.0-7'
BACKEND_SHA256 = '6bfd3c97135aafef8affc9af1acf34fd0e2b9ca26044506f6abd7f95b7630052'


def sha256(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def add(archive, name, data):
    info = ZipInfo(name, date_time=(2026, 12, 1, 0, 0, 0))
    archive.writestr(info, data, compress_type=ZIP_DEFLATED, compresslevel=9)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('backend_zip', type=Path, help='official xpack-openocd-0.12.0-7-win32-x64.zip')
    parser.add_argument('--out', type=Path, default=ROOT/'dist')
    args = parser.parse_args()
    if sha256(args.backend_zip) != BACKEND_SHA256:
        parser.error('OpenOCD archive SHA-256 does not match the official xPack release')

    args.out.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix='py32-win-build-') as temporary:
        exe = Path(temporary)/'py32f071-reader.exe'
        env = dict(os.environ, GOOS='windows', GOARCH='amd64', GOAMD64='v1', CGO_ENABLED='0')
        subprocess.run(['go', 'build', '-trimpath', '-buildvcs=false', '-ldflags=-s -w -H windowsgui',
                        '-o', str(exe), '.'], cwd=ROOT, env=env, check=True)
        dest = args.out/NAME
        with ZipFile(args.backend_zip) as stock, ZipFile(dest, 'w') as archive:
            add(archive, exe.name, exe.read_bytes())
            add(archive, 'README.md', (ROOT/'README.md').read_bytes())
            add(archive, 'OPENOCD-SOURCE.md', (ROOT/'OPENOCD-SOURCE.md').read_bytes())
            for config in ('read-flash.cfg', 'swd-common.cfg', 'write-flash.cfg', 'flash-f071.cfg'):
                add(archive, config, (ROOT/config).read_bytes())
            for item in sorted(stock.infolist(), key=lambda row: row.filename):
                prefix, relative = item.filename.split('/', 1)
                assert prefix == BACKEND_ROOT
                if relative and not item.is_dir():
                    add(archive, 'OpenOCD/'+relative, stock.read(item))
        with ZipFile(dest) as check:
            assert check.testzip() is None
            assert 'OpenOCD/bin/openocd.exe' in check.namelist()
        (args.out/'SHA256SUMS').write_text(f'{sha256(dest)}  {dest.name}\n', encoding='ascii')
        print(dest.resolve())


if __name__ == '__main__':
    main()
