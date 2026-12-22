/* 字体数据完整性自检（诊断工具，定位"连→练/中→虫"稳定错字形用）：
 * 期望表由 /tmp/elf_dump.py 从 ui_font_22.c 源文件提取（源文件/ELF/flash 三方一致已验证）。
 * - font_check_boot()：开机打印一次全部校验结果。
 * - font_check_live()：运行期静默校验，仅在校验失败时打印（带调用位置）。
 * 校验两层：①glyph_dsc 元数据（bitmap_index/box） ②glyph_bitmap 字形全量 sum16 + 前16字节。
 * 数据坏 → 说明 PSRAM/flash 读取出错；数据好但屏幕仍错 → 渲染环节（LVGL 绘制）错。 */
#include <string.h>
#include <stdio.h>
#include "esp_log.h"
#include "lvgl.h"
#include "font/fmt_txt/lv_font_fmt_txt.h"
#include "font_check.h"

extern const lv_font_t ui_font_22;

static const char *TAG = "FONTCHK";

typedef struct {
    const char *name;
    const lv_font_t *font;
    uint32_t gid;
    uint32_t exp_bitidx;
    uint16_t exp_w, exp_h;
    uint16_t exp_sum;
    uint8_t exp_head[16];
} fc_item_t;

/* 期望表（sum16 = 全字形字节和 & 0xFFFF；head = 字形位图前 16 字节）
 * gid: 连=3432 接=1515 中=135 练=2702 虫=3074（ui_font_22） */
static const fc_item_t k_items[] = {
    {"连", &ui_font_22, 3432, 697444, 21, 19, 0x44e5,
     {0x00,0x00,0x00,0x00,0x00,0x25,0x00,0x00,0x00,0x00,0x00,0x06,0xa0,0x00,0x00,0x06}},
    {"接", &ui_font_22, 1515, 295696, 21, 21, 0x5597,
     {0x00,0x00,0x32,0x00,0x00,0x00,0x02,0x10,0x00,0x00,0x00,0x00,0x0e,0xc0,0x00,0x00}},
    {"中", &ui_font_22, 135, 12910, 17, 20, 0x338a,
     {0x00,0x00,0x00,0x00,0x87,0x00,0x00,0x00,0x00,0x00,0x00,0x00,0x0e,0xd0,0x00,0x00}},
    {"练", &ui_font_22, 2702, 544515, 21, 20, 0x4d4a,
     {0x00,0x00,0x01,0x00,0x00,0x00,0x10,0x00,0x00,0x00,0x00,0x00,0x04,0xf5,0x00,0x00}},
    {"虫", &ui_font_22, 3074, 622236, 21, 21, 0x3df0,
     {0x00,0x00,0x00,0x00,0x08,0x50,0x00,0x00,0x00,0x00,0x00,0x00,0x00,0x00,0x01,0xf9}},
};
#define FC_N (sizeof(k_items) / sizeof(k_items[0]))

static int fc_verify_all(char *out, size_t out_sz)
{
    int bad = 0;
    size_t o = 0;
    out[0] = '\0';
    for (size_t i = 0; i < FC_N; i++) {
        const fc_item_t *it = &k_items[i];
        lv_font_fmt_txt_dsc_t *fd = (lv_font_fmt_txt_dsc_t *)it->font->dsc;
        if (fd->cmap_num < 1 || !fd->glyph_bitmap || !fd->glyph_dsc) {
            o += snprintf(out + o, out_sz - o, " %s:fontdsc-null", it->name);
            bad++;
            continue;
        }
        const lv_font_fmt_txt_glyph_dsc_t *gd = &fd->glyph_dsc[it->gid];
        bool meta_ok = (gd->bitmap_index == it->exp_bitidx) &&
                       (gd->box_w == it->exp_w) && (gd->box_h == it->exp_h);
        uint32_t nbytes = ((uint32_t)gd->box_w * gd->box_h * 4 + 7) / 8;
        uint16_t sum = 0;
        for (uint32_t k = 0; k < nbytes; k++) sum = (uint16_t)(sum + fd->glyph_bitmap[gd->bitmap_index + k]);
        bool data_ok = (sum == it->exp_sum) &&
                       (memcmp(fd->glyph_bitmap + gd->bitmap_index, it->exp_head, 16) == 0);
        if (!meta_ok || !data_ok) {
            o += snprintf(out + o, out_sz - o,
                          " %s:gid%u bitidx%u(exp%u) %ux%u(exp%ux%u) sum0x%04x(exp0x%04x)%s%s",
                          it->name, (unsigned)it->gid,
                          (unsigned)gd->bitmap_index, (unsigned)it->exp_bitidx,
                          (unsigned)gd->box_w, (unsigned)gd->box_h,
                          (unsigned)it->exp_w, (unsigned)it->exp_h,
                          sum, it->exp_sum, meta_ok ? "" : " META-BAD", data_ok ? "" : " DATA-BAD");
            bad++;
        }
    }
    /* cmap 关键槽位：unicode_list_3[133] 应为 0x2aa（=682，连-183），连靠它找到正确字形 */
    lv_font_fmt_txt_dsc_t *fd22 = (lv_font_fmt_txt_dsc_t *)ui_font_22.dsc;
    bool cmap_ok = false;
    for (int i = 0; i < fd22->cmap_num; i++) {
        if (fd22->cmaps[i].range_start == 36148 && fd22->cmaps[i].unicode_list) {
            cmap_ok = (fd22->cmaps[i].unicode_list[133] == 0x2aa);
        }
    }
    if (!cmap_ok) {
        o += snprintf(out + o, out_sz - o, " cmap-ul3[133]!=0x2aa");
        bad++;
    }
    return bad;
}

void font_check_boot(void)
{
    char buf[512];
    int bad = fc_verify_all(buf, sizeof(buf));
    lv_font_fmt_txt_dsc_t *fd22 = (lv_font_fmt_txt_dsc_t *)ui_font_22.dsc;
    ESP_LOGI(TAG, "boot: bitmap@%p glyph_dsc@%p nitems=%u bad=%d%s",
             fd22->glyph_bitmap, fd22->glyph_dsc, (unsigned)FC_N, bad, bad ? buf : " all-ok");
}

void font_check_live(const char *where)
{
    static uint32_t s_ok_cnt = 0;
    char buf[512];
    int bad = fc_verify_all(buf, sizeof(buf));
    if (bad) {
        ESP_LOGW(TAG, "live[%s] BAD=%d%s (ok_streak=%u)", where ? where : "?", bad, buf, (unsigned)s_ok_cnt);
        s_ok_cnt = 0;
    } else {
        s_ok_cnt++;
    }
}
