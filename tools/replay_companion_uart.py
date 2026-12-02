#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Replay the English 8.02.16 companion exchange through stock USART3 code."""

import argparse
import json
from pathlib import Path
import struct

from unicorn import UC_HOOK_MEM_WRITE

from emulate_programming import ACCEPTED_FLAG, REQUEST_BUFFER, RINGS, _new
from fwtool import unpack_firmware
from programming_protocol import Message, decode_frame, encode_frame

TRANSPORT = 2
RING, CAPACITY = RINGS[TRANSPORT]
UART = 0x40004800
DMA6 = 0x4002006c
REMAP = 0x4001000c
GPIOB = 0x50000400
STATE = 0x20000162
RADIO_NAME = b"Fixture radio".ljust(16, b"\0")
MODULE_VERSION = b"Fixture module".ljust(16, b"\0")
MODULE_FIELD = bytes(range(6))


def verify(raw):
    machine = _new(raw)
    machine.uc.mem_map(0x40000000, 0x30000)
    machine.uc.mem_map(0x50000000, 0x2000)
    machine.uc.mem_map(0xe000e000, 0x2000)
    clock_rates = struct.pack("<III", 48000000, 48000000, 48000000)
    machine.hook_function(0x0801b1a0, lambda m: m.write(m.reg(0), clock_rates),
                          name="supply_48mhz_clock_tree")
    rf_gpio_writes = []
    machine.hook_function(0x08018944, lambda m: rf_gpio_writes.append((m.reg(0), m.reg(1))),
                          name="capture_bk4829_register_write")
    machine.call(0x0801a994, (115200,))
    assert machine.u32(UART + 8) == 417
    assert machine.u32(UART + 12) == 0x200c and machine.u32(UART + 16) == 0
    assert machine.u32(UART + 20) == 0x40
    assert tuple(machine.u32(DMA6 + offset) for offset in (0, 4, 8, 12)) == (
        0xa1, CAPACITY, UART + 4, RING,
    )
    assert (machine.u32(REMAP) >> 8) & 0x3f == 11
    assert (machine.u32(GPIOB + 0x24) >> 12) & 0xf == 4

    machine.write(0x20000050, struct.pack("<H", 0x8101))  # Unrelated BK GPIO bits.
    machine.call(0x08005610, (1,))
    assert machine.read(STATE, 1) == b"\1"
    assert (machine.u32(GPIOB) >> 20) & 0xf == 0xa
    assert (machine.u32(GPIOB + 0x24) >> 8) & 0xff == 0x44
    assert rf_gpio_writes == [(0x33, 0x8103)]
    machine.put_u32(UART, 0x40)  # TX complete; serial timing is outside the model.
    machine.write(0x200024f8, RADIO_NAME)
    wire = bytearray()
    machine.uc.hook_add(UC_HOOK_MEM_WRITE, lambda _uc, _access, _addr, _size, value, _ctx: wire.append(value & 0xff),
                        begin=UART + 4, end=UART + 4)
    tail = 191  # First fixture crosses the circular buffer boundary.
    wraps = 0

    def receive(command, payload=b"", *, corrupt=False):
        nonlocal tail, wraps
        request = bytearray(encode_frame(Message(command, payload).encode(), transport=TRANSPORT))
        if corrupt:
            request[-4] ^= 1
        for i, value in enumerate(request):
            machine.write(RING + (tail + i) % CAPACITY, bytes([value]))
        wraps += int(tail + len(request) >= CAPACITY)
        head = (tail + len(request)) % CAPACITY
        machine.put_u32(DMA6 + 4, CAPACITY - head)
        assert machine.call(0x0801a97c).r0 == head
        machine.write(ACCEPTED_FLAG, b"\0")
        result = machine.call(0x0800e758, (RING, CAPACITY, tail, head),
                              stack_args=(REQUEST_BUFFER, ACCEPTED_FLAG, TRANSPORT))
        tail = result.r0
        assert tail == head
        accepted = machine.read(ACCEPTED_FLAG, 1) == b"\1"
        assert accepted == (not corrupt)
        wire.clear()
        if accepted:
            machine.call(0x08003468, (TRANSPORT,))
        return bytes(wire)

    response = receive(0x320, MODULE_VERSION + MODULE_FIELD + b"\0\0")
    reply = decode_frame(response, direction="response", transport=TRANSPORT)
    assert reply.crc_verified and reply.message.command == 0x321
    assert reply.message.payload == RADIO_NAME + bytes(4)
    assert machine.read(0x20003060, 16) == MODULE_VERSION
    assert machine.read(0x200002d0, 6) == MODULE_FIELD
    states = [machine.read(STATE, 1)[0]]
    for command, payload, expected in ((0x322, b"", 2), (0x323, b"\1\0\0\0", 3),
                                       (0x323, bytes(4), 2)):
        assert not receive(command, payload)
        states.append(machine.read(STATE, 1)[0])
        assert states[-1] == expected
    assert not receive(0x323, b"\1\0\0\0", corrupt=True)
    assert machine.read(STATE, 1) == b"\2"
    machine.call(0x08005610, (0,))
    assert machine.read(STATE, 1) == b"\0"
    assert (machine.u32(GPIOB) >> 20) & 0xf == 8
    assert rf_gpio_writes == [(0x33, 0x8103), (0x33, 0x8101)]
    return {
        "raw_sha256": machine.sample_sha256,
        "usart": 3,
        "pins": {"TX": "PB10 AF4", "RX": "PB11 AF4"},
        "baud_brr_48mhz": machine.u32(UART + 8),
        "dma": {"controller": 1, "channel": 6, "request": 11, "circular_bytes": CAPACITY,
                "buffer": f"0x{RING:08x}", "wraps": wraps},
        "module_state_sequence": states + [0],
        "module_version_and_six_byte_field_copied": True,
        "name_response_command": f"0x{reply.message.command:04x}",
        "name_response_payload_bytes": len(reply.message.payload),
        "name_response_crc": "CRC-16/X25",
        "invalid_crc_state_unchanged": True,
        "bk4829_register_0x33_enabled_bit_mask": rf_gpio_writes[0][1] ^ rf_gpio_writes[1][1],
        "board_wiring_measured": False,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stock", type=Path, help="original English 8.02.16 update container")
    args = parser.parse_args()
    raw = unpack_firmware(args.stock.read_bytes()).raw
    print(json.dumps(verify(raw), indent=2))


if __name__ == "__main__":
    main()
