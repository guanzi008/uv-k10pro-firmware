#!/usr/bin/env python3
"""回放已链接固件的 PB7 消抖、锁存和前台复位。"""

import argparse
import json
from pathlib import Path

from unicorn import UC_HOOK_MEM_WRITE
from unicorn.arm_const import UC_ARM_REG_PC, UC_ARM_REG_SP

from replay_panel import APP_BASE, BUILD_FEATURES, PanelModel

GPIOB = 0x50000400
PB7 = 1 << 7
AIRCR = 0xE000ED0C


class PowerCycle(PanelModel):
    def __init__(self, elf, features):
        super().__init__(elf, blank=True, enabled=features)
        self.keys = {}
        self.reset_requests = []
        self.idled = False
        self.uc.hook_add(UC_HOOK_MEM_WRITE, self.system_reset, begin=AIRCR, end=AIRCR)

    def idle(self):
        self.idled = True
        self.uc.emu_stop()
        return 0

    def system_reset(self, uc, _access, _address, _size, value, _context):
        assert value == 0x05FA0004
        self.reset_requests.append(value)
        uc.emu_stop()

    def foreground(self, entry):
        self.idled = False
        self.uc.emu_start(entry | 1, 0, timeout=10000000, count=20000000)
        assert self.idled or self.reset_requests

    def sample(self, levels):
        context = self.uc.context_save()
        sp = self.uc.reg_read(UC_ARM_REG_SP)
        try:
            for high in levels:
                self.write32(GPIOB + 0x10, PB7 if high else 0)
                self.call('SysTick_Handler', stack_top=sp)
            return bool(self.call('hal_power_off_pending', stack_top=sp))
        finally:
            self.uc.context_restore(context)


def check(elf, features, transmitting):
    lab = PowerCycle(elf, features)
    lab.foreground(lab.read32(APP_BASE + 4))
    assert lab.read32(GPIOB) & (3 << 14) == 0
    assert lab.read32(GPIOB + 0x0C) & (3 << 14) == 2 << 14
    assert not lab.sample([0] * 8)
    assert not lab.sample([1] + [0] * 6 + [1])
    lab.foreground(lab.uc.reg_read(UC_ARM_REG_PC))
    assert lab.idled and not lab.reset_requests
    assert lab.sample([0] * 7 + [1])
    assert not lab.reset_requests

    if transmitting:
        lab.uc.mem_write(lab.symbol['transmitting'], b'\x01')  # TX_PTT，仅在模拟中设置状态。
    lab.rf_writes.clear()
    lab.foreground(lab.uc.reg_read(UC_ARM_REG_PC))
    assert not lab.idled and lab.reset_requests == [0x05FA0004]
    if transmitting:
        assert lab.rf_writes[0] == (0x36, 0)
        assert not lab.rf_register[0x33] & (1 << 1)
    return {'short_low_cancelled': True, 'off_on_latched': True,
            'reset_in_foreground': True, 'tx_pa_disabled_before_reset': transmitting}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('elf', type=Path)
    parser.add_argument('--features', nargs='*', default=list(BUILD_FEATURES))
    args = parser.parse_args()
    features = set(args.features)
    print(json.dumps({'idle': check(args.elf, features, False),
                      'transmitting': check(args.elf, features, True)}, indent=2))


if __name__ == '__main__':
    main()
