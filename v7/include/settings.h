#ifndef V7_SETTINGS_H
#define V7_SETTINGS_H

#include <stdbool.h>
#include <stdint.h>

/* 原厂通用设置装载器将界面超时限制在 8 至 200 秒。 */
static inline unsigned settings_screen_seconds(unsigned value)
{
    return value < 8u ? 8u : value > 200u ? 200u : value;
}

/* 主循环使用，开机先恢复已提交到日志但尚未写完的原厂设置扇区。 */
bool settings_recover(void);
/* 当前启动会话内恢复日志，不清除松键前仍待提交的操作。 */
bool settings_recover_committed(void);
uint32_t settings_write_generation(void);
uint32_t settings_general_generation(void);
void settings_choose(unsigned side, uint16_t index, uint32_t nominal_hz);
void settings_main_side(unsigned side);
void settings_key_lock(bool on);
bool settings_channel_power(unsigned side, uint16_t index, uint8_t power);
bool settings_general_switch(uint8_t offset, bool on);
bool settings_watch_hold(uint8_t seconds);
/* 矩阵按键释放后提交，失败保留待保存的选择，供下次释放重试。 */
bool settings_flush(void);
bool settings_factory_reset(unsigned mode);
/* FM 广播台保存在独立 8 B 槽中。台号 0–31，频率单位为 10 kHz。 */
bool settings_fm_preset(uint8_t index, uint16_t frequency);
bool settings_fm_state(bool memory, uint8_t index, uint16_t vfo);
#if K10_FEATURE_SI4732 || K10_FEATURE_BK1080
bool settings_fm_scan(const uint16_t *frequencies, unsigned count, uint16_t vfo);
#endif

struct channel;
/* 面板手动确认后调用。索引从 0 开始，已有源记录提供未解析字段。 */
bool settings_save_memory(unsigned side, uint16_t source_index, const struct channel *channel, uint16_t destination);
bool settings_delete_memory(uint16_t destination);
/* 原厂 APRS 三个历史环中的完整、对齐的一页。 */
bool settings_aprs_history_page(uint32_t address, const uint8_t data[256]);
bool settings_clear_aprs_ring(unsigned ring);

bool settings_import_channel(uint16_t index, const uint8_t data[64]);
bool settings_edit_memory_record(uint16_t index, const uint8_t data[64]);

#endif
