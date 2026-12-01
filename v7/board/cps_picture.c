#include "settings_picture.h"
#include "crc32.h"
#include "settings.h"
#include "k10/spi_nor.h"
#include <stddef.h>
#include <string.h>

enum { PARTS = 9, UNIT = 128 };
/* committed 和 done 与机身信道的外层事务同位。掉电时仅已提交的任务会恢复。 */
struct picture_job {
    uint32_t magic, original_crc, header_crc;
    uint8_t received[PARTS], unused[59];
    uint8_t committed, done, abandoned, reserved;
    uint32_t result_crc, part_crc[PARTS];
};
_Static_assert(offsetof(struct picture_job,committed)==80 && sizeof(struct picture_job)<=256,"图片日志格式");

static bool read_crc(uint32_t address, unsigned size, uint32_t *out)
{
    uint8_t scratch[64];
    return nor_crc32(address, size, scratch, sizeof scratch, out);
}

/* 写入的是已登记的第四扇区。重复包或编程中被中断的相同数据可以重试。 */
static bool store(unsigned offset, const void *bytes, unsigned n)
{
    const uint8_t *want = bytes;
    uint8_t old[UNIT];
    if (n > sizeof old || offset+n > K10_SETTINGS_SECTOR ||
        !spi_nor_read(K10_SETTINGS_MEMORY+offset,old,n))
        return false;
    if (!memcmp(old,want,n))
        return true;
    for (unsigned i = 0; i < n; ++i)
        if ((old[i] & want[i]) != want[i])
            return false;
    return nor_settings_program(K10_SETTINGS_MEMORY+offset,bytes,n) &&
           spi_nor_read(K10_SETTINGS_MEMORY+offset,old,n) && !memcmp(old,want,n);
}

static bool mark(unsigned offset)
{
    uint8_t value = 0;
    return store(offset,&value,1);
}

static bool signature(const uint8_t p[8])
{
    static const uint8_t pattern[] = {0x5a,0x5a,0xbc,0x9a,0x00,0x04};
    return !memcmp(p,pattern,sizeof pattern);
}

static bool valid_target(uint32_t *crc)
{
    uint8_t header[8], p[64];
    if (!spi_nor_read(K10_PICTURE_BASE,header,sizeof header))
        return false;
    if (!signature(header)) {
        for (unsigned i = 0; i < K10_PICTURE_BYTES; i += sizeof p) {
            unsigned n = K10_PICTURE_BYTES-i;
            if (n > sizeof p) n = sizeof p;
            if (!spi_nor_read(K10_PICTURE_BASE+i,p,n))
                return false;
            for (unsigned j = 0; j < n; ++j)
                if (p[j] != 0xff)
                    return false;
        }
    }
    return read_crc(K10_PICTURE_BASE,K10_PICTURE_BYTES,crc);
}

static bool header_valid(const struct picture_job *j)
{
    return j->magic==K10_PICTURE_JOB &&
           j->header_crc==crc32_bytes(j,offsetof(struct picture_job,header_crc));
}

static bool begin(struct picture_job *j)
{
    memset(j,0xff,sizeof *j);
    j->magic = K10_PICTURE_JOB;
    if (!valid_target(&j->original_crc))
        return false;
    j->header_crc = crc32_bytes(j,offsetof(struct picture_job,header_crc));
    if (!nor_settings_erase(K10_SETTINGS_MEMORY))
        return false;
    uint8_t p[64];
    for (unsigned i = 0; i < K10_SETTINGS_SECTOR; i += sizeof p) {
        if (!spi_nor_read(K10_SETTINGS_MEMORY+i,p,sizeof p))
            return false;
        for (unsigned k = 0; k < sizeof p; ++k)
            if (p[k] != 0xff)
                return false;
    }
    return store(0,j,offsetof(struct picture_job,received));
}

bool settings_picture_sources(uint32_t before,uint32_t after)
{
    struct picture_job j;
    uint32_t crc;
    return spi_nor_read(K10_SETTINGS_MEMORY,&j,sizeof j) && header_valid(&j) && !j.committed &&
           before==j.original_crc && after==j.result_crc &&
           read_crc(K10_PICTURE_INCOMING,K10_PICTURE_BYTES,&crc) && crc==after &&
           read_crc(K10_PICTURE_ORIGINAL,K10_PICTURE_BYTES,&crc) && crc==before;
}

bool settings_picture_resume(void)
{
    struct picture_job j;
    uint32_t actual;
    if (!spi_nor_read(K10_SETTINGS_MEMORY,&j,sizeof j) ||
        !settings_picture_sources(j.original_crc,j.result_crc) ||
        !read_crc(K10_PICTURE_BASE,K10_PICTURE_BYTES,&actual))
        return false;
    if (actual != j.result_crc) {
        if (actual != j.original_crc)
            return mark(offsetof(struct picture_job,abandoned)) && mark(offsetof(struct picture_job,done));
        if (!settings_picture_publish(j.original_crc,j.result_crc) ||
            !read_crc(K10_PICTURE_BASE,K10_PICTURE_BYTES,&actual) || actual!=j.result_crc)
            return false;
    }
    return mark(offsetof(struct picture_job,done));
}

static bool finish_input(struct picture_job *j)
{
    uint32_t crc, current;
    if (!read_crc(K10_PICTURE_BASE,K10_PICTURE_BYTES,&current) || current != j->original_crc)
        return false;
    for (unsigned i = 0; i < PARTS; ++i) {
        unsigned n = i==PARTS-1 ? 8 : UNIT;
        if (j->received[i] || !read_crc(K10_PICTURE_INCOMING+i*UNIT,n,&crc) || crc!=j->part_crc[i])
            return false;
    }
    uint8_t copy[UNIT];
    for (unsigned i = 0; i < K10_PICTURE_BYTES; i += sizeof copy) {
        unsigned n = K10_PICTURE_BYTES-i;
        if (n > sizeof copy) n=sizeof copy;
        if (!spi_nor_read(K10_PICTURE_BASE+i,copy,n) ||
            !store(K10_PICTURE_ORIGINAL-K10_SETTINGS_MEMORY+i,copy,n))
            return false;
    }
    if (!read_crc(K10_PICTURE_INCOMING,K10_PICTURE_BYTES,&crc) ||
        !store(offsetof(struct picture_job,result_crc),&crc,sizeof crc))
        return false;
    if (crc != current)
        settings_picture_will_publish();
    if (!mark(offsetof(struct picture_job,committed)) || !settings_picture_resume())
        return false;
    return spi_nor_read(K10_PICTURE_BASE,copy,8) && signature(copy) &&
           read_crc(K10_PICTURE_BASE,K10_PICTURE_BYTES,&current) && current==crc;
}

bool settings_picture_block(unsigned offset,const uint8_t *data,unsigned count)
{
    uint32_t before;
    if (offset >= K10_PICTURE_BYTES || offset % UNIT || count != (offset==1024u ? 8u : UNIT) ||
        !settings_recover_committed() || (!offset && (!signature(data) || !valid_target(&before))) ||
        !settings_picture_workspace(!offset))
        return false;
    struct picture_job j;
    if (!spi_nor_read(K10_SETTINGS_MEMORY,&j,sizeof j))
        return false;
    uint32_t crc = crc32_bytes(data,count);
    bool active = header_valid(&j) && j.committed!=0;
    if (!offset && (!active || j.received[0] || !j.received[1] || j.part_crc[0] != crc)) {
        if (!begin(&j))
            return false;
        active = true;
    }
    unsigned part = offset / UNIT;
    if (!active) {
        /* 最后的 ACK 可能丢失。只确认已经发布且内容相同的最后一个包。 */
        uint32_t actual;
        return part==8 && header_valid(&j) && !j.done && j.abandoned &&
               read_crc(K10_PICTURE_BASE,K10_PICTURE_BYTES,&actual) && actual==j.result_crc &&
               crc==j.part_crc[part];
    }
    for (unsigned i = 0; i < part; ++i)
        if (j.received[i])
            return false;
    if (!store(K10_PICTURE_INCOMING-K10_SETTINGS_MEMORY+offset,data,count) ||
        !store(offsetof(struct picture_job,part_crc)+part*4u,&crc,sizeof crc) ||
        !mark(offsetof(struct picture_job,received)+part))
        return false;
    if (part != PARTS-1)
        return true;
    return spi_nor_read(K10_SETTINGS_MEMORY,&j,sizeof j) && finish_input(&j);
}
