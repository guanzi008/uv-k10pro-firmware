"""按实际执行地址计 Thumb 指令及确定周期下界，主机 C 回调仅在临时目录编译。"""
import ctypes as ct
from pathlib import Path
import subprocess

from unicorn import UC_HOOK_CODE
from unicorn.unicorn_py3.unicorn import uclib
from replay_arm import APP_BASE


class Timing(ct.Structure):
    _fields_ = [('instructions', ct.c_uint64), ('cycles', ct.c_uint64), ('deadline', ct.c_uint64),
                ('interrupt', ct.c_void_p), ('conditional_next', ct.c_uint32), ('cost', ct.c_uint8 * 0xf000)]

    def __init__(self, lab, library):
        super().__init__()
        self.library = library
        self.interrupt = ct.cast(uclib.uc_emu_stop, ct.c_void_p)
        flash = bytes(lab.uc.mem_read(APP_BASE, 0x08020000 - APP_BASE))
        library.timing_init(ct.byref(self), flash)
        self.handle = ct.c_size_t()
        assert uclib.uc_hook_add(lab.uc._uch, ct.byref(self.handle), UC_HOOK_CODE,
                                 library.timing_instruction, ct.byref(self), APP_BASE, 0x0801ffff) == 0
        lab.uc.ctl_remove_cache(APP_BASE, 0x08020000)

    def reset(self):
        self.instructions = self.cycles = self.conditional_next = self.deadline = 0

    @property
    def measured(self):
        return self.instructions, self.cycles


def compile_counter(directory):
    library = Path(directory) / 'thumb_timing.so'
    subprocess.run(['cc', '-std=c11', '-O2', '-fPIC', '-shared', Path(__file__).with_suffix('.c'),
                    '-o', library], check=True)
    return ct.CDLL(str(library))
