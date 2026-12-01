#include <stdint.h>

/* Unicorn 逐条通知时仅做常数次整数运算，避免 2.6 亿次 Python 回调。
 * 附加周期只计算 ARM DDI 0484C 表 3-1 有确定下限的指令。 */
struct counter {
    uint64_t instructions, cycles, deadline;
    void (*interrupt)(void *);
    uint32_t conditional_next;
    uint8_t cost[0xf000];
};
#define BASE 0x08002000u

static uint16_t thumb_halfword(const uint8_t *flash, unsigned i)
{
    return (uint16_t)(flash[2*i] | (uint16_t)flash[2*i+1] << 8);
}

void timing_init(struct counter *state, const uint8_t *flash)
{
    for (unsigned i = 0; i < sizeof(state->cost); ++i) {
        unsigned op = thumb_halfword(flash, i), extra = 0;
        if ((op & 0xf600) == 0xb400) {  /* PUSH / POP，位 8 选 LR 或 PC。 */
            extra = __builtin_popcount(op & 0x1ff);
            if ((op & 0xff00) == 0xbd00) extra += 2;
        } else if ((op & 0xf000) == 0xc000) { /* STM / LDM */
            extra = __builtin_popcount(op & 255);
        } else if ((op & 0xf800) == 0x4800 || (op & 0xf000) == 0x9000) {
            extra = 1; /* PC 相对读 Flash、SP 相对读写 SRAM 均走 AHB。 */
        } else if ((op & 0xf800) == 0xe000 || (op & 0xff00) == 0x4700) {
            extra = 1; /* B、BX、BLX。 */
        } else if ((op & 0xf800) == 0xf000 && i + 1 < sizeof(state->cost) &&
                   (thumb_halfword(flash, i+1) & 0xd000) == 0xd000) {
            extra = 2; /* 32 位 BL。 */
        }
        state->cost[i] = 1 + extra;
        if ((op & 0xf000) == 0xd000 && (op & 0x0f00) < 0x0e00)
            state->cost[i] |= 0x80;
    }
}

void timing_instruction(void *engine, uint64_t pc, uint32_t size, void *user)
{
    (void)size;
    struct counter *state = user;
    if (state->deadline && state->cycles >= state->deadline) {
        state->interrupt(engine);
        return;
    }
    uint8_t cost = state->cost[(pc - BASE) >> 1];
    ++state->instructions;
    state->cycles += (cost & 0x7f) + (state->conditional_next && pc != state->conditional_next);
    state->conditional_next = (cost & 0x80) ? pc + 2 : 0;
}
