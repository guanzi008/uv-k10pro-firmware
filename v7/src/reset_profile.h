/* 中文 8.01.49 的普通复位数据。每次只处理一个 256 字节页，保留片内引导、
 * 外置工程配置、校准、字库，以及公开结构中未形成写入依据的字段。 */
static const uint8_t reset_sectors[] = {0x10,0x13,0x15,0x1e,0x00,0x11,0x12,0x16};
enum { RESET_PARTIAL = 4, RESET_ALL = 8 };

static void store_word(uint8_t *out, uint32_t word) { memcpy(out,&word,sizeof word); }

static void reset_record(uint8_t *record, unsigned slot, bool vfo)
{
    /* 0x08010BC4 的七段缺省值；五个示例信道共用段 5 的扫描窗口。 */
    /* 默认频点恰好落在 25 kHz 网格，每个表项以一个 16 位步数保存。 */
    #define KHZ_STEP(khz) ((khz)/25u)
    static const uint16_t centers[] = {KHZ_STEP(55025),KHZ_STEP(118025),KHZ_STEP(145025),
        KHZ_STEP(245025),KHZ_STEP(360025),KHZ_STEP(435025),KHZ_STEP(490025)};
    static const uint16_t memories[] = {KHZ_STEP(434775),KHZ_STEP(435025),KHZ_STEP(436975),
        KHZ_STEP(145025),KHZ_STEP(145525)};
#undef KHZ_STEP
    unsigned band = vfo ? slot/2u : 5u;
    uint32_t low, high;
    bk4829_stock_limits(band,&low,&high);
    /* 0x38..0x3b 和尾部两个字节没有对照出的公共语义；原厂生成的是零。 */
    memset(record,0,56);
    record[60] = record[61] = 0;
    store_word(record,2500u * (vfo ? centers[band] : memories[slot]));
    if (band != 0 && band != 1 && band != 3) store_word(record+4,1000000);
    record[14] = band == 1 ? 9 : 12;
    record[16] = 1;
    record[23] = 4;
    if (band == 1) record[13] = record[21] = 1;
    store_word(record+48,low/10u);
    store_word(record+52,high/10u);
}

/* 带范围的原厂字段以 起点、长度、数据 的顺序存放。 */
static void reset_fields(uint8_t *page, const uint8_t *fields, unsigned size)
{
    const uint8_t *end = fields + size;
    while (fields < end) {
        unsigned offset = *fields++;
        unsigned length = *fields++;
        memcpy(page + offset, fields, length);
        fields += length;
    }
}

static void reset_general(uint8_t *p)
{
    /* 0x08010C68 的常数按“字段起点、长度、原始内容”顺序保存。没有列出的位不受影响。 */
    static const uint8_t fields[] = {
        0,8,0,4,1,1,0,0,5,2,9,1,0,11,12,4,1,5,0,0,
        1,2,10,6,11,1,0,24,6,0,0,0,1,0,0,32,3,1,1,5,
        36,6,50,50,50,0,1,8,43,5,1,1,16,8,5,50,2,32,3,64,
        4,42,0,50,0,80,3,69,0,0,96,6,65,0,65,0,10,10,104,16,
        44,1,44,1,50,0,40,0,50,0,40,0,50,0,0,0,216,30,88,2,
        229,2,114,3,255,3,140,4,25,5,166,5,51,6,192,6,77,7,103,8,
        129,9,218,7,244,8,203,1
    };
    reset_fields(p,fields,sizeof fields);
    /* 工作模式、开机显示、时区、语言及收音机频带取原厂装载器归一化之后的值。 */
    static const uint8_t kept[][3] = {{8,1,1},{23,4,2},{35,1,0},{48,1,1}};
    for (unsigned i=0;i<sizeof kept / sizeof kept[0];++i) {
        unsigned at=kept[i][0];
        if (p[at]>kept[i][1]) p[at]=kept[i][2];
    }
    if (p[31] || p[30]>=48) { p[30]=39; p[31]=0; }
    for (unsigned i=120;i<136;i+=8) {
        for (unsigned j=0;j<3;++j) {
            if (p[i+j]<'0' || p[i+j]>'9') {
                memcpy(p+i,"123",3);
                break;
            }
        }
        memset(p+i+3,0,5);
    }
    /* ROM 按14B拷贝，原始终止符后的字节也是可重复的输出。 */
    for (unsigned i=136;i<200;i+=16) {
        memcpy(p+i,i<168 ? "123456\0" "654321" : "654321\0" "AAAAA\0A",14);
        p[i+14]=p[i+15]=255;
    }
}

static bool reset_preset(uint32_t units, const uint8_t policy[2], uint32_t table, uint32_t *out)
{
    unsigned band = units <= 58000000u ? bk4829_stock_band(units*10u) : 7;
    *out = 43502500u;
    if (band>=7) return true;
    /* 0x0800629C 判定是否保留该预设，只读原厂发射频段的开关/边界。
     * 这里只生成配置，不启动射频；使用时仍另走 voice_tx_prepare 的全部门限。 */
    uint8_t flag;
    if (!spi_nor_read(table+8u+band,&flag,1)) return false;
    if (flag>1) flag=(band==0 || band==2 || band==5);
    if (!flag) return true;
    if (policy[0] == 1) {
        uint32_t limits[2], stock_low, stock_high;
        if (!spi_nor_read(table+80u+4u*band,&limits[0],4) ||
            !spi_nor_read(table+112u+4u*band,&limits[1],4)) return false;
        bk4829_stock_limits(band,&stock_low,&stock_high);
        stock_low/=10u; stock_high/=10u;
        if (limits[0]<stock_low || limits[0]>stock_high) limits[0]=stock_low;
        if (limits[1]<stock_low || limits[1]>stock_high) limits[1]=stock_high;
        if (limits[0]<limits[1] && (units<limits[0] || units>limits[1])) return true;
    }
    *out=units;
    return true;
}

static bool reset_aprs(uint8_t *p)
{
    /* APRS 的头 40 B 执行原厂缺省/保留规则。其余保留本机的合法呼号、
     * 收件人、路径、备注、应答文字以及原厂所允许的预设频点。 */
    static const uint8_t defaults[] = {
        3,11,0,1,1,0,255,1,0,0,1,44,1, 15,5,0,0,0,0,0, 34,5,0,0,0,0,0,
    };
    reset_fields(p,defaults,sizeof defaults);
    if (p[14]>15) p[14]=0;
    if (p[32]!='S') p[32]='N';
    if (p[33]!='W') p[33]='E';
    if (p[40]==255) p[40]=0;
    if (p[48]==255) memcpy(p+48,"APQSK8",6);
    const uint8_t strings[] = {56,112,200};
    for (unsigned i=0;i<sizeof strings;++i) if (p[strings[i]]==255) p[strings[i]]=0;
    uint8_t policy[2];
    uint32_t table=0x19010u;
    if (!spi_nor_read(0x19008u,policy,sizeof policy) ||
        (policy[0]==1 && !channels_band_table(policy[1],&table))) return false;
    for (unsigned i=168;i<200;i+=4) {
        uint32_t old, result;
        memcpy(&old,p+i,4);
        if (!reset_preset(old,policy,table,&result)) return false;
        store_word(p+i,result);
    }
    return true;
}

static bool reset_page(unsigned slot, unsigned offset, uint8_t *page)
{
    if (slot == 0 || slot == 4) {
        unsigned first = offset/64u, last = slot ? 5u : 14u;
        for (unsigned i=first;i<first+4 && i<last;++i) reset_record(page+64u*(i-first),i,!slot);
    } else if (slot==1 && !offset) reset_general(page);
    else if (slot==2 && !offset) {
        static const uint16_t bookmarks[] = {1004,1001,1004,1001,0,0,1006,1006};
        memcpy(page,bookmarks,sizeof bookmarks);
    } else if (slot==3 && !offset) return reset_aprs(page);
    else if (slot==5 && offset<1024) {
        for (unsigned i=0;i<PAGE && offset+i<1006u;++i) {
            unsigned n=offset+i;
            uint8_t band = n<3 ? 5 : n<5 ? 2 : n>=999 ? n-999u : 15u;
            uint8_t flags=page[i]==255 || !(page[i]&0xf0u) ? (band==15 ? 0xf0u : 0u) : page[i]&0xf0u;
            page[i]=flags|band;
        }
    } else if (slot==6) {
        for (unsigned i=0; i<PAGE && offset+i<2832; ++i)
            if (!radio_reserved(offset+i)) page[i]=255;
    } else if (slot==7) {
        /* 每页的两个槽各保留 +20..23 和 +120..127。 */
        for (unsigned i=0;i<PAGE;++i) {
            unsigned pos=i%128u;
            if (pos<20 || (pos>=24 && pos<120)) page[i]=255;
        }
        if (!offset) {
            static const uint8_t first_list[] = {
                0,6,'L','I','S','T','1',0, 16,4,0x5a,0x5a,0,0, 24,10,0,0,1,0,2,0,3,0,4,0
            };
            reset_fields(page,first_list,sizeof first_list);
        }
    }
    return true;
}
