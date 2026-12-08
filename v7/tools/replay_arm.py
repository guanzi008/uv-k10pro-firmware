#!/usr/bin/env python3
"""Run the linked v7 Thumb firmware against explicit register and sample models."""

import argparse
import json
import math
from pathlib import Path
import struct
from tempfile import TemporaryDirectory

from elftools.elf.elffile import ELFFile
from PIL import Image
from unicorn import Uc, UC_ARCH_ARM, UC_MODE_MCLASS, UC_MODE_THUMB
from unicorn import UC_HOOK_BLOCK, UC_HOOK_CODE, UC_HOOK_MEM_READ, UC_HOOK_MEM_WRITE
from unicorn.arm_const import (
    UC_CPU_ARM_CORTEX_M0, UC_ARM_REG_LR, UC_ARM_REG_PC, UC_ARM_REG_R0,
    UC_ARM_REG_R1, UC_ARM_REG_R2, UC_ARM_REG_R3, UC_ARM_REG_SP, UC_ARM_REG_XPSR,
)
from spectrum_fixture import BAND_OFFSETS, BINS, START_HZ, STEP_HZ, STRONG_BIN, lcd_preview, level

APP_BASE = 0x08002000
STACK_TOP = 0x20004000
RETURN = 0x01000000
FRAME = 0x21000000
RF_GPIO = 0x50001400
USART = 0x40013800
ADC_CR2 = 0x40012408
DMA_ISR, DMA_IFCR, DMA_CMAR = 0x40020000, 0x40020004, 0x40020014
SCK, SDIO, CS = 1 << 5, 1 << 6, 1 << 9
WORD = struct.Struct("<I")


# 数字键由原面板沿用。测试同时检查 Makefile 选择和 ELF 中实际保留的实现。
FEATURE_MODES = {"BK_SPECTRUM": 1, "DOPPLER": 2, "CW": 3, "FT8": 4, "SI4732": 5}
BUILD_FEATURES = (*FEATURE_MODES, "WX", "APRS")

def nmea_sentence(payload):
    body = payload.encode("ascii")
    checksum = 0
    for value in body:
        checksum ^= value
    return b"$" + body + f"*{checksum:02X}\r\n".encode("ascii")


def check_linked_features(lab, enabled):
    expected = {
        "channels_weather": "WX" in enabled,
        "bk4829_begin_sweep": "BK_SPECTRUM" in enabled,
        "receiver_set_tle": "DOPPLER" in enabled,
        "morse": "CW" in enabled,
        "on_ft8": "FT8" in enabled,
        "aprs_position_frame": "APRS" in enabled,
        "si4732_fm_tune": "SI4732" in enabled,
        "bk1080_tune": "BK1080" in enabled,
        "si4732_fm_rssi": "SI4732" in enabled,
        "gnss_feed": bool(enabled & {"DOPPLER", "FT8", "APRS"}),
        "rx_adc_start": bool(enabled & {"CW", "FT8", "APRS"}),
    }
    for symbol, present in expected.items():
        assert (symbol in lab.symbol) == present, (symbol, present)
    assert (lab.symbol["USART1_IRQHandler"] != lab.symbol["Default_Handler"]) == expected["gnss_feed"]


class Lab:
    def __init__(self, firmware):
        self.firmware = firmware
        self.uc = uc = Uc(UC_ARCH_ARM, UC_MODE_THUMB | UC_MODE_MCLASS)
        uc.ctl_set_cpu_model(UC_CPU_ARM_CORTEX_M0)
        for base, size in ((0x08000000, 0x20000), (0x20000000, 0x4000), (FRAME, 0x1000),
                           (RETURN, 0x1000), (0x40000000, 0x30000), (0x50000000, 0x2000),
                           (0xe000e000, 0x1000)):
            uc.mem_map(base, size)
        with firmware.open("rb") as stream:
            elf = ELFFile(stream)
            assert elf["e_machine"] == "EM_ARM"
            for section in elf.iter_sections():
                if section["sh_flags"] & 2 and section["sh_type"] == "SHT_PROGBITS":
                    uc.mem_write(section["sh_addr"], section.data())
            for segment in elf.iter_segments():
                if segment["p_type"] == "PT_LOAD" and APP_BASE <= segment["p_paddr"] < 0x08020000:
                    uc.mem_write(segment["p_paddr"], segment.data())
            self.symbol = {sym.name: sym["st_value"] for sym in elf.get_section_by_name(".symtab").iter_symbols()}
        # GCC 在 LTO 后给内部数据加文件后缀。只映射仍有唯一实例的实物变量。
        for name in ("capacity", "milliseconds"):
            if name not in self.symbol:
                matches = [addr for key, addr in self.symbol.items() if key.startswith(name + ".lto_priv.")]
                if len(matches) == 1:
                    self.symbol[name] = matches[0]
        # GCC 可把范围检查留在入口，并将有效行直接送入绘字主体。观测后者可覆盖两条路径。
        for name in ("frontpanel_draw_text", "frontpanel_draw_text_at"):
            self.symbol[name] = self.symbol.get(name + ".part.0", self.symbol[name])
        assert self.symbol["_vector_start"] == APP_BASE
        assert self.symbol["_stack_top"] == STACK_TOP
        assert self.read32(APP_BASE + 4 * (16 + 27)) == self.symbol["USART1_IRQHandler"]
        self.rf_register = {0x43: 0x3028}
        self.rf_id = 0x4829
        self.rf_gpio = CS | SCK | SDIO
        self.rf_command, self.rf_bits = 0, 0
        self.rf_word = 0
        self.rf_writes = []
        self.rf_reads = []
        self.rssi_samples = []
        self.rf_level = level
        self.rssi_fault = False
        self.frequency_read_fault = False
        self.nor_calibration = BAND_OFFSETS
        self.nor_reads = []
        self.audio_bank = 0
        self.counts_by_block = {}
        self.instructions = 0
        self.write32(self.symbol["core_hz"], 48000000)
        self.write32(self.symbol["capacity"], 0x400000)
        uc.mem_write(self.symbol["clock_known"], b"\x01")
        uc.hook_add(UC_HOOK_MEM_WRITE, self.on_gpio, begin=RF_GPIO + 0x18, end=RF_GPIO + 0x28)
        uc.hook_add(UC_HOOK_MEM_READ, self.rf_serial_in, begin=RF_GPIO + 0x10, end=RF_GPIO + 0x10)
        uc.hook_add(UC_HOOK_MEM_READ, self.adc_calibration, begin=ADC_CR2, end=ADC_CR2)
        uc.hook_add(UC_HOOK_MEM_WRITE, self.dma_ack, begin=DMA_IFCR, end=DMA_IFCR)
        delay = self.symbol["hal_delay_us"] & ~1
        uc.hook_add(UC_HOOK_CODE, self.skip_delay, begin=delay, end=delay)
        nor = self.symbol["spi_nor_read"] & ~1
        uc.hook_add(UC_HOOK_CODE, self.read_nor, begin=nor, end=nor)
        if "mode" not in self.symbol and "receiver_current" in self.symbol:
            reads = set()
            hook = uc.hook_add(UC_HOOK_MEM_READ, lambda _, __, addr, *rest: reads.add(addr),
                               begin=0x20000000, end=STACK_TOP - 1)
            try:
                self.call("receiver_current")
            finally:
                uc.hook_del(hook)
            if reads:
                assert len(reads) == 1, reads
                self.symbol["mode"] = reads.pop()

    def read32(self, address):
        return WORD.unpack(self.uc.mem_read(address, 4))[0]

    def write32(self, address, value):
        self.uc.mem_write(address, WORD.pack(value))

    @property
    def freq(self):
        return 10 * ((self.rf_register.get(0x39, 0) << 16) | self.rf_register.get(0x38, 0))

    @property
    def version(self):
        tag = bytes(self.uc.mem_read(self.symbol['k10_firmware_version'],16))
        return tag[:tag.index(0)].decode('ascii')

    def on_gpio(self, _uc, _access, address, _size, value, _user):
        old = self.rf_gpio
        self.rf_gpio = old | value if address == RF_GPIO + 0x18 else old & ~value
        if (old & CS) and not (self.rf_gpio & CS):
            self.rf_command, self.rf_bits, self.rf_word = 0, 0, 0
        if not (old & CS) and self.rf_gpio & CS:
            assert self.rf_bits == 24
            if self.rf_command < 0x80:
                self.rf_writes.append((self.rf_command, self.rf_word))
                self.rf_register[self.rf_command] = self.rf_word
            else:
                reg = self.rf_command & 0x7f
                self.rf_reads.append(reg)
                if reg == 0x67:
                    self.rssi_samples.append(self.freq)
            return
        if not (self.rf_gpio & CS) and not (old & SCK) and self.rf_gpio & SCK:
            if self.rf_bits < 8:
                self.rf_command = (self.rf_command << 1) | bool(self.rf_gpio & SDIO)
            elif self.rf_command < 0x80:
                self.rf_word = (self.rf_word << 1) | bool(self.rf_gpio & SDIO)
            self.rf_bits += 1

    def rf_serial_in(self, _uc, _access, address, _size, _value, _user):
        assert self.rf_command & 0x80 and 9 <= self.rf_bits <= 24
        reg = self.rf_command & 0x7f
        source = self.rf_id if reg == 0 else self.rf_register.get(reg, 0)
        if reg == 0x67:
            index = (self.freq - START_HZ) // STEP_HZ
            source = 0xffff if self.rssi_fault else 2 * self.rf_level(index, len(self.rssi_samples) // BINS)
        elif reg == 0x38 and self.frequency_read_fault:
            source ^= 1
        self.write32(address, SDIO if (source >> (24 - self.rf_bits)) & 1 else 0)

    def adc_calibration(self, _uc, _access, address, _size, _value, _user):
        self.write32(address, self.read32(address) & ~(1 << 2))

    def dma_ack(self, _uc, _access, _address, _size, value, _user):
        self.write32(DMA_ISR, 0 if value & 1 else (self.read32(DMA_ISR) & ~value))

    def skip_delay(self, uc, _addr, _size, _user):
        uc.reg_write(UC_ARM_REG_PC, uc.reg_read(UC_ARM_REG_LR))

    def read_nor(self, uc, _addr, _size, _user):
        address, destination, length = (uc.reg_read(reg) for reg in
                                        (UC_ARM_REG_R0, UC_ARM_REG_R1, UC_ARM_REG_R2))
        if 0x56300 <= address < 0x56540 and length == 6:
            uc.reg_write(UC_ARM_REG_R0, 0)  # 无字库模型覆盖内置 ASCII 回退。
            self.skip_delay(uc, 0, 0, None)
            return
        assert (address, length) == (0x20010, 146)
        self.nor_reads.append((address, length))
        data = bytearray(length)
        for i, offset in enumerate(self.nor_calibration):
            struct.pack_into("<H", data, i * 24, offset)
        uc.mem_write(destination, bytes(data))
        uc.reg_write(UC_ARM_REG_R0, 1)
        self.skip_delay(uc, 0, 0, None)

    def call(self, name, *args, limit=200000000, stack_top=STACK_TOP):
        uc = self.uc
        if name in ("receiver_poll", "receiver_start", "panel_key", "panel_poll", "panel_draw"):
            self.write32(self.symbol["milliseconds"], args[-1])
        for register, value in zip((UC_ARM_REG_R0, UC_ARM_REG_R1, UC_ARM_REG_R2, UC_ARM_REG_R3), args):
            uc.reg_write(register, value)
        uc.reg_write(UC_ARM_REG_SP, stack_top)
        uc.reg_write(UC_ARM_REG_LR, RETURN | 1)
        uc.reg_write(UC_ARM_REG_XPSR, 1 << 24)
        uc.emu_start(self.symbol[name] | 1, RETURN, timeout=15000000, count=limit)
        if uc.reg_read(UC_ARM_REG_PC) != RETURN:
            raise RuntimeError(f"{name} did not return, PC=0x{uc.reg_read(UC_ARM_REG_PC):08x}")
        return uc.reg_read(UC_ARM_REG_R0)

    def key(self, key, now):
        self.write32(self.symbol["milliseconds"], now)
        self.call("receiver_key", key)

    def snapshot_position(self, now, destination, *, paused=False):
        call = self.call_paused if paused else self.call
        if "gnss_snapshot" in self.symbol:
            return call("gnss_snapshot", self.symbol["gnss"], now, destination)
        # 已实测的 GCC 14 特化版固定了第一个参数，即机身接收器的 GNSS 实例。
        return call("gnss_snapshot.constprop.0", now, destination)

    def paint_stack(self):
        low = self.symbol["_ram_used_end"]
        self.pattern = (b"\x71\xe5\xca\x93" * 4096)[:STACK_TOP - low]
        self.uc.mem_write(low, self.pattern)

    def count_block(self, uc, address, size, _user):
        key = (address, size)
        count = self.counts_by_block.get(key)
        if count is None:
            code = uc.mem_read(address, size)
            offset = 0
            count = 0
            while offset < size:
                # Thumb encodings whose first halfword has prefix 11101 to
                # 11111 are 32 bits, including the BL used by ARMv6S-M.
                offset += 4 if code[offset + 1] >= 0xe8 else 2
                count += 1
            self.counts_by_block[key] = count
        self.instructions += count

    def stack_watermark(self):
        low = self.symbol["_ram_used_end"]
        current = bytes(self.uc.mem_read(low, STACK_TOP - low))
        assert current[:self.symbol["_stack_bottom"] - low] == self.pattern[:self.symbol["_stack_bottom"] - low]
        first_write = next((i for i, byte in enumerate(current) if byte != self.pattern[i]), len(current))
        return len(current) - first_write

    def nmea(self, text, now):
        for value in nmea_sentence(text):
            self.write32(USART, 0x20)
            self.write32(USART + 4, value)
            self.call("USART1_IRQHandler")
        self.call("receiver_poll", now)

    def pcm(self, data, now):
        assert len(data) == 96
        address = self.read32(DMA_CMAR) + 192 * self.audio_bank
        assert 0x20000000 <= address < self.symbol["_stack_limit"]
        self.uc.mem_write(address, struct.pack("<96H", *(max(0, min(4095, 2048 + v // 16)) for v in data)))
        self.write32(DMA_ISR, 2 if self.audio_bank else 4)
        self.audio_bank ^= 1
        self.call("receiver_poll", now)

    def frame(self, now):
        assert self.call("receiver_draw", FRAME, now) == 1
        return bytes(self.uc.mem_read(FRAME, 1024))

    def draw(self, now, output):
        buffer = self.frame(now)
        pixels = [255 if buffer[y // 8 * 128 + x] & (1 << (y % 8)) else 0
                  for y in range(64) for x in range(128)]
        image = Image.new("L", (128, 64))
        image.putdata(pixels)
        image.resize((512, 256), Image.Resampling.NEAREST).save(output)


def tle_line(without_checksum):
    checksum = sum(int(c) if c.isdigit() else int(c == "-") for c in without_checksum) % 10
    assert len(without_checksum) == 68
    return without_checksum.encode("ascii") + str(checksum).encode("ascii") + b"\0"


def check_spectrum(lab, out):
    command = "receiver_start"
    lab.rf_id = 0xffff
    assert lab.call(command, 1, START_HZ, STEP_HZ, 0) == 2
    assert not lab.rf_writes
    lab.rf_id = 0x4829
    assert lab.call(command, 1, START_HZ, STEP_HZ, 0) == 0
    assert len(lab.nor_reads) == 1
    assert lab.uc.mem_read(lab.symbol["spectrum_dbm"], 1) == b"\x01"
    assert lab.rf_register[0x43] == 0x4048
    assert lab.call(command, 1, START_HZ + 1, STEP_HZ, 0) == 1
    assert lab.call("receiver_refresh_needed") == 1
    assert lab.call("receiver_refresh_needed") == 0
    start_writes = len(lab.rf_writes)
    start_reads = len(lab.rf_reads)
    first_ms = 6 * BINS
    for ms in range(first_ms + 1):
        lab.call("receiver_poll", ms)
    assert lab.rssi_samples == [START_HZ + i * STEP_HZ for i in range(BINS)]
    assert lab.freq == START_HZ
    assert len(lab.rf_writes) - start_writes == 4 * BINS + 5
    assert len(lab.rf_reads) - start_reads == BINS + 2
    assert lab.call("receiver_refresh_needed") == 1
    bars = lab.frame(first_ms)
    lcd_preview(bars).save(out / "lcd-spectrum-bars.png")
    lab.key(0, first_ms)
    assert lab.call("receiver_refresh_needed") and lab.frame(first_ms) != bars
    lab.uc.ctl_remove_cache(APP_BASE, 0x08020000)
    lab.instructions = 0
    hook = lab.uc.hook_add(UC_HOOK_BLOCK, lab.count_block, begin=APP_BASE, end=0x0801ffff)
    first = lab.frame(first_ms)
    lab.uc.hook_del(hook)
    screen_instructions = lab.instructions
    assert first[6 * 128 + STRONG_BIN] & 0x80
    frames = [lcd_preview(first)]
    frames[0].save(out / "lcd-spectrum.png")
    ms = first_ms + 1
    for sweep in range(1, 7):
        for _ in range(first_ms // 2):
            lab.call("receiver_poll", ms)
            ms += 1
        assert lab.frame(ms) == first  # no partially drawn next sweep
        assert lab.call("receiver_refresh_needed") == 0
        deadline = ms + first_ms
        while len(lab.rssi_samples) < (sweep + 1) * BINS and ms < deadline:
            lab.call("receiver_poll", ms)
            ms += 1
        assert len(lab.rssi_samples) == (sweep + 1) * BINS
        assert lab.call("receiver_refresh_needed") == 1
        first = lab.frame(ms)
        frames.append(lcd_preview(first))
    frames[0].save(out / "lcd-spectrum.gif", save_all=True, append_images=frames[1:],
                   duration=first_ms, loop=0)

    # Pause during a new sweep and restore both the frequency and filter.
    lab.call("receiver_poll", ms)
    lab.key(17, ms + 1)
    assert lab.freq == START_HZ and lab.rf_register[0x43] == 0x3028
    held = lab.frame(ms + 1)
    lab.key(12, ms + 2)
    assert lab.freq == START_HZ and lab.frame(ms + 2) != held
    lab.key(17, ms + 3)
    assert lab.rf_register[0x43] == 0x4048
    assert lab.call("receiver_refresh_period") == 100
    lab.key(12, ms + 4)
    lab.call("receiver_poll", ms + 5)
    assert lab.freq == START_HZ + BINS // 2 * STEP_HZ
    lab.rssi_fault = True
    lab.call("receiver_poll", ms + 11)
    assert lab.freq == START_HZ
    lab.rssi_fault = False
    assert lab.call("receiver_stop") == 1
    assert lab.rf_register[0x43] == 0x3028
    assert lab.rf_register[0x30] == 0
    assert lab.call("receiver_refresh_period") == 250
    lab.nor_calibration = (0xffff,) * len(lab.nor_calibration)
    assert lab.call(command, 1, START_HZ, STEP_HZ, ms + 13) == 0
    assert lab.uc.mem_read(lab.symbol["spectrum_dbm"], 1) == b"\x00"
    assert lab.call("receiver_stop") == 1
    assert lab.call("bk4829_tune_rx_hz", 173999900) == 1
    start_writes, start_reads = len(lab.rf_writes), len(lab.rf_reads)
    if "bk4829_sweep_rx_hz" in lab.symbol:
        assert lab.call("bk4829_sweep_rx_hz", 174000000) == 1
    else:
        assert lab.call("sweep_bk", 0, 174000000) == 1
    assert lab.freq == 174000000 and lab.rf_register[0x33] & 4
    assert len(lab.rf_writes) - start_writes == 5 and len(lab.rf_reads) - start_reads == 2
    lab.call("bk4829_rx_off")
    # 分别在尚未扫点、已开始扫点时制造频率读回错误，验证平移失败仍能
    # 恢复原滤波器，并可用 MENU 继续扫描、正常退出。
    for started in (False, True):
        lab.rf_register[0x43] = 0x345c
        assert lab.call(command, 1, START_HZ, STEP_HZ, 0) == 0
        if started:
            lab.call("receiver_poll", 1)
        lab.frequency_read_fault = True
        lab.key(12, 2)
        assert lab.call("receiver_active") == 1 and lab.rf_register[0x43] == 0x345c
        lab.frequency_read_fault = False
        lab.key(17, 3)
        assert lab.rf_register[0x43] == 0x4048
        assert lab.call("receiver_stop") == 1 and lab.rf_register[0x43] == 0x345c
    return {
        "bins": BINS,
        "sweep_start_hz": START_HZ,
        "sweep_end_hz": START_HZ + (BINS - 1) * STEP_HZ,
        "initial_peak_hz": START_HZ + STRONG_BIN * STEP_HZ,
        "initial_peak_model_dbm": level(STRONG_BIN) - BAND_OFFSETS[2],
        "same_band_tune_transactions": 4,
        "verified_restore_transactions": 7,
        "first_complete_sweep_model_ms": first_ms,
        "spectrum_screen_thumb_instructions": screen_instructions,
        "animated_sweeps": len(frames),
        "hold_cursor_pan_bus_error_and_nor_fallback": "passed",
        "pan_frequency_readback_fault_recovery_cases": 2,
    }


def check_doppler(lab, out):
    tle = (tle_line("1 06251U 62025E   06176.82412014  .00008885  00000-0  12808-3 0  398") +
           tle_line("2 06251  58.0579  54.0425 0030035 139.1568 221.1854 15.56387291  677"))
    lab.uc.mem_write(FRAME + 0x400, tle)
    assert lab.call("receiver_set_tle", FRAME + 0x400, FRAME + 0x446) == 1
    assert lab.call("receiver_start", 2, 435000000, 0, 500) == 0
    assert lab.read32(USART + 8) == 5000
    assert lab.read32(USART + 0xc) & 8 == 0
    assert lab.rf_register[0x33] & 1
    lab.nmea("GNRMC,194644.00,A,0000.000,N,15000.000,W,0,0,250606,,,A", 1500)
    # 传播结束归还主循环；下一轮提交同一定位快照的观测。
    lab.call("receiver_poll", 1501)
    corrected = lab.freq
    assert 434990000 < corrected < 435010000 and corrected != 435000000
    lab.draw(1500, out / "lcd-doppler.png")
    lab.call("receiver_poll", 5500)
    assert lab.freq == 435000000
    assert lab.call("receiver_stop") == 1
    assert lab.rf_register[0x33] & 1 == 0

    return corrected


def check_cw(lab, out):
    assert lab.call("receiver_start", 3, 28059350, (20 << 16) | 650, 6000) == 0
    assert lab.freq == 28059350
    assert lab.read32(0x4001402c) == 5999 and lab.read32(0x40012438) == 9
    keyed = []
    for ms, active in ((60, True), (60, False), (60, True), (60, False), (60, True), (180, False),
                       (180, True), (60, False), (180, True), (60, False), (180, True), (180, False),
                       (60, True), (60, False), (60, True), (60, False), (60, True), (300, False)):
        for i in range(len(keyed), len(keyed) + ms * 8):
            keyed.append(int(10000 * math.sin(2 * math.pi * 650 * i / 8000)) if active else 0)
    lab.audio_bank = 0
    for i in range(0, len(keyed) - 95, 96):
        lab.pcm(keyed[i:i + 96], 6000 + i // 8 + 12)
    # 从真正绘制的 LCD 文本取回译文，允许不同解码工具共用 SRAM。
    lines = []
    def text_row(uc, _addr, _size, _ctx):
        if uc.reg_read(UC_ARM_REG_R1) == 3:
            lines.append(bytes(uc.mem_read(uc.reg_read(UC_ARM_REG_R2), 22)).split(b'\0')[0])
    address = lab.symbol['frontpanel_draw_text'] & ~1
    handle = lab.uc.hook_add(UC_HOOK_CODE, text_row, begin=address, end=address)
    lab.frame(9000)
    lab.uc.hook_del(handle)
    assert lines == [b'SOS'], lines
    lab.draw(7850, out / "lcd-cw.png")
    lab.write32(DMA_ISR, 6)  # Late consumer: both halves completed.
    lab.call("receiver_poll", 7900)
    assert lab.read32(0x40014000) == 0
    assert lab.call("receiver_stop") == 1
    assert lab.rf_register[0x30] == 0

    return "SOS"


def check_ft8(lab, pcm_path, out):
    assert lab.call("receiver_start", 4, 28074000, 192, 8000) == 0
    lab.nmea("GPRMC,123530.00,A,4807.038,N,01131.000,E,0,0,291124,,,A", 9000)
    assert lab.read32(0x40014000) == 1
    lab.audio_bank = 0
    sample_bytes = pcm_path.read_bytes()
    assert len(sample_bytes) % 192 == 0
    lab.paint_stack()
    audio_instructions = decode_instructions = 0
    blocks = len(sample_bytes) // 192
    for i, samples in enumerate(struct.iter_unpack("<96h", sample_bytes)):
        count = i in (100, blocks - 1)
        if count:
            lab.instructions = 0
            lab.uc.ctl_remove_cache(APP_BASE, 0x08020000)
            hook = lab.uc.hook_add(UC_HOOK_BLOCK, lab.count_block, begin=APP_BASE, end=0x0801ffff)
        lab.pcm(samples, 9000 + (i + 1) * 12)
        if count:
            lab.uc.hook_del(hook)
            if i == 100:
                audio_instructions = lab.instructions
            else:
                decode_instructions = lab.instructions
    stack = lab.stack_watermark()
    assert stack <= lab.symbol["_stack_size"]
    assert lab.read32(lab.symbol["ft8_count"]) == 1
    message = bytes(lab.uc.mem_read(lab.symbol["ft8_text"], 35)).split(b"\0")[0].decode()
    assert message == "GJ0KYZ RK9AX MO05"
    lab.draw(23200, out / "lcd-ft8.png")
    assert lab.call("receiver_stop") == 1

    return {
        "ft8_stack_watermark_bytes": stack,
        "ft8_capture_block_instructions_96_samples": audio_instructions,
        "ft8_final_block_and_slot_decode_instructions": decode_instructions,
        "ft8_public_recording": message,
    }


def check_ft8_three_signals(lab):
    # 三条可解码报文间隔 50 Hz，和项目录音测试使用同一个 24 格音频窗。
    tones = {
        "CQ K1ABC FN42": "3140652000000001005476704606021533433140652736011047517007334745455133543140652",
        "CQ W9XYZ EN51": "3140652000000001004061147005121422373140652666760013445604654455356636073140652",
        "CQ G4ABC IO91": "3140652000000001005515065407405426473140652244566723314412752100410200763140652",
    }
    signal = [0] * 113280
    for i, symbols in enumerate(tones.values()):
        sample = 6400
        phase = 0.0
        for tone in symbols:
            delta = math.tau * (1203.125 + 50 * i + 6.25 * int(tone)) / 8000
            for j in range(sample, sample + 1280):
                phase += delta
                signal[j] += round(5500 * math.sin(phase))
            sample += 1280
    assert lab.call('receiver_start', 4, 28074000, 192, 24000) == 0
    lab.nmea('GPRMC,123545.00,A,4807.038,N,01131.000,E,0,0,291124,,,A', 25000)
    lab.audio_bank = 0
    decoded = []
    entry = lab.symbol['on_ft8'] & ~1

    def observe(uc, *_):
        text = uc.mem_read(uc.reg_read(UC_ARM_REG_R1) + 12, 35).split(b'\0', 1)[0]
        decoded.append(text.decode('ascii'))

    hook = lab.uc.hook_add(UC_HOOK_CODE, observe, begin=entry, end=entry)
    try:
        for start in range(0, len(signal), 96):
            lab.pcm(signal[start:start + 96], 25000 + 12 * (start // 96 + 1))
    finally:
        lab.uc.hook_del(hook)
    assert len(decoded) == 3 and set(decoded) == set(tones), decoded
    shown = lab.read32(lab.symbol['ft8_count'])
    assert shown == 2, (shown, decoded)
    text = lab.uc.mem_read(lab.symbol['ft8_text'], 70)
    visible = [text[i:i + 35].split(b'\0', 1)[0].decode('ascii') for i in (0, 35)]
    assert visible == decoded[:shown]
    lab.frame(39300)
    assert lab.call('receiver_stop') == 1
    return {"decoded": decoded, "visible": visible}


def check_ft8_deferred_key(firmware, pcm_path):
    from thumb_timing import Timing, compile_counter

    lab = Lab(firmware)
    now = 8000
    assert lab.call("receiver_start", 4, 28074000, 192, now) == 0
    lab.nmea("GPRMC,123530.00,A,4807.038,N,01131.000,E,0,0,291124,,,A", now + 1000)
    lab.write32(lab.symbol["keypad_ready"], 1)
    lab.write32(lab.symbol["keypad_at"], now + 990)
    keypad_calls = []
    service_entry = lab.symbol["ft8_service"] & ~1
    keypad_entry = lab.symbol["keypad_poll"] & ~1
    # With Doppler disabled, GCC can keep the same GNSS instance under
    # its LTO-private name. Check the actual SRAM object in either build.
    instances = [value for name, value in lab.symbol.items()
                 if name == "gnss" or name.startswith("gnss.lto_priv.")]
    assert len(instances) == 1, instances
    gnss, = instances
    sample_bytes = pcm_path.read_bytes()
    blocks = len(sample_bytes) // 192
    queued_fix_utc = []
    with TemporaryDirectory(prefix="uvk10pro-ft8-key-") as temporary:
        library = compile_counter(temporary)
        timing = None
        marker_hook = key_hook = None
        def keypad_press(uc, _address, _size, _context):
            keypad_calls.append(timing.cycles)
            destination = uc.reg_read(UC_ARM_REG_R1)
            if len(keypad_calls) == 120:
                state = bytes((0xff, 0xff, 0xff, 4, 1, 1))
            else:
                state = bytes((0xff, 0xff, 0xff, 0, 0, 0))
            uc.mem_write(destination, state)
            uc.reg_write(UC_ARM_REG_R0, 1)
            uc.reg_write(UC_ARM_REG_PC, uc.reg_read(UC_ARM_REG_LR))
            lab.write32(lab.symbol["milliseconds"], lab.read32(lab.symbol["milliseconds"]) + 10)

        def mark_service_delay(_uc, address, _size, _context):
            if address == service_entry and not queued_fix_utc:
                timing.reset()
                before = bytes(_uc.mem_read(gnss, 32))
                queued_fix_utc.append(struct.unpack_from("<d", before, 24)[0])
                sentence = nmea_sentence(
                    "GNRMC,123531.00,A,4807.038,N,01131.000,E,0,0,291124,,,A")
                queue = lab.symbol["queue"]
                rd = _uc.mem_read(lab.symbol["gnss_rd"], 1)[0]
                wr = _uc.mem_read(lab.symbol["gnss_wr"], 1)[0]
                assert rd == wr
                for offset, value in enumerate(sentence):
                    _uc.mem_write(queue + ((wr + offset) & 0xff), bytes((value,)))
                _uc.mem_write(lab.symbol["gnss_wr"], bytes(((wr + len(sentence)) & 0xff,)))

        for i, samples in enumerate(struct.iter_unpack("<96h", sample_bytes)):
            if i + 1 == blocks:
                timing = Timing(lab, library)
                marker_hook = lab.uc.hook_add(UC_HOOK_CODE, mark_service_delay)
                key_hook = lab.uc.hook_add(UC_HOOK_CODE, keypad_press,
                                           begin=keypad_entry, end=keypad_entry)
            lab.pcm(samples, now + 1000 + (i + 1) * 12)
        lab.uc.hook_del(key_hook)
        lab.uc.hook_del(marker_hook)
    assert len(keypad_calls) == 120
    intervals = [keypad_calls[0]] + [later - earlier for earlier, later in zip(keypad_calls, keypad_calls[1:])]
    maximum_interval = max(intervals)
    assert maximum_interval > 0, intervals
    assert lab.read32(lab.symbol["ft8_count"]) == 0
    assert lab.call("receiver_current") == 4
    after = bytes(lab.uc.mem_read(gnss, 32))
    processed_fix_utc = struct.unpack_from("<d", after, 24)[0]
    assert processed_fix_utc > queued_fix_utc[0]

    destination = FRAME + 0x700
    assert lab.call("panel_take_deferred_key", destination) == 1
    key_state = bytes(lab.uc.mem_read(destination, 6))
    assert key_state == bytes((0xff, 0xff, 0xff, 4, 1, 1)), key_state
    end_ms = now + 1000 + blocks * 12
    lab.write32(lab.symbol["milliseconds"], end_ms)
    lab.call("panel_ptt_input", 1, 4, end_ms)
    assert lab.call("receiver_current") == 0
    assert all(value in (0, 0xbff1) for register, value in lab.rf_writes if register == 0x30)
    return {"sync_search_service_points": len(keypad_calls),
            "maximum_row_cycles_lower_bound": maximum_interval,
            "keypad_scan_period_ms": 10,
            "queued_rmc_processed_during_decode": True,
            "deferred_key": "PTT", "decode_aborted": True,
            "new_transmission_started": False, "radio_pa_opened": False}


def run(lab, pcm_path, out, enabled, keypad):
    check_linked_features(lab, enabled)
    report = {
        "enabled": sorted(enabled),
        "cpu": "ARMv6S-M Thumb (Unicorn Cortex-M0 instruction model)",
        "flash_bytes": lab.symbol["_flash_image_end"] - APP_BASE,
        "static_ram_including_fault_stack_bytes": lab.symbol["_ram_used_end"] - 0x20000000,
        "reserved_main_stack_bytes": lab.symbol["_stack_size"],
        "unallocated_ram_bytes": lab.symbol["_stack_bottom"] - lab.symbol["_ram_used_end"],
        "physical_capture": False,
    }
    if "BK_SPECTRUM" in enabled:
        report["spectrum"] = check_spectrum(lab, out)
    if "DOPPLER" in enabled:
        report["doppler_corrected_frequency_hz"] = check_doppler(lab, out)
    if "CW" in enabled:
        report["cw"] = check_cw(lab, out)
    if "FT8" in enabled:
        report.update(check_ft8(lab, pcm_path, out))
        report["ft8_three_signals"] = check_ft8_three_signals(lab)
        if keypad:
            report["ft8_deferred_key"] = check_ft8_deferred_key(lab.firmware, pcm_path)
    assert all(v in (0, 0xbff1) for reg, v in lab.rf_writes if reg == 0x30)
    assert all(v == 0x22 for reg, v in lab.rf_writes if reg == 0x36)
    assert all(not (v & (1 << 5)) for reg, v in lab.rf_writes if reg == 0x33)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("elf", type=Path)
    parser.add_argument("--records", type=Path, required=True)
    parser.add_argument("--features", nargs="*", choices=(*BUILD_FEATURES, "BK1080"), default=BUILD_FEATURES)
    parser.add_argument("--keypad", choices=("0", "1"), default="1")
    args = parser.parse_args()
    args.records.mkdir(parents=True, exist_ok=True)
    pcm_path = Path(__file__).resolve().parents[1] / "tests/ft8-1234-8k.pcm"
    report = run(Lab(args.elf), pcm_path, args.records, set(args.features), args.keypad == "1")
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
