#!/usr/bin/env python3
"""用 Unicorn 回放指定实机镜像的 BL 入口、正常升级与应用交接。"""

import argparse
import hashlib
import json
import struct
from pathlib import Path

from unicorn import Uc, UC_ARCH_ARM, UC_HOOK_CODE, UC_HOOK_MEM_READ, UC_MODE_MCLASS, UC_MODE_THUMB
from unicorn.arm_const import (
    UC_ARM_REG_LR, UC_ARM_REG_MSP, UC_ARM_REG_PC, UC_ARM_REG_R0,
    UC_ARM_REG_R1, UC_ARM_REG_R2, UC_ARM_REG_R3, UC_CPU_ARM_CORTEX_M0,
)

FLASH = 0x08000000
APP = 0x08002000
FLASH_SIZE = 128 * 1024
SRAM = 0x20000000
STATE = SRAM + 0x20
BUFFER = SRAM + 0x09A0
RETURN = SRAM + 0x3E00
GPIO_INPUT = (0x50000410, 0x50000010, 0x50000810)
PROVISION_PAGE = FLASH + 0x1F00
SAMPLE_SHA256 = "2c894db482ca4a27fdec1538200adef7ea383463bd8eaac12273078d731aa73a"


def hex32(number):
    return f"0x{number:08X}"


def emulated_device(image):
    uc = Uc(UC_ARCH_ARM, UC_MODE_THUMB | UC_MODE_MCLASS)
    uc.ctl_set_cpu_model(UC_CPU_ARM_CORTEX_M0)
    for base, size in ((FLASH, FLASH_SIZE), (SRAM, 0x4000), (0x50000000, 0x2000),
                       (0x40013000, 0x1000), (0x40020000, 0x3000), (0xE000E000, 0x1000),
                       (0x1FFF3000, 0x1000)):
        uc.mem_map(base, size)
    uc.mem_write(FLASH, image)
    return uc


def return_from_hook(uc):
    uc.reg_write(UC_ARM_REG_PC, uc.reg_read(UC_ARM_REG_LR))


def run(uc, entry, handlers, *args):
    stopped = None

    def on_code(cpu, address, _size, _data):
        handlers[address](cpu)

    def stop(cpu, _address, _size, _data):
        nonlocal stopped
        stopped = cpu.reg_read(UC_ARM_REG_PC)
        cpu.emu_stop()

    for address in {*handlers, RETURN}:
        callback = on_code if callable(handlers.get(address)) else stop
        uc.hook_add(UC_HOOK_CODE, callback, begin=address, end=address)
    for reg, arg in zip((UC_ARM_REG_R0, UC_ARM_REG_R1, UC_ARM_REG_R2, UC_ARM_REG_R3), args):
        uc.reg_write(reg, arg)
    uc.reg_write(UC_ARM_REG_MSP, SRAM + 0x2D80)
    uc.reg_write(UC_ARM_REG_LR, RETURN | 1)
    uc.emu_start(entry | 1, 0, count=30000)
    if stopped is None:
        raise RuntimeError(f"回放未到达终点 {hex32(entry)}")
    return stopped


def boot(image, keys, expected, app_sp=None):
    uc = emulated_device(image)
    initial_sp, reset = struct.unpack_from("<II", image, APP - FLASH)
    if app_sp is not None:
        initial_sp = app_sp
        uc.mem_write(APP, struct.pack("<I", app_sp))
    for address, value in zip(GPIO_INPUT, keys):
        uc.mem_write(address, struct.pack("<I", value))

    reads = []
    sends = []

    def gpio_hook(cpu, _access, address, _size, _value, _data):
        reads.append(read_gpio(cpu, address))

    for address in GPIO_INPUT:
        uc.hook_add(UC_HOOK_MEM_READ, gpio_hook, begin=address, end=address + 3)

    def uart_send(cpu):
        address = cpu.reg_read(UC_ARM_REG_R0)
        size = cpu.reg_read(UC_ARM_REG_R1)
        sends.append((address, size))
        return_from_hook(cpu)

    # 外设初始化和延时使用替身，实际 GPIO 读取、分支和 MSP 切换由原指令执行。
    handlers = dict.fromkeys(
        (0x08000D18, 0x080008B4, 0x08000B98, 0x08000AFC, 0x08000688,
         0x08000C08, 0x08000A10, 0x08000F48), return_from_hook,
    )
    app_startup_done = (reset & ~1) + 4
    handlers.update({0x08000BE8: uart_send, 0x08000998: None,
                     0x08001292: None, app_startup_done: None})
    endpoint = run(uc, struct.unpack_from("<I", image, 4)[0] & ~1, handlers)
    assert sends == [(0x08001EBA, 12)]
    outcomes = {0x08000998: "upgrade", app_startup_done: "app", 0x08001292: "no_app"}
    outcome = outcomes[endpoint]
    assert outcome == expected
    msp = uc.reg_read(UC_ARM_REG_MSP)
    vtor, = struct.unpack("<I", uc.mem_read(0xE000ED08, 4))
    if outcome == "app":
        assert msp == initial_sp and vtor == APP
    return {"gpio_reads": reads, "outcome": outcome, "stop": hex32(endpoint),
            "msp": hex32(msp), "vtor": hex32(vtor)}


def transport_checks(image):
    uc = emulated_device(image)
    headers = []

    def ready(cpu):
        pointer = cpu.reg_read(UC_ARM_REG_R1)
        size = cpu.reg_read(UC_ARM_REG_R2)
        body = cpu.mem_read(pointer, size)
        command_id, body_size = struct.unpack_from("<HH", body)
        version = body[20:36].split(b"\0", 1)[0].decode("ascii")
        headers.append((command_id, body_size, size, version))
        return_from_hook(cpu)

    run(uc, 0x08000554, {0x080004F4: ready}, 1)
    assert headers == [(0x02C0, 32, 36, "8.01.10")]
    command_id, body_size, size, version = headers[0]

    uc = emulated_device(image)
    crc_input = b"123456789"
    uc.mem_write(BUFFER, crc_input)
    run(uc, 0x08000784, {}, BUFFER, len(crc_input))
    crc = uc.reg_read(UC_ARM_REG_R0)
    assert crc == 0x906E
    return {"ready_command": f"0x{command_id:04X}", "ready_payload_bytes": body_size,
            "ready_body_bytes": size, "ready_version": version, "crc_test_vector": f"0x{crc:04X}"}


def read_gpio(uc, address):
    value, = struct.unpack("<I", uc.mem_read(address, 4))
    return {"address": hex32(address), "value": hex32(value)}


def command(image, state, body, transport=0):
    uc = emulated_device(image)
    uc.mem_write(STATE, state)
    buffer = BUFFER if transport == 0 else 0x20001DE0
    uc.mem_write(buffer, body)
    erases, writes, replies = [], [], []

    def erase(cpu):
        erases.append((cpu.reg_read(UC_ARM_REG_R0), cpu.reg_read(UC_ARM_REG_R1)))
        return_from_hook(cpu)

    def program(cpu):
        address = cpu.reg_read(UC_ARM_REG_R0)
        source = cpu.reg_read(UC_ARM_REG_R1)
        size = cpu.reg_read(UC_ARM_REG_R2)
        writes.append((address, bytes(cpu.mem_read(source, size))))
        return_from_hook(cpu)

    def respond(cpu):
        assert cpu.reg_read(UC_ARM_REG_R0) == transport
        pointer = cpu.reg_read(UC_ARM_REG_R1)
        size = cpu.reg_read(UC_ARM_REG_R2)
        replies.append(bytes(cpu.mem_read(pointer, size)))
        return_from_hook(cpu)

    handlers = {0x080007C0: erase, 0x08000844: program,
                0x080004F4: respond, 0x080009E0: return_from_hook}
    endpoint = run(uc, 0x080002F4, handlers, transport, buffer)
    assert endpoint == RETURN
    return bytes(uc.mem_read(STATE, 12)), erases, writes, replies


def upgrade(image):
    arms = {}
    state = bytes([1]) + bytes(11)
    for version in ("8.01.49", "8.02.16", "K10V7"):
        body = struct.pack("<HH16s", 0x02D8, 24, version.encode())
        admitted, erases, writes, replies = command(image, state, body)
        assert not (erases or writes or replies)
        arms[version] = bool(admitted[2])
    assert arms == {"8.01.49": True, "8.02.16": False, "K10V7": False}

    cookie = 42
    data = bytes(range(256))

    def body(index):
        return struct.pack("<HHIHHHH", 0x02C1, 272, cookie, index, 2, 256, 0) + data

    admitted, *_ = command(image, state, struct.pack("<HH16s", 0x02D8, 24, b"8.01.49"))
    progress, erases, writes, replies = command(image, admitted, body(0), 1)
    assert erases == [(address, 0) for address in range(APP, FLASH + FLASH_SIZE, 8192)]
    assert writes == [(APP, data)]
    assert struct.unpack_from("<HHIHB", replies[0]) == (0x02C2, 8, cookie, 0, 0)
    complete, later_erases, later_writes, later_replies = command(image, progress, body(1), 1)
    assert not later_erases and later_writes == [(APP + 256, data)]
    assert struct.unpack_from("<HHIHB", later_replies[0]) == (0x02C2, 8, cookie, 1, 0)
    assert complete[0] == 3

    _, erases_without_connect, writes_without_connect, rejected = command(image, state, body(0))
    assert not (erases_without_connect or writes_without_connect)
    assert struct.unpack_from("<HHIHB", rejected[0]) == (0x02C2, 8, 0, 0, 1)
    return {
        "connect_latch": arms,
        "no_connect_first_write_ack_status": rejected[0][10],
        "first_write_erase_sectors": [hex32(address) for address, _ in erases],
        "write_pages": [{"address": hex32(address), "size": len(page)}
                        for address, page in writes + later_writes],
        "accepted_write_ack_status": [replies[0][10], later_replies[0][10]],
        "completion_state": complete[0],
    }


def provisioning(image):
    test_data = bytes(range(104))
    _, erases, writes, replies = command(image, bytes(12), struct.pack("<HH", 0x02BE, 104) + test_data)
    assert erases == [(PROVISION_PAGE, 1)]
    assert writes == [(PROVISION_PAGE, test_data + bytes(152))]
    assert struct.unpack_from("<HHB", replies[0]) == (0x02BF, 4, 0)

    uc = emulated_device(image)
    uc.mem_write(PROVISION_PAGE, test_data)
    read_offsets = set()

    def track(_cpu, _access, address, size, _value, _data):
        read_offsets.update(range(address - PROVISION_PAGE, address - PROVISION_PAGE + size))

    uc.hook_add(UC_HOOK_MEM_READ, track, begin=PROVISION_PAGE, end=PROVISION_PAGE + 255)
    endpoint = run(uc, 0x08006090, {0x0800610A: None})
    assert endpoint == 0x0800610A
    assert read_offsets == set(range(104))
    sample_tail = image[PROVISION_PAGE - FLASH + 104:PROVISION_PAGE - FLASH + 256]
    return {
        "handler": "0x08000358",
        "page_address": hex32(PROVISION_PAGE),
        "payload_bytes": len(test_data),
        "program_size": len(writes[0][1]),
        "write_ack_status": replies[0][4],
        "stock_app_internal_flash_read_bytes": len(read_offsets),
        "sample_unused_page_tail_all_zero": not any(sample_tail),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("image", type=Path, help="本地 128 KiB 主 Flash 镜像")
    args = parser.parse_args()
    try:
        if args.image.stat().st_size != FLASH_SIZE:
            parser.error("输入须为已核验的 128 KiB 主 Flash 镜像")
        image = args.image.read_bytes()
    except OSError as error:
        parser.error(str(error))
    digest = hashlib.sha256(image).hexdigest()
    if digest != SAMPLE_SHA256:
        parser.error("镜像 SHA-256 与此回放样本不符")

    default = (0xF000, 0x0100, 0x2000)
    held_ptt = (0xF000, 0x0100, 0)
    report = {
        "image_sha256": digest,
        "bl_sha256": hashlib.sha256(image[:APP - FLASH]).hexdigest(),
        "bl_version": image[0x1EBA:0x1EC1].decode("ascii"),
        "boot": {
            "released": boot(image, default, "app"),
            "held_ptt": boot(image, held_ptt, "upgrade"),
            "ptt_and_matrix_column": boot(image, (0x7000, 0x0100, 0), "app"),
            "ptt_and_pa8_low": boot(image, (0xF000, 0, 0), "app"),
            "erased_app_sp": boot(image, default, "no_app", 0xFFFFFFFF),
            "ram_top_app_sp": boot(image, default, "app", 0x20004000),
        },
        "transport": transport_checks(image),
        "upgrade": upgrade(image),
        "internal_page": provisioning(image),
    }
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
