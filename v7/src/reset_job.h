/* 普通复位使用当前已认领的四个日志扇区，地址的选择始终来自片内常数。
 * 每个目标的修改前/后 CRC 在破坏任何目标之前写入两处并校验。 */
#include "reset_profile.h"
#define RESET_TAG UINT32_C(0x43721a96)
struct reset_job {
    uint32_t tag, count, before[RESET_ALL], after[RESET_ALL], crc;
    uint8_t pad[4], committed, done, unstarted, unfinished;
};
_Static_assert(offsetof(struct reset_job,committed)==80,"复位任务兼容已有外层格式");

static bool project_reset(unsigned index, bool stage_image, uint32_t *before, uint32_t *after)
{
    uint32_t a=UINT32_MAX,b=UINT32_MAX,base=(uint32_t)reset_sectors[index]*SECTOR;
    uint8_t page[PAGE];
    if (stage_image && !erase_blank(K10_SETTINGS_IMAGE)) return false;
    for (unsigned off=0;off<SECTOR;off+=PAGE) {
        if (!spi_nor_read(base+off,page,PAGE)) return false;
        a=crc32_update(a,page,PAGE);
        if (!reset_page(index,off,page)) return false;
        b=crc32_update(b,page,PAGE);
        if (stage_image && !program_image_page(K10_SETTINGS_IMAGE+off,page))
            return false;
    }
    *before=~a; *after=~b;
    return true;
}

static bool resume_reset(struct reset_job *job)
{
    const unsigned identity=offsetof(struct reset_job,committed);
    uint8_t copy[offsetof(struct reset_job,committed)];
    if ((job->count!=RESET_PARTIAL && job->count!=RESET_ALL) ||
        job->crc!=crc32_bytes((const uint8_t *)job,offsetof(struct reset_job,crc)) ||
        !spi_nor_read(K10_SETTINGS_MANIFEST+PAGE,copy,identity) || memcmp(copy,job,identity))
        return false;
    for (unsigned i=0;i<job->count;++i) {
        unsigned mask=1u<<i;
        if (!(job->unfinished&mask)) continue;
        uint32_t base=(uint32_t)reset_sectors[i]*SECTOR, actual;
        if (!sector_crc(base,&actual)) return false;
        if (actual!=job->after[i]) {
            if (job->unstarted&mask) {
                uint32_t before,after;
                if (actual!=job->before[i] || !project_reset(i,true,&before,&after) ||
                    before!=actual || after!=job->after[i] ||
                    !sector_matches(K10_SETTINGS_IMAGE,after)) return false;
                job->unstarted&=(uint8_t)~mask;
                if (!program(K10_SETTINGS_MEMORY+offsetof(struct reset_job,unstarted),&job->unstarted,1))
                    return false;
            }
            if (!sector_matches(K10_SETTINGS_IMAGE,job->after[i]) ||
                !install_sector_image(base,job->after[i])) return false;
        }
        job->unfinished&=(uint8_t)~mask;
        if (!program(K10_SETTINGS_MEMORY+offsetof(struct reset_job,unfinished),&job->unfinished,1))
            return false;
    }
    channels_invalidate_attributes();
    return action_marker(offsetof(struct reset_job,done));
}

bool settings_factory_reset(unsigned mode)
{
    if (mode>1 || !settings_flush() || !settings_recover_committed()) return false;
    struct reset_job job;
    memset(&job,255,sizeof job);
    job.tag=RESET_TAG;
    job.count=mode ? RESET_ALL : RESET_PARTIAL;
    bool changed=false;
    for (unsigned i=0;i<job.count;++i) {
        if (!project_reset(i,false,&job.before[i],&job.after[i])) return false;
        changed|=job.before[i]!=job.after[i];
    }
    if (!changed) return true;
    bool available;
    if (!memory_owned(true,&available) || !available || !clear_stage() || !erase_blank(K10_SETTINGS_MEMORY)) return false;
    job.crc=crc32_bytes((const uint8_t *)&job,offsetof(struct reset_job,crc));
    unsigned n=offsetof(struct reset_job,committed);
    if (!program(K10_SETTINGS_MANIFEST+PAGE,&job,n) || !program(K10_SETTINGS_MEMORY,&job,n) ||
        !action_marker(offsetof(struct reset_job,committed))) return false;
    ++settings_generation;
    ++general_generation;
    return resume_reset(&job);
}
