#include <string.h>
#include "esp_log.h"
#include "esp_timer.h"
#include "esp_heap_caps.h"
#include "esp_jpeg_dec.h"
#include "esp_jpeg_common.h"
#include "lvgl.h"
#include "bsp/esp-bsp.h"
#include "app_ui.h"
#include "battery.h"
#include "voice_client.h"
#include "font_check.h"

static const char *TAG = "UI";

extern const lv_font_t ui_font_18;
extern const lv_font_t ui_font_22;

extern const uint8_t img_base_jpg_start[] asm("_binary_img_base_jpg_start");
extern const uint8_t img_base_jpg_end[] asm("_binary_img_base_jpg_end");
extern const uint8_t img_smile_jpg_start[] asm("_binary_img_smile_jpg_start");
extern const uint8_t img_smile_jpg_end[] asm("_binary_img_smile_jpg_end");
extern const uint8_t img_mouth_jpg_start[] asm("_binary_img_mouth_jpg_start");
extern const uint8_t img_mouth_jpg_end[] asm("_binary_img_mouth_jpg_end");
/* 动作帧（方案 B）：JPEG 常驻 Flash，只在动作播放时按需解码到 PSRAM */
extern const uint8_t img_sleep1_jpg_start[] asm("_binary_img_sleep1_jpg_start");
extern const uint8_t img_sleep1_jpg_end[] asm("_binary_img_sleep1_jpg_end");
extern const uint8_t img_sleep2_jpg_start[] asm("_binary_img_sleep2_jpg_start");
extern const uint8_t img_sleep2_jpg_end[] asm("_binary_img_sleep2_jpg_end");
extern const uint8_t img_happy2_jpg_start[] asm("_binary_img_happy2_jpg_start");
extern const uint8_t img_happy2_jpg_end[] asm("_binary_img_happy2_jpg_end");
extern const uint8_t img_curious1_jpg_start[] asm("_binary_img_curious1_jpg_start");
extern const uint8_t img_curious1_jpg_end[] asm("_binary_img_curious1_jpg_end");
extern const uint8_t img_curious2_jpg_start[] asm("_binary_img_curious2_jpg_start");
extern const uint8_t img_curious2_jpg_end[] asm("_binary_img_curious2_jpg_end");
extern const uint8_t img_think1_jpg_start[] asm("_binary_img_think1_jpg_start");
extern const uint8_t img_think1_jpg_end[] asm("_binary_img_think1_jpg_end");
extern const uint8_t img_yawn1_jpg_start[] asm("_binary_img_yawn1_jpg_start");
extern const uint8_t img_yawn1_jpg_end[] asm("_binary_img_yawn1_jpg_end");
extern const uint8_t img_play1_jpg_start[] asm("_binary_img_play1_jpg_start");
extern const uint8_t img_play1_jpg_end[] asm("_binary_img_play1_jpg_end");

#define IMG_W 466
#define IMG_H 466

/* 圆形屏幕底部可用弦宽随 y 递减，气泡需要收窄并上移才能完整显示：
 * 气泡宽 330、距底 78px（y2=388）时，圆边在该处的弦宽约 348px，左右各留约 9px。
 * 内容区宽 = 330 - 2*(18 内边距 + 1 边框) = 292px。 */
#define BUB_W          330
#define BUB_PAD_X      18
#define BUB_PAD_TOP    10
#define BUB_PAD_BOTTOM 12
#define BUB_BOTTOM_Y   (-78)
#define LBL_W          (BUB_W - 2 * (BUB_PAD_X + 1))

/* 22px 中文宽约 22px：292/22 ≈ 13 字/行，2 行内用大字号；超过则用 18px（≈16 字/行，最多 3 行）。 */
#define TXT_FONT22_MAX_CHARS 26
#define TXT_MAX_CHARS        46

/* 息屏省电：AMOLED 黑像素不发光，brightness=0（0x51=0x00）即完全熄屏。
 * 屏幕休息（待机）期间亮度 0，触摸即点亮。 */
#define SCR_BRIGHT_ON   100
#define SCR_BRIGHT_OFF  0

/* 主界面触摸长按多久进入重新配网。加长到 3s：比默认 400ms 更不容易误触，
 * 也比 PWR 键长按约 6s 的 AXP2101 硬件关机短。 */
#define LONG_PRESS_REPROV_MS 3000

/* 电量状态条：底部居中（气泡下方还有约 78px 底图空白区），跟随气泡同款胶囊样式。
 * 用对齐方式定位而非固定坐标，屏幕尺寸变化也不用改坐标。 */
#define BATT_BOTTOM_Y  (-6)

LV_FONT_DECLARE(lv_font_montserrat_16)

static lv_obj_t *s_img = NULL;
static lv_obj_t *s_bubble = NULL;
static lv_obj_t *s_lbl = NULL;
static lv_obj_t *s_batt = NULL;
static lv_obj_t *s_batt_lbl = NULL;
static lv_indev_t *s_touch_indev = NULL;
static lv_image_dsc_t s_dsc[3];
static uint8_t *s_pix[3] = {NULL, NULL, NULL};
static int s_frame = -1;
static char s_text[384];

/* 息屏状态（brightness 直接调 BSP，不占内部 RAM） */
static bool s_scr_off = false;
static int s_scr_level = SCR_BRIGHT_ON;
/* s_touch_flag 由 LVGL adapter 任务置位、主循环读取；其余三个标志在事件回调
 * （adapter 任务上下文）与 wake/sleep（主循环上下文）之间传递，统一 volatile
 * 防编译器把跨任务读写缓存在寄存器里 */
static volatile bool s_touch_flag = false; /* LVGL 线程置位，主循环取走 */
static volatile int64_t s_wake_ms = 0;     /* 最近一次由灭屏唤醒的时间，吞掉这次唤醒的 CLICKED */
static volatile bool s_touch_irq = false; /* 触摸 GPIO 中断置位：LVGL 暂停时用于唤醒屏幕 */
static volatile bool s_wake_press = false;         /* 唤醒屏幕的那次按压还在进行（整次按压都不触发业务） */
static volatile bool s_swallow_click = false;      /* 明确吞掉本次按压松手后 LVGL 补发的 CLICKED（长按尾巴/唤醒按压） */

static void IRAM_ATTR on_touch_irq(esp_lcd_touch_handle_t tp, void *user_ctx)
{
    (void)tp;
    (void)user_ctx;
    s_touch_irq = true;
    /* ISR 唤醒脉冲：主循环熄屏浅睡武装期堵在事件队列等待（1s 一轮），
     * 置 bool 它看不见；直接投队列让它立刻醒来处理触摸唤醒（触摸 ISR 安全） */
    voice_client_post_touch_isr();
}

/* 按 UTF-8 字符数截断，避免把多字节汉字截半；超出时补省略号 */
static void utf8_fit(char *dst, size_t dst_size, const char *src, int max_chars)
{
    int n = 0;
    size_t i = 0;
    size_t len = strlen(src);
    bool over = false;
    while (i < len && src[i] != '\0') {
        unsigned char c = (unsigned char)src[i];
        size_t cl = 1;
        if ((c & 0x80) == 0) cl = 1;
        else if ((c & 0xE0) == 0xC0) cl = 2;
        else if ((c & 0xF0) == 0xE0) cl = 3;
        else if ((c & 0xF8) == 0xF0) cl = 4;
        if (i + cl > len) break;
        if (n + 1 > max_chars) {
            over = true;
            break;
        }
        n += 1;
        i += cl;
    }
    size_t copy = over ? i : len;
    if (copy >= dst_size) copy = dst_size - 1;
    memcpy(dst, src, copy);
    if (over) {
        const char *ell = "…";
        size_t el = strlen(ell);
        if (copy + el < dst_size) {
            memcpy(dst + copy, ell, el);
            copy += el;
        }
    }
    dst[copy] = '\0';
}

static int utf8_len(const char *s)
{
    int n = 0;
    for (size_t i = 0; s && s[i]; i++) {
        if (((unsigned char)s[i] & 0xC0) != 0x80) n++;
    }
    return n;
}

/* 行首禁则：这些标点不能出现在行首 */
static bool is_no_line_start(uint32_t cp)
{
    switch (cp) {
    case 0x3002: /* 。 */
    case 0xFF0C: /* ， */
    case 0x3001: /* 、 */
    case 0xFF1B: /* ； */
    case 0xFF1A: /* ： */
    case 0xFF01: /* ！ */
    case 0xFF1F: /* ？ */
    case 0x2026: /* … */
    case 0xFF1E: /* 》 */
    case 0x300D: /* 」 */
    case 0x300F: /* 』 */
    case 0x3011: /* 】 */
    case 0xFF09: /* ） */
        return true;
    default:
        return false;
    }
}

/* 行尾禁则：这些开引号/括号不能留在行尾 */
static bool is_no_line_end(uint32_t cp)
{
    switch (cp) {
    case 0xFF08: /* （ */
    case 0x300A: /* 《 */
    case 0x300C: /* 「 */
    case 0x300E: /* 『 */
    case 0x3010: /* 【 */
    case 0xFF1C: /* ＜ */
        return true;
    default:
        return false;
    }
}

/* 按实际字宽预先插入 '\n' 换行，并应用简单中文禁则。
 * 返回行数；超出行数上限时最后一行截断补省略号。 */
static int soft_wrap(const char *src, const lv_font_t *font, int32_t max_w, int max_lines,
                     char *dst, size_t dst_size)
{
    uint32_t cps[160];
    size_t offs[161];
    int n = 0;
    size_t slen = strlen(src), i = 0;
    while (i < slen && n < (int)(sizeof(cps) / sizeof(cps[0]))) {
        unsigned char c = (unsigned char)src[i];
        size_t cl = 1;
        uint32_t cp = c;
        if ((c & 0xE0) == 0xC0) { cl = 2; cp = c & 0x1Fu; }
        else if ((c & 0xF0) == 0xE0) { cl = 3; cp = c & 0x0Fu; }
        else if ((c & 0xF8) == 0xF0) { cl = 4; cp = c & 0x07u; }
        if (i + cl > slen) break;
        for (size_t k = 1; k < cl; k++) cp = (cp << 6) | ((unsigned char)src[i + k] & 0x3Fu);
        cps[n] = cp;
        offs[n] = i;
        n++;
        i += cl;
    }
    offs[n] = slen;

    size_t o = 0;
    int lines = 0;
    int begin = 0;
    while (begin < n && lines < max_lines) {
        int end = begin;
        int32_t w = 0;
        while (end < n) {
            if (cps[end] == '\n') break;
            uint32_t nxt = (end + 1 < n) ? cps[end + 1] : 0;
            int32_t cw = lv_font_get_glyph_width(font, cps[end], nxt);
            if (end > begin && w + cw > max_w) break;
            w += cw;
            end++;
        }
        /* 禁则处理：行首不放标点、行尾不留开引号/括号 */
        if (end < n && cps[end] != '\n') {
            int e2 = end;
            while (e2 > begin + 1 && (is_no_line_start(cps[e2]) || is_no_line_end(cps[e2 - 1]))) {
                e2--;
            }
            if (e2 > begin) end = e2;
        }
        bool last = (end >= n);
        bool truncated = (lines + 1 >= max_lines) && !last;
        int e_out = end;
        if (truncated && e_out > begin) e_out--; /* 给省略号腾位置 */
        size_t s0 = offs[begin], s1 = offs[e_out];
        size_t clen = s1 - s0;
        if (o + clen + 4 >= dst_size) break;
        memcpy(dst + o, src + s0, clen);
        o += clen;
        if (truncated) {
            memcpy(dst + o, "…", 3);
            o += 3;
            lines++;
            break;
        }
        if (!last) dst[o++] = '\n';
        lines++;
        begin = end;
        if (begin < n && cps[begin] == '\n') begin++;
    }
    dst[o] = '\0';
    return lines;
}

static uint8_t *decode_jpeg(const uint8_t *in, size_t in_len, int *w_out, int *h_out);

/* ---------------- 动作系统（方案 B） ----------------
 * 6 套动作，每套 = 若干帧（内置表情 0..2 或动作 JPEG 3..10）+ 每帧停留时长。
 * 动作 JPEG 只在播放时解码到 PSRAM（一套最多 2 张，占 ~868KB），播完/打断即释放。 */
enum {
    AF_BASE = 0, AF_SMILE, AF_MOUTH,
    AF_SLEEP1, AF_SLEEP2, AF_HAPPY2, AF_CURIOUS1, AF_CURIOUS2, AF_THINK1, AF_YAWN1, AF_PLAY1,
    AF_MAX
};

static const struct { const uint8_t *start; const uint8_t *end; } s_act_jpg[AF_MAX] = {
    [AF_SLEEP1]   = {img_sleep1_jpg_start,   img_sleep1_jpg_end},
    [AF_SLEEP2]   = {img_sleep2_jpg_start,   img_sleep2_jpg_end},
    [AF_HAPPY2]   = {img_happy2_jpg_start,   img_happy2_jpg_end},
    [AF_CURIOUS1] = {img_curious1_jpg_start, img_curious1_jpg_end},
    [AF_CURIOUS2] = {img_curious2_jpg_start, img_curious2_jpg_end},
    [AF_THINK1]   = {img_think1_jpg_start,   img_think1_jpg_end},
    [AF_YAWN1]    = {img_yawn1_jpg_start,    img_yawn1_jpg_end},
    [AF_PLAY1]    = {img_play1_jpg_start,    img_play1_jpg_end},
};

typedef struct {
    uint8_t frame;
    uint16_t ms;
} act_step_t;

typedef struct {
    const char *name;
    const char *line; /* 动作播放时气泡里配的一句话 */
    const act_step_t *steps;
    int n;
} act_def_t;

static const act_step_t k_sleep[]   = {{AF_SLEEP1, 1800}, {AF_SLEEP2, 2200}, {AF_SLEEP1, 1800}};
static const act_step_t k_happy[]   = {{AF_SMILE, 220}, {AF_HAPPY2, 750}, {AF_MOUTH, 220}, {AF_HAPPY2, 750}};
static const act_step_t k_curious[] = {{AF_CURIOUS1, 750}, {AF_CURIOUS2, 500}, {AF_CURIOUS1, 750}};
static const act_step_t k_think[]   = {{AF_THINK1, 1700}, {AF_BASE, 500}, {AF_THINK1, 1300}};
static const act_step_t k_yawn[]    = {{AF_YAWN1, 1400}, {AF_SLEEP1, 900}, {AF_BASE, 450}};
static const act_step_t k_play[]    = {{AF_PLAY1, 600}, {AF_MOUTH, 260}, {AF_PLAY1, 600}, {AF_SMILE, 320}};

static const act_def_t k_actions[] = {
    {"sleep",   "有点犯困了，我先眯一小会儿～",       k_sleep,   (int)(sizeof(k_sleep) / sizeof(k_sleep[0]))},
    {"happy",   "今天心情真好呀，想到你就开心～",     k_happy,   (int)(sizeof(k_happy) / sizeof(k_happy[0]))},
    {"curious", "嗯？那边好像有什么动静～",           k_curious, (int)(sizeof(k_curious) / sizeof(k_curious[0]))},
    {"think",   "我在想，你今天过得怎么样呢？",       k_think,   (int)(sizeof(k_think) / sizeof(k_think[0]))},
    {"yawn",    "哈欠～要不要也歇一会儿呀？",         k_yawn,    (int)(sizeof(k_yawn) / sizeof(k_yawn[0]))},
    {"play",    "嘿嘿，陪我玩一会儿好不好呀～",       k_play,    (int)(sizeof(k_play) / sizeof(k_play[0]))},
};
#define ACT_COUNT ((int)(sizeof(k_actions) / sizeof(k_actions[0])))

static bool s_act_on = false;
static int s_act_id = -1;
static int s_act_step = 0;
static int64_t s_act_next_ms = 0;
/* 一套动作用到的动作 JPEG 解码缓存（最多 2 张：当前帧与下一帧） */
static uint8_t *s_act_pix[2] = {NULL, NULL};
static lv_image_dsc_t s_act_dsc[2];
static uint8_t s_act_cache_id[2] = {0, 0};

static void act_release_cache(void)
{
    for (int i = 0; i < 2; i++) {
        if (s_act_pix[i]) {
            jpeg_free_align(s_act_pix[i]);
            s_act_pix[i] = NULL;
        }
        s_act_cache_id[i] = 0;
    }
}

static const lv_image_dsc_t *act_get_frame(uint8_t fid)
{
    if (fid < 3) return &s_dsc[fid];
    for (int i = 0; i < 2; i++) {
        if (s_act_pix[i] && s_act_cache_id[i] == fid) return &s_act_dsc[i];
    }
    ESP_LOGW(TAG, "action frame %u not precached", fid);
    return NULL;
}

/* 预解码某套动作用到的所有动作 JPEG（去重，最多 2 张） */
static bool act_precache(const act_def_t *def)
{
    act_release_cache();
    int slot = 0;
    for (int i = 0; i < def->n; i++) {
        uint8_t fid = def->steps[i].frame;
        if (fid < 3) continue;
        bool have = false;
        for (int k = 0; k < slot; k++) {
            if (s_act_cache_id[k] == fid) { have = true; break; }
        }
        if (have) continue;
        if (slot >= 2) {
            ESP_LOGW(TAG, "action needs more than 2 jpeg frames");
            return false;
        }
        int w = 0, h = 0;
        uint8_t *pix = decode_jpeg(s_act_jpg[fid].start,
                                   (size_t)(s_act_jpg[fid].end - s_act_jpg[fid].start), &w, &h);
        if (!pix) {
            ESP_LOGE(TAG, "action frame %u decode failed", fid);
            return false;
        }
        if (w != IMG_W || h != IMG_H) {
            ESP_LOGW(TAG, "action frame %u size %dx%d", fid, w, h);
        }
        memset(&s_act_dsc[slot], 0, sizeof(s_act_dsc[slot]));
        s_act_dsc[slot].header.magic = LV_IMAGE_HEADER_MAGIC;
        s_act_dsc[slot].header.cf = LV_COLOR_FORMAT_RGB565;
        s_act_dsc[slot].header.w = (uint32_t)w;
        s_act_dsc[slot].header.h = (uint32_t)h;
        s_act_dsc[slot].header.stride = (uint32_t)(w * 2);
        s_act_dsc[slot].data_size = (uint32_t)(w * h * 2);
        s_act_dsc[slot].data = pix;
        s_act_pix[slot] = pix;
        s_act_cache_id[slot] = fid;
        slot++;
    }
    return true;
}

int app_ui_action_count(void)
{
    return ACT_COUNT;
}

const char *app_ui_action_name(int id)
{
    if (id < 0 || id >= ACT_COUNT) return "?";
    return k_actions[id].name;
}

bool app_ui_action_start(int id)
{
    if (id < 0 || id >= ACT_COUNT || !s_img) return false;
    if (s_act_on) app_ui_action_stop();
    const act_def_t *def = &k_actions[id];
    if (!act_precache(def)) {
        act_release_cache();
        return false;
    }
    s_act_on = true;
    s_act_id = id;
    s_act_step = 0;
    s_act_next_ms = esp_timer_get_time() / 1000 + def->steps[0].ms;
    const lv_image_dsc_t *d = act_get_frame(def->steps[0].frame);
    if (d) {
        s_frame = -1; /* 动作帧不占 s_frame，结束后能正确恢复 BASE */
        bsp_display_lock(-1);
        lv_image_set_src(s_img, d);
        bsp_display_unlock();
    }
    ESP_LOGI(TAG, "action start '%s' (%d frames)", def->name, def->n);
    if (def->line) app_ui_set_text(def->line); /* 动作配套的一句话放进气泡 */
    return true;
}

void app_ui_action_stop(void)
{
    if (!s_act_on) return;
    s_act_on = false;
    s_act_id = -1;
    s_frame = -1;
    /* 先把 LVGL 图像源切回常驻 BASE，再释放动作帧，避免渲染线程引用已释放的 PSRAM */
    if (s_img && !s_scr_off) {
        bsp_display_lock(-1);
        lv_image_set_src(s_img, &s_dsc[UI_FRAME_BASE]);
        bsp_display_unlock();
    }
    act_release_cache();
    s_frame = UI_FRAME_BASE;
    app_ui_set_text("点我说话"); /* 动作结束/被打断：气泡回到待机提示 */
}

bool app_ui_action_active(void)
{
    return s_act_on;
}

void app_ui_action_tick(void)
{
    if (!s_act_on) return;
    int64_t t = esp_timer_get_time() / 1000;
    if (t < s_act_next_ms) return;
    const act_def_t *def = &k_actions[s_act_id];
    s_act_step++;
    if (s_act_step >= def->n) {
        ESP_LOGI(TAG, "action done '%s'", def->name);
        app_ui_action_stop();
        return;
    }
    const lv_image_dsc_t *d = act_get_frame(def->steps[s_act_step].frame);
    if (d) {
        bsp_display_lock(-1);
        lv_image_set_src(s_img, d);
        bsp_display_unlock();
    }
    s_act_next_ms = t + def->steps[s_act_step].ms;
}

static uint8_t *decode_jpeg(const uint8_t *in, size_t in_len, int *w_out, int *h_out)
{
    jpeg_dec_config_t config = DEFAULT_JPEG_DEC_CONFIG();
    config.output_type = JPEG_PIXEL_FORMAT_RGB565_LE;
    config.rotate = JPEG_ROTATE_0D;
    config.block_enable = false;

    jpeg_dec_handle_t dec = NULL;
    if (jpeg_dec_open(&config, &dec) != JPEG_ERR_OK || !dec) {
        ESP_LOGE(TAG, "jpeg open failed");
        return NULL;
    }

    jpeg_dec_io_t io = {0};
    io.inbuf = (uint8_t *)in;
    io.inbuf_len = (int)in_len;
    jpeg_dec_header_info_t info = {0};
    uint8_t *out = NULL;

    if (jpeg_dec_parse_header(dec, &io, &info) != JPEG_ERR_OK) {
        ESP_LOGE(TAG, "jpeg parse header failed");
        goto done;
    }
    int out_len = (int)info.width * (int)info.height * 2;
    out = (uint8_t *)jpeg_calloc_align((size_t)out_len, 16);
    if (!out) {
        ESP_LOGE(TAG, "jpeg out alloc failed (%d)", out_len);
        goto done;
    }
    io.outbuf = out;
    io.out_size = out_len;
    if (jpeg_dec_process(dec, &io) != JPEG_ERR_OK) {
        ESP_LOGE(TAG, "jpeg decode failed");
        jpeg_free_align(out);
        out = NULL;
        goto done;
    }
    *w_out = (int)info.width;
    *h_out = (int)info.height;

done:
    jpeg_dec_close(dec);
    return out;
}

static void on_screen_click(lv_event_t *e)
{
    (void)e;
    int64_t now = esp_timer_get_time() / 1000;
    /* 息屏时点一下：只唤醒屏幕，不触发录音；唤醒后的松手 CLICKED 也一并吞掉 */
    if (s_scr_off) return;
    if (s_wake_ms && (now - s_wake_ms) < 600) {
        s_wake_ms = 0;
        s_wake_press = false;
        s_swallow_click = false;
        return;
    }
    /* 长按松手时 LVGL 无论长按多久都会补发一次 CLICKED；用显式标志吞掉，
     * 避免手指长按很久后松手被误当作一次点击而进入对话。 */
    if (s_swallow_click) {
        s_swallow_click = false;
        return;
    }
    voice_client_post_tap();
}

static void on_screen_long_press(lv_event_t *e)
{
    (void)e;
    /* 刚由灭屏触摸唤醒的这次按压不算长按配网，但仍要吞掉松手后的 CLICKED */
    if (s_scr_off) return;
    s_swallow_click = true;
    if (s_wake_press) {
        /* 唤醒触摸后手指一直按着：整次长按都属于唤醒按压，不触发配网 */
        return;
    }
    voice_client_post_reprov();
}

/* 屏幕按下（任意时机都会触发，包括息屏时）：置触摸标志 + 通知主循环 */
static void on_screen_pressed(lv_event_t *e)
{
    (void)e;
    /* 若上一次“唤醒按压”在 resume 时手指已抬起（LVGL 没给 PRESSED/RELEASED），
     * 这里把残留的标记清掉，避免下一次正常长按被误当成唤醒按压。
     * 仍在 300ms 窗口内的按压就是唤醒屏幕那次按压，整次吞掉 CLICKED。 */
    if (s_wake_press) {
        int64_t now = esp_timer_get_time() / 1000;
        if (!s_wake_ms || (now - s_wake_ms) > 300) {
            s_wake_press = false;
            s_swallow_click = false;
        } else {
            s_swallow_click = true;
        }
    } else {
        /* 正常新的一次按压：清掉上次可能残留的吞点击标记 */
        s_swallow_click = false;
    }
    s_touch_flag = true;
    voice_client_post_touch();
}

/* 松手：唤醒按压结束（吞点击标志保留到随后的 CLICKED 被消费） */
static void on_screen_released(lv_event_t *e)
{
    (void)e;
    if (s_wake_press) {
        s_wake_press = false;
    }
}

/* ---------------- 息屏/亮屏（由主循环调用） ----------------
 * 熄屏时除 AMOLED 亮度=0 外，还暂停 LVGL adapter：
 *   - 停止 lv_timer_handler 轮询与刷新，熄灭期间不占 CPU；
 *   - 暂停后 LVGL 不再读取触摸，所以触摸唤醒改由主循环轮询 BSP_LCD_TOUCH_INT
 *     低电平触发（见 main.c idle_tick），唤醒后再 resume 让 LVGL 正常收触摸。 */
void app_ui_wake(void)
{
    if (!s_scr_off) return;
    s_scr_off = false;
    s_scr_level = SCR_BRIGHT_ON;
    s_wake_ms = esp_timer_get_time() / 1000;
    s_wake_press = true; /* 唤醒的这次按压可能还在按住，整段按压都不算业务操作 */
    s_swallow_click = true;
    bsp_display_brightness_set(SCR_BRIGHT_ON);
    esp_lv_adapter_resume();
    /* 立即亮屏时触摸 Sem 可能已被占用/丢失：主动通知一次，让 LVGL 恢复后能读到第一帧触摸 */
    if (s_touch_indev) {
        (void)esp_lv_adapter_touch_notify_interrupt(s_touch_indev);
    }
    ESP_LOGI(TAG, "screen on");
}

void app_ui_sleep(void)
{
    if (s_scr_off) return;
    s_scr_off = true;
    s_scr_level = SCR_BRIGHT_OFF;
    s_touch_flag = false; /* 丢弃熄屏前残留的触摸标志，避免刚熄屏又被旧事件唤醒 */
    s_touch_irq = false;  /* 丢弃熄屏前残留的触摸中断 */
    s_wake_press = false;
    s_swallow_click = false;
    esp_err_t err = esp_lv_adapter_pause(-1);
    if (err != ESP_OK) {
        ESP_LOGW(TAG, "lvgl pause failed: %s", esp_err_to_name(err));
    }
    bsp_display_brightness_set(SCR_BRIGHT_OFF);
    ESP_LOGI(TAG, "screen off");
}

/* 主循环取走触摸中断标志（熄屏时唤醒屏幕用；亮屏时也清掉避免残留） */
bool app_ui_take_touch_irq(void)
{
    bool v = s_touch_irq;
    s_touch_irq = false;
    return v;
}

bool app_ui_is_screen_off(void)
{
    return s_scr_off;
}

bool app_ui_take_touch(void)
{
    bool v = s_touch_flag;
    s_touch_flag = false;
    return v;
}

esp_err_t app_ui_init(void)
{
    const uint8_t *src[3] = {img_base_jpg_start, img_smile_jpg_start, img_mouth_jpg_start};
    size_t len[3] = {
        (size_t)(img_base_jpg_end - img_base_jpg_start),
        (size_t)(img_smile_jpg_end - img_smile_jpg_start),
        (size_t)(img_mouth_jpg_end - img_mouth_jpg_start),
    };

    for (int i = 0; i < 3; i++) {
        int w = 0, h = 0;
        s_pix[i] = decode_jpeg(src[i], len[i], &w, &h);
        if (!s_pix[i]) {
            ESP_LOGE(TAG, "frame %d decode failed", i);
            return ESP_FAIL;
        }
        if (w != IMG_W || h != IMG_H) {
            ESP_LOGW(TAG, "frame %d size %dx%d != %dx%d", i, w, h, IMG_W, IMG_H);
        }
        memset(&s_dsc[i], 0, sizeof(s_dsc[i]));
        s_dsc[i].header.magic = LV_IMAGE_HEADER_MAGIC;
        s_dsc[i].header.cf = LV_COLOR_FORMAT_RGB565;
        s_dsc[i].header.flags = 0;
        s_dsc[i].header.w = (uint32_t)w;
        s_dsc[i].header.h = (uint32_t)h;
        s_dsc[i].header.stride = (uint32_t)(w * 2);
        s_dsc[i].data_size = (uint32_t)(w * h * 2);
        s_dsc[i].data = s_pix[i];
    }

    bsp_display_lock(-1);

    lv_display_t *disp = lv_display_get_default();
    lv_sysmon_hide_performance(disp);

    lv_obj_t *scr = lv_screen_active();
    lv_obj_remove_flag(scr, LV_OBJ_FLAG_SCROLLABLE);
    lv_obj_set_style_bg_color(scr, lv_color_make(252, 238, 224), 0);
    lv_obj_set_style_bg_opa(scr, LV_OPA_COVER, 0);
    lv_obj_add_event_cb(scr, on_screen_click, LV_EVENT_CLICKED, NULL);
    lv_obj_add_event_cb(scr, on_screen_long_press, LV_EVENT_LONG_PRESSED, NULL);
    lv_obj_add_event_cb(scr, on_screen_pressed, LV_EVENT_PRESSED, NULL);
    lv_obj_add_event_cb(scr, on_screen_released, LV_EVENT_RELEASED, NULL);
    /* 主界面长按 3s 进入重新配网；默认 400ms 太容易误触 */
    esp_lv_adapter_touch_callbacks_t irq_cbs = {0};
    irq_cbs.on_interrupt = on_touch_irq;
    for (lv_indev_t *in = lv_indev_get_next(NULL); in; in = lv_indev_get_next(in)) {
        lv_indev_set_long_press_time(in, LONG_PRESS_REPROV_MS);
        /* 挂触摸中断回调：LVGL 暂停（熄屏）时仍能由 ISR 置位唤醒主循环 */
        if (lv_indev_get_type(in) == LV_INDEV_TYPE_POINTER) {
            s_touch_indev = in;
            esp_lv_adapter_set_touch_callbacks(in, &irq_cbs);
        }
    }

    s_img = lv_image_create(scr);
    lv_obj_set_pos(s_img, 0, 0);
    lv_obj_set_size(s_img, IMG_W, IMG_H);
    lv_obj_remove_flag(s_img, LV_OBJ_FLAG_CLICKABLE);
    lv_image_set_src(s_img, &s_dsc[UI_FRAME_BASE]);
    s_frame = UI_FRAME_BASE;

    s_bubble = lv_obj_create(scr);
    lv_obj_remove_flag(s_bubble, LV_OBJ_FLAG_SCROLLABLE);
    lv_obj_remove_flag(s_bubble, LV_OBJ_FLAG_CLICKABLE);
    /* 固定像素宽 + 高度随内容自适应：避免 LV_SIZE_CONTENT 与百分比宽度互相依赖 */
    lv_obj_set_size(s_bubble, BUB_W, LV_SIZE_CONTENT);
    lv_obj_set_style_max_height(s_bubble, 120, 0);
    lv_obj_align(s_bubble, LV_ALIGN_BOTTOM_MID, 0, BUB_BOTTOM_Y);
    lv_obj_set_style_radius(s_bubble, 22, 0);
    lv_obj_set_style_bg_color(s_bubble, lv_color_make(252, 240, 228), 0);
    lv_obj_set_style_bg_opa(s_bubble, 240, 0);
    lv_obj_set_style_border_width(s_bubble, 1, 0);
    lv_obj_set_style_border_color(s_bubble, lv_color_make(232, 206, 180), 0);
    lv_obj_set_style_pad_top(s_bubble, BUB_PAD_TOP, 0);
    lv_obj_set_style_pad_bottom(s_bubble, BUB_PAD_BOTTOM, 0);
    lv_obj_set_style_pad_left(s_bubble, BUB_PAD_X, 0);
    lv_obj_set_style_pad_right(s_bubble, BUB_PAD_X, 0);

    s_lbl = lv_label_create(s_bubble);
    lv_obj_remove_flag(s_lbl, LV_OBJ_FLAG_CLICKABLE);
    /* 显式像素宽（= 气泡内容区宽度），WRAP 才能按该宽度断行 */
    lv_obj_set_width(s_lbl, LBL_W);
    lv_label_set_long_mode(s_lbl, LV_LABEL_LONG_MODE_WRAP);
    lv_obj_set_style_text_align(s_lbl, LV_TEXT_ALIGN_CENTER, 0);
    lv_obj_set_style_text_font(s_lbl, &ui_font_22, 0);
    lv_obj_set_style_text_color(s_lbl, lv_color_make(74, 50, 32), 0);
    lv_obj_set_style_text_line_space(s_lbl, 3, 0);
    lv_label_set_text(s_lbl, "连接中…");
    lv_obj_align(s_lbl, LV_ALIGN_TOP_MID, 0, 0);
    strlcpy(s_text, "连接中…", sizeof(s_text));

    /* 电量状态条：底部居中的小胶囊，不可点击、不参与事件，不遮挡狗脸和气泡 */
    s_batt = lv_obj_create(scr);
    lv_obj_remove_flag(s_batt, LV_OBJ_FLAG_SCROLLABLE);
    lv_obj_remove_flag(s_batt, LV_OBJ_FLAG_CLICKABLE);
    lv_obj_set_size(s_batt, LV_SIZE_CONTENT, LV_SIZE_CONTENT);
    lv_obj_align(s_batt, LV_ALIGN_BOTTOM_MID, 0, BATT_BOTTOM_Y);
    lv_obj_set_style_radius(s_batt, 12, 0);
    lv_obj_set_style_bg_color(s_batt, lv_color_make(252, 240, 228), 0);
    lv_obj_set_style_bg_opa(s_batt, 200, 0);
    lv_obj_set_style_border_width(s_batt, 1, 0);
    lv_obj_set_style_border_color(s_batt, lv_color_make(232, 206, 180), 0);
    lv_obj_set_style_pad_left(s_batt, 8, 0);
    lv_obj_set_style_pad_right(s_batt, 8, 0);
    lv_obj_set_style_pad_top(s_batt, 3, 0);
    lv_obj_set_style_pad_bottom(s_batt, 3, 0);
    lv_obj_set_style_pad_column(s_batt, 4, 0);
    lv_obj_set_flex_flow(s_batt, LV_FLEX_FLOW_ROW);
    lv_obj_set_flex_align(s_batt, LV_FLEX_ALIGN_CENTER, LV_FLEX_ALIGN_CENTER, LV_FLEX_ALIGN_CENTER);

    s_batt_lbl = lv_label_create(s_batt);
    lv_obj_remove_flag(s_batt_lbl, LV_OBJ_FLAG_CLICKABLE);
    lv_obj_set_style_text_font(s_batt_lbl, &lv_font_montserrat_16, 0);
    lv_obj_set_style_text_color(s_batt_lbl, lv_color_make(74, 50, 32), 0);
    lv_label_set_text(s_batt_lbl, "");
    lv_obj_add_flag(s_batt, LV_OBJ_FLAG_HIDDEN); /* 首次电池读取后再显示 */

    bsp_display_unlock();

    ESP_LOGI(TAG, "ui init ok: frames=%p/%p/%p free_heap=%u int_free=%u int_largest=%u psram_free=%u",
             s_pix[0], s_pix[1], s_pix[2], (unsigned)esp_get_free_heap_size(),
             (unsigned)heap_caps_get_free_size(MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT),
             (unsigned)heap_caps_get_largest_free_block(MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT),
             (unsigned)heap_caps_get_free_size(MALLOC_CAP_SPIRAM));
    return ESP_OK;
}

void app_ui_set_battery(const battery_info_t *info)
{
    if (!s_batt || !s_batt_lbl) return;

    char text[48];
    lv_color_t color = lv_color_make(74, 50, 32);

    if (!info || !info->valid) {
        /* 读不到 PMU：不显示电量条，避免误导 */
        lv_obj_add_flag(s_batt, LV_OBJ_FLAG_HIDDEN);
        return;
    }

    const char *icon;
    if (!info->present) {
        /* 未接电池：显示 USB 或空电池图标，不显示百分比 */
        icon = info->vbus ? LV_SYMBOL_USB : LV_SYMBOL_BATTERY_EMPTY;
        snprintf(text, sizeof(text), "%s", icon);
    } else if (info->vbus || info->charging) {
        /* 插着外部电源 / 充电中：电池图标 + 充电符号 + 百分比 */
        int pct = info->percent;
        if (pct >= 90) icon = LV_SYMBOL_BATTERY_FULL;
        else if (pct >= 65) icon = LV_SYMBOL_BATTERY_3;
        else if (pct >= 35) icon = LV_SYMBOL_BATTERY_2;
        else if (pct >= 15) icon = LV_SYMBOL_BATTERY_1;
        else icon = LV_SYMBOL_BATTERY_EMPTY;
        if (pct < 0) {
            snprintf(text, sizeof(text), "%s %s", icon, LV_SYMBOL_CHARGE);
        } else {
            snprintf(text, sizeof(text), "%s %s %d%%", icon, LV_SYMBOL_CHARGE, pct);
        }
        color = lv_color_make(196, 110, 30);
    } else {
        /* 电池供电：电池图标 + 百分比；低电量标红 */
        int pct = info->percent;
        if (pct >= 90) icon = LV_SYMBOL_BATTERY_FULL;
        else if (pct >= 65) icon = LV_SYMBOL_BATTERY_3;
        else if (pct >= 35) icon = LV_SYMBOL_BATTERY_2;
        else if (pct >= 15) icon = LV_SYMBOL_BATTERY_1;
        else icon = LV_SYMBOL_BATTERY_EMPTY;
        if (pct < 0) {
            snprintf(text, sizeof(text), "%s", icon);
        } else {
            snprintf(text, sizeof(text), "%s %d%%", icon, pct);
        }
        if (pct >= 0 && pct < 15) color = lv_color_make(200, 40, 40);
    }

    bsp_display_lock(-1);
    lv_obj_set_style_text_color(s_batt_lbl, color, 0);
    lv_label_set_text(s_batt_lbl, text);
    lv_obj_remove_flag(s_batt, LV_OBJ_FLAG_HIDDEN);
    bsp_display_unlock();
}

void app_ui_set_frame(ui_frame_t frame)
{
    if (s_act_on) return; /* 动作播放期间不接受常规表情切换，避免打断帧序列 */
    if ((int)frame == s_frame || !s_img || !s_pix[frame]) return;
    s_frame = (int)frame;
    bsp_display_lock(-1);
    lv_image_set_src(s_img, &s_dsc[frame]);
    bsp_display_unlock();
}

void app_ui_set_text(const char *text)
{
    if (!text || !s_lbl) return;
    char fitted[384];
    utf8_fit(fitted, sizeof(fitted), text, TXT_MAX_CHARS);
    int n = utf8_len(fitted);
    const lv_font_t *font = (n <= TXT_FONT22_MAX_CHARS) ? &ui_font_22 : &ui_font_18;
    int max_lines = (font == &ui_font_22) ? 3 : 4;
    char wrapped[640];
    soft_wrap(fitted, font, LBL_W, max_lines, wrapped, sizeof(wrapped));
    if (strcmp(s_text, wrapped) == 0) return;
    strlcpy(s_text, wrapped, sizeof(s_text));
    font_check_live("set_text"); /* 诊断：文字更新时校验字体数据（数据坏则 PSRAM 读坏） */
    bsp_display_lock(-1);
    lv_obj_set_style_text_font(s_lbl, font, 0);
    lv_obj_set_style_text_line_space(s_lbl, (font == &ui_font_22) ? 3 : 4, 0);
    lv_label_set_text(s_lbl, wrapped);
    bsp_display_unlock();
}
