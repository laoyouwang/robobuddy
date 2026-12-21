#include <string.h>
#include <stdio.h>
#include <stdlib.h>
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "esp_log.h"
#include "esp_wifi.h"
#include "lvgl.h"
#include "bsp/esp-bsp.h"

#include "wifi_ui.h"
#include "wifi_mgr.h"

static const char *TAG = "WUI";

extern const lv_font_t ui_font_18;
extern const lv_font_t ui_font_22;

#define SCR_W 466
#define SCR_H 466

#define COL_BG       lv_color_make(252, 238, 224)
#define COL_TEXT     lv_color_make(74, 50, 32)
#define COL_SUB      lv_color_make(140, 112, 88)
#define COL_CARD     lv_color_make(255, 248, 240)
#define COL_BORDER   lv_color_make(232, 206, 180)
#define COL_ACCENT   lv_color_make(214, 122, 58)
#define COL_KEY      lv_color_make(250, 236, 220)
#define COL_KEY_D    lv_color_make(240, 220, 198)

#define KEY(w) ((w) | LV_BUTTONMATRIX_CTRL_CLICK_TRIG | LV_BUTTONMATRIX_CTRL_NO_REPEAT)

typedef enum {
    ST_LIST = 0,
    ST_SSID,
    ST_PASS,
    ST_CONNECT,
    ST_RESULT,
} prov_state_t;

typedef enum {
    ACT_NONE = 0,
    ACT_SCAN,
    ACT_CONNECT,
    ACT_BACK_LIST,
    ACT_CANCEL,
    ACT_SHOW_PASS, /* 选好 SSID（列表或手动输入）后切到密码页 */
} prov_action_t;

static const char * const kb_map_lc[] = {
    "q", "w", "e", "r", "t", "y", "\n",
    "u", "i", "o", "p", "大写", "删除", "\n",
    "a", "s", "d", "f", "g", "h", "\n",
    "j", "k", "l", "z", "x", "c", "\n",
    "v", "b", "n", "m", "数字", "空格", "\n",
    "确定", "取消", ""
};
static const lv_buttonmatrix_ctrl_t kb_ctrl_lc[] = {
    KEY(1), KEY(1), KEY(1), KEY(1), KEY(1), KEY(1),
    KEY(1), KEY(1), KEY(1), KEY(1), KEY(1), KEY(1),
    KEY(1), KEY(1), KEY(1), KEY(1), KEY(1), KEY(1),
    KEY(1), KEY(1), KEY(1), KEY(1), KEY(1), KEY(1),
    KEY(1), KEY(1), KEY(1), KEY(1), KEY(1), KEY(1),
    KEY(3), KEY(3)
};
static const char * const kb_map_uc[] = {
    "Q", "W", "E", "R", "T", "Y", "\n",
    "U", "I", "O", "P", "小写", "删除", "\n",
    "A", "S", "D", "F", "G", "H", "\n",
    "J", "K", "L", "Z", "X", "C", "\n",
    "V", "B", "N", "M", "数字", "空格", "\n",
    "确定", "取消", ""
};
static const lv_buttonmatrix_ctrl_t kb_ctrl_uc[] = {
    KEY(1), KEY(1), KEY(1), KEY(1), KEY(1), KEY(1),
    KEY(1), KEY(1), KEY(1), KEY(1), KEY(1), KEY(1),
    KEY(1), KEY(1), KEY(1), KEY(1), KEY(1), KEY(1),
    KEY(1), KEY(1), KEY(1), KEY(1), KEY(1), KEY(1),
    KEY(1), KEY(1), KEY(1), KEY(1), KEY(1), KEY(1),
    KEY(3), KEY(3)
};
static const char * const kb_map_num[] = {
    "1", "2", "3", "4", "5", "6", "\n",
    "7", "8", "9", "0", "-", "_", "\n",
    "@", ".", ",", "!", "?", "#", "\n",
    "$", "%", "&", "*", "/", ":", "\n",
    "+", "=", "大写", "字母", "空格", "删除", "\n",
    "确定", "取消", ""
};
static const lv_buttonmatrix_ctrl_t kb_ctrl_num[] = {
    KEY(1), KEY(1), KEY(1), KEY(1), KEY(1), KEY(1),
    KEY(1), KEY(1), KEY(1), KEY(1), KEY(1), KEY(1),
    KEY(1), KEY(1), KEY(1), KEY(1), KEY(1), KEY(1),
    KEY(1), KEY(1), KEY(1), KEY(1), KEY(1), KEY(1),
    KEY(1), KEY(1), KEY(1), KEY(1), KEY(1), KEY(1),
    KEY(3), KEY(3)
};

typedef struct {
    prov_state_t state;
    prov_action_t action;
    bool done;
    bool ok;
    bool kb_upper;
    bool kb_num;
    bool kb_ssid; /* 键盘当前用于输入 SSID（非密码） */
    bool pwd_show; /* 密码页右侧“显示/隐藏”当前为明文 */
    bool allow_cancel;
    bool cancelled;
    char ssid[33];
    char pass[65];
    char err[96];
    wifi_ap_record_t aps[16];
    int ap_count;
    lv_obj_t *root;
    lv_obj_t *list_cont;
    lv_obj_t *ta;
    lv_obj_t *eye_btn;
    lv_obj_t *eye_lbl;
    lv_obj_t *kb;
    lv_obj_t *spinner;
} prov_ctx_t;

static prov_ctx_t s_ctx;

static void ui_show_list(void);
static void ui_show_ssid(void);
static void ui_show_pass(void);
static void ui_show_connect(void);
static void ui_show_result(void);
static void ui_update_kb(void);

static lv_obj_t *make_label(lv_obj_t *parent, const char *txt, const lv_font_t *font, lv_color_t color)
{
    lv_obj_t *l = lv_label_create(parent);
    lv_label_set_text(l, txt);
    lv_obj_set_style_text_font(l, font, 0);
    lv_obj_set_style_text_color(l, color, 0);
    return l;
}

static lv_obj_t *make_btn(lv_obj_t *parent, const char *txt, int w, int h,
                          lv_event_cb_t cb, void *ud)
{
    lv_obj_t *b = lv_button_create(parent);
    lv_obj_remove_flag(b, LV_OBJ_FLAG_SCROLLABLE);
    lv_obj_set_size(b, w, h);
    lv_obj_set_style_radius(b, 18, 0);
    lv_obj_set_style_bg_color(b, COL_ACCENT, 0);
    lv_obj_set_style_bg_opa(b, LV_OPA_COVER, 0);
    lv_obj_set_style_border_width(b, 0, 0);
    lv_obj_set_style_shadow_width(b, 0, 0);
    lv_obj_set_style_pad_all(b, 4, 0);
    if (cb) lv_obj_add_event_cb(b, cb, LV_EVENT_CLICKED, ud);
    lv_obj_t *l = make_label(b, txt, &ui_font_22, lv_color_white());
    lv_obj_center(l);
    return b;
}

static lv_obj_t *make_plain_btn(lv_obj_t *parent, const char *txt, int w, int h,
                                lv_event_cb_t cb, void *ud)
{
    lv_obj_t *b = lv_button_create(parent);
    lv_obj_remove_flag(b, LV_OBJ_FLAG_SCROLLABLE);
    lv_obj_set_size(b, w, h);
    lv_obj_set_style_radius(b, 18, 0);
    lv_obj_set_style_bg_color(b, COL_CARD, 0);
    lv_obj_set_style_bg_opa(b, LV_OPA_COVER, 0);
    lv_obj_set_style_border_width(b, 1, 0);
    lv_obj_set_style_border_color(b, COL_BORDER, 0);
    lv_obj_set_style_shadow_width(b, 0, 0);
    lv_obj_set_style_pad_all(b, 4, 0);
    if (cb) lv_obj_add_event_cb(b, cb, LV_EVENT_CLICKED, ud);
    lv_obj_t *l = make_label(b, txt, &ui_font_18, COL_TEXT);
    lv_obj_center(l);
    return b;
}

static void clear_root(void)
{
    if (s_ctx.root) lv_obj_clean(s_ctx.root);
    s_ctx.list_cont = NULL;
    s_ctx.ta = NULL;
    s_ctx.eye_btn = NULL;
    s_ctx.eye_lbl = NULL;
    s_ctx.kb = NULL;
    s_ctx.spinner = NULL;
}

static void make_title(const char *txt)
{
    lv_obj_t *l = make_label(s_ctx.root, txt, &ui_font_22, COL_TEXT);
    lv_label_set_long_mode(l, LV_LABEL_LONG_MODE_DOTS);
    lv_obj_set_width(l, 300);
    lv_obj_set_style_text_align(l, LV_TEXT_ALIGN_CENTER, 0);
    lv_obj_align(l, LV_ALIGN_TOP_MID, 0, 40);
}

static void on_ap_clicked(lv_event_t *e)
{
    int idx = (int)(intptr_t)lv_event_get_user_data(e);
    if (idx < 0 || idx >= s_ctx.ap_count) return;
    strlcpy(s_ctx.ssid, (const char *)s_ctx.aps[idx].ssid, sizeof(s_ctx.ssid));
    if (s_ctx.aps[idx].authmode == WIFI_AUTH_OPEN) {
        s_ctx.pass[0] = '\0';
        s_ctx.action = ACT_CONNECT;
    } else {
        s_ctx.pass[0] = '\0';
        s_ctx.action = ACT_SHOW_PASS;
    }
}

static void on_refresh(lv_event_t *e)
{
    (void)e;
    s_ctx.action = ACT_SCAN;
}

static void on_manual(lv_event_t *e)
{
    (void)e;
    if (s_ctx.state == ST_LIST) ui_show_ssid();
}

static void on_cancel(lv_event_t *e)
{
    (void)e;
    s_ctx.action = ACT_CANCEL;
}

static void ui_show_list(void)
{
    s_ctx.state = ST_LIST;
    clear_root();
    make_title("选择 WiFi");

    /* 扫描结果数量提示：让用户知道扫到了几个（环境里可见 2.4G 可能很少） */
    char cnt_txt[40];
    if (s_ctx.ap_count > 0) {
        snprintf(cnt_txt, sizeof(cnt_txt), "找到 %d 个网络", s_ctx.ap_count);
    } else {
        cnt_txt[0] = '\0';
    }
    if (cnt_txt[0]) {
        lv_obj_t *cl = make_label(s_ctx.root, cnt_txt, &ui_font_18, COL_SUB);
        lv_obj_align(cl, LV_ALIGN_TOP_MID, 0, 68);
    }

    s_ctx.list_cont = lv_obj_create(s_ctx.root);
    lv_obj_set_scrollbar_mode(s_ctx.list_cont, LV_SCROLLBAR_MODE_OFF);
    lv_obj_set_size(s_ctx.list_cont, 300, 220);
    lv_obj_align(s_ctx.list_cont, LV_ALIGN_TOP_MID, 0, 94);
    lv_obj_set_style_bg_opa(s_ctx.list_cont, LV_OPA_TRANSP, 0);
    lv_obj_set_style_border_width(s_ctx.list_cont, 0, 0);
    lv_obj_set_style_pad_all(s_ctx.list_cont, 0, 0);
    lv_obj_set_style_pad_row(s_ctx.list_cont, 6, 0);
    lv_obj_set_flex_flow(s_ctx.list_cont, LV_FLEX_FLOW_COLUMN);
    lv_obj_set_scroll_dir(s_ctx.list_cont, LV_DIR_VER);

    for (int i = 0; i < s_ctx.ap_count; i++) {
        lv_obj_t *b = lv_button_create(s_ctx.list_cont);
        lv_obj_remove_flag(b, LV_OBJ_FLAG_SCROLLABLE);
        lv_obj_set_size(b, 292, 42);
        lv_obj_set_style_radius(b, 16, 0);
        lv_obj_set_style_bg_color(b, COL_CARD, 0);
        lv_obj_set_style_bg_opa(b, LV_OPA_COVER, 0);
        lv_obj_set_style_border_width(b, 1, 0);
        lv_obj_set_style_border_color(b, COL_BORDER, 0);
        lv_obj_set_style_shadow_width(b, 0, 0);
        lv_obj_set_style_pad_left(b, 14, 0);
        lv_obj_set_style_pad_right(b, 14, 0);
        lv_obj_set_style_pad_top(b, 0, 0);
        lv_obj_set_style_pad_bottom(b, 0, 0);
        lv_obj_add_event_cb(b, on_ap_clicked, LV_EVENT_CLICKED, (void *)(intptr_t)i);

        lv_obj_t *l = make_label(b, (const char *)s_ctx.aps[i].ssid, &ui_font_18, COL_TEXT);
        lv_label_set_long_mode(l, LV_LABEL_LONG_MODE_DOTS);
        lv_obj_set_width(l, 218);
        lv_obj_align(l, LV_ALIGN_LEFT_MID, 0, 0);

        const char *sig = (s_ctx.aps[i].rssi > -60) ? "强" :
                          (s_ctx.aps[i].rssi > -75) ? "中" : "弱";
        lv_obj_t *sl = make_label(b, sig, &ui_font_18, COL_SUB);
        lv_obj_align(sl, LV_ALIGN_RIGHT_MID, 0, 0);
    }
    if (s_ctx.ap_count == 0) {
        lv_obj_t *l = make_label(s_ctx.list_cont, "没找到网络", &ui_font_18, COL_SUB);
        lv_obj_set_width(l, 292);
        lv_obj_set_style_text_align(l, LV_TEXT_ALIGN_CENTER, 0);
    }

    if (s_ctx.allow_cancel) {
        lv_obj_t *back = make_plain_btn(s_ctx.root, "返回", 96, 42, on_cancel, NULL);
        lv_obj_align(back, LV_ALIGN_BOTTOM_MID, -98, -54);
        lv_obj_t *manual = make_plain_btn(s_ctx.root, "手动输入", 96, 42, on_manual, NULL);
        lv_obj_align(manual, LV_ALIGN_BOTTOM_MID, 0, -54);
        lv_obj_t *refresh = make_plain_btn(s_ctx.root, "刷新", 96, 42, on_refresh, NULL);
        lv_obj_align(refresh, LV_ALIGN_BOTTOM_MID, 98, -54);
    } else {
        lv_obj_t *manual = make_plain_btn(s_ctx.root, "手动输入", 130, 42, on_manual, NULL);
        lv_obj_align(manual, LV_ALIGN_BOTTOM_MID, -68, -54);
        lv_obj_t *refresh = make_plain_btn(s_ctx.root, "刷新", 130, 42, on_refresh, NULL);
        lv_obj_align(refresh, LV_ALIGN_BOTTOM_MID, 68, -54);
    }
}

static void kb_event_cb(lv_event_t *e);
static void on_pwd_eye(lv_event_t *e);

static void on_pwd_eye(lv_event_t *e)
{
    (void)e;
    if (!s_ctx.ta) return;
    s_ctx.pwd_show = !s_ctx.pwd_show;
    /* password_mode=false → 显示明文；true → 显示 *。明文由 LVGL 的 pwd_tmp 保存 */
    lv_textarea_set_password_mode(s_ctx.ta, !s_ctx.pwd_show);
    if (s_ctx.eye_lbl) {
        lv_label_set_text(s_ctx.eye_lbl, s_ctx.pwd_show ? "隐藏" : "显示");
        lv_obj_set_style_text_color(s_ctx.eye_lbl,
                                    s_ctx.pwd_show ? COL_ACCENT : COL_SUB, 0);
    }
}

/* 创建输入框 + 键盘（SSID 与密码共用）；ssid_mode=true 时明文输入网络名 */
static void ui_show_input(bool ssid_mode)
{
    s_ctx.state = ssid_mode ? ST_SSID : ST_PASS;
    s_ctx.kb_ssid = ssid_mode;
    s_ctx.pwd_show = false;
    clear_root();
    make_title(ssid_mode ? "输入网络名" : s_ctx.ssid);

    lv_obj_t *box = lv_obj_create(s_ctx.root);
    lv_obj_remove_flag(box, LV_OBJ_FLAG_SCROLLABLE);
    lv_obj_set_size(box, 292, 46);
    lv_obj_align(box, LV_ALIGN_TOP_MID, 0, 76);
    lv_obj_set_style_radius(box, 14, 0);
    lv_obj_set_style_bg_color(box, COL_CARD, 0);
    lv_obj_set_style_bg_opa(box, LV_OPA_COVER, 0);
    lv_obj_set_style_border_width(box, 1, 0);
    lv_obj_set_style_border_color(box, COL_BORDER, 0);
    lv_obj_set_style_pad_left(box, 8, 0);
    lv_obj_set_style_pad_right(box, 8, 0);
    lv_obj_set_style_pad_top(box, 4, 0);
    lv_obj_set_style_pad_bottom(box, 4, 0);

    s_ctx.ta = lv_textarea_create(box);
    if (!ssid_mode) {
        /* 密码页右侧留出“显示/隐藏”按钮位置 */
        lv_obj_set_size(s_ctx.ta, 230, 36);
        lv_obj_align(s_ctx.ta, LV_ALIGN_LEFT_MID, 0, 0);
    } else {
        lv_obj_set_size(s_ctx.ta, 270, 36);
        lv_obj_center(s_ctx.ta);
    }
    lv_textarea_set_one_line(s_ctx.ta, true);
    if (!ssid_mode) {
        lv_textarea_set_password_mode(s_ctx.ta, true);
        lv_textarea_set_password_bullet(s_ctx.ta, "*");
        lv_textarea_set_max_length(s_ctx.ta, 63);
        lv_textarea_set_placeholder_text(s_ctx.ta, "输入密码");
    } else {
        lv_textarea_set_password_mode(s_ctx.ta, false);
        lv_textarea_set_max_length(s_ctx.ta, 32);
        lv_textarea_set_placeholder_text(s_ctx.ta, "输入网络名");
    }
    lv_obj_set_style_text_font(s_ctx.ta, &ui_font_18, 0);
    lv_obj_set_style_text_color(s_ctx.ta, COL_TEXT, 0);
    lv_obj_set_style_bg_opa(s_ctx.ta, LV_OPA_TRANSP, 0);
    lv_obj_set_style_border_width(s_ctx.ta, 0, 0);
    lv_obj_set_style_pad_top(s_ctx.ta, 6, 0);
    lv_obj_set_style_pad_bottom(s_ctx.ta, 6, 0);

    if (!ssid_mode) {
        /* 眼睛按钮：切换密码明文 / 密文（LVGL 内部用 pwd_tmp 保存明文，来回切不丢内容） */
        s_ctx.eye_btn = lv_button_create(box);
        lv_obj_remove_flag(s_ctx.eye_btn, LV_OBJ_FLAG_SCROLLABLE);
        lv_obj_set_size(s_ctx.eye_btn, 44, 36);
        lv_obj_align(s_ctx.eye_btn, LV_ALIGN_RIGHT_MID, 0, 0);
        lv_obj_set_style_radius(s_ctx.eye_btn, 10, 0);
        lv_obj_set_style_bg_opa(s_ctx.eye_btn, LV_OPA_TRANSP, 0);
        lv_obj_set_style_bg_color(s_ctx.eye_btn, COL_KEY_D, LV_STATE_PRESSED);
        lv_obj_set_style_bg_opa(s_ctx.eye_btn, LV_OPA_COVER, LV_STATE_PRESSED);
        lv_obj_set_style_border_width(s_ctx.eye_btn, 0, 0);
        lv_obj_set_style_shadow_width(s_ctx.eye_btn, 0, 0);
        lv_obj_set_style_pad_all(s_ctx.eye_btn, 0, 0);
        lv_obj_add_event_cb(s_ctx.eye_btn, on_pwd_eye, LV_EVENT_CLICKED, NULL);
        s_ctx.eye_lbl = make_label(s_ctx.eye_btn, "显示", &ui_font_18, COL_SUB);
        lv_obj_center(s_ctx.eye_lbl);
    }

    s_ctx.kb = lv_buttonmatrix_create(s_ctx.root);
    lv_obj_remove_flag(s_ctx.kb, LV_OBJ_FLAG_SCROLLABLE);
    lv_obj_set_size(s_ctx.kb, 278, 254);
    lv_obj_align(s_ctx.kb, LV_ALIGN_BOTTOM_MID, 0, -52);
    lv_obj_set_style_pad_all(s_ctx.kb, 3, 0);
    lv_obj_set_style_pad_row(s_ctx.kb, 4, 0);
    lv_obj_set_style_pad_column(s_ctx.kb, 4, 0);
    lv_obj_set_style_bg_opa(s_ctx.kb, LV_OPA_TRANSP, 0);
    lv_obj_set_style_border_width(s_ctx.kb, 0, 0);
    lv_obj_set_style_radius(s_ctx.kb, 10, LV_PART_ITEMS);
    lv_obj_set_style_bg_color(s_ctx.kb, COL_KEY, LV_PART_ITEMS);
    lv_obj_set_style_bg_opa(s_ctx.kb, LV_OPA_COVER, LV_PART_ITEMS);
    lv_obj_set_style_bg_color(s_ctx.kb, COL_KEY_D, LV_PART_ITEMS | LV_STATE_PRESSED);
    lv_obj_set_style_border_width(s_ctx.kb, 1, LV_PART_ITEMS);
    lv_obj_set_style_border_color(s_ctx.kb, COL_BORDER, LV_PART_ITEMS);
    lv_obj_set_style_text_color(s_ctx.kb, COL_TEXT, LV_PART_ITEMS);
    lv_obj_set_style_text_font(s_ctx.kb, &ui_font_18, LV_PART_ITEMS);
    lv_obj_set_style_text_align(s_ctx.kb, LV_TEXT_ALIGN_CENTER, LV_PART_ITEMS);
    s_ctx.kb_upper = false;
    s_ctx.kb_num = false;
    ui_update_kb();
    lv_obj_add_event_cb(s_ctx.kb, kb_event_cb, LV_EVENT_VALUE_CHANGED, NULL);
}

static void ui_show_ssid(void)
{
    ui_show_input(true);
}

static void ui_show_pass(void)
{
    ui_show_input(false);
}

static void ui_update_kb(void)
{
    if (!s_ctx.kb) return;
    if (s_ctx.kb_num) {
        lv_buttonmatrix_set_map(s_ctx.kb, kb_map_num);
        lv_buttonmatrix_set_ctrl_map(s_ctx.kb, kb_ctrl_num);
    } else if (s_ctx.kb_upper) {
        lv_buttonmatrix_set_map(s_ctx.kb, kb_map_uc);
        lv_buttonmatrix_set_ctrl_map(s_ctx.kb, kb_ctrl_uc);
    } else {
        lv_buttonmatrix_set_map(s_ctx.kb, kb_map_lc);
        lv_buttonmatrix_set_ctrl_map(s_ctx.kb, kb_ctrl_lc);
    }
}

static void kb_event_cb(lv_event_t *e)
{
    (void)e;
    if (!s_ctx.kb) return;
    uint32_t id = lv_buttonmatrix_get_selected_button(s_ctx.kb);
    if (id == LV_BUTTONMATRIX_BUTTON_NONE) return;
    const char *t = lv_buttonmatrix_get_button_text(s_ctx.kb, id);
    if (!t) return;

    if (strcmp(t, "大写") == 0) {
        s_ctx.kb_upper = true;
        s_ctx.kb_num = false;
        ui_update_kb();
        return;
    }
    if (strcmp(t, "小写") == 0) {
        s_ctx.kb_upper = false;
        s_ctx.kb_num = false;
        ui_update_kb();
        return;
    }
    if (strcmp(t, "数字") == 0) {
        s_ctx.kb_num = true;
        s_ctx.kb_upper = false;
        ui_update_kb();
        return;
    }
    if (strcmp(t, "字母") == 0) {
        s_ctx.kb_num = false;
        s_ctx.kb_upper = false;
        ui_update_kb();
        return;
    }
    if (strcmp(t, "删除") == 0) {
        if (s_ctx.ta) lv_textarea_delete_char(s_ctx.ta);
        return;
    }
    if (strcmp(t, "空格") == 0) {
        if (s_ctx.ta) lv_textarea_add_char(s_ctx.ta, ' ');
        return;
    }
    if (strcmp(t, "确定") == 0) {
        if (s_ctx.kb_ssid) {
            /* 手动输入 SSID：空名字不提交，留在当前页 */
            if (s_ctx.ta) {
                const char *txt = lv_textarea_get_text(s_ctx.ta);
                if (txt && txt[0]) {
                    strlcpy(s_ctx.ssid, txt, sizeof(s_ctx.ssid));
                    s_ctx.pass[0] = '\0';
                    s_ctx.action = ACT_SHOW_PASS;
                }
            }
            return;
        }
        if (s_ctx.ta) {
            const char *txt = lv_textarea_get_text(s_ctx.ta);
            strlcpy(s_ctx.pass, txt ? txt : "", sizeof(s_ctx.pass));
        }
        s_ctx.action = ACT_CONNECT;
        return;
    }
    if (strcmp(t, "取消") == 0) {
        s_ctx.action = ACT_BACK_LIST;
        return;
    }
    if (s_ctx.ta) lv_textarea_add_text(s_ctx.ta, t);
}

static void ui_show_connect(void)
{
    s_ctx.state = ST_CONNECT;
    clear_root();

    s_ctx.spinner = lv_spinner_create(s_ctx.root);
    lv_obj_set_size(s_ctx.spinner, 54, 54);
    lv_obj_align(s_ctx.spinner, LV_ALIGN_CENTER, 0, -40);
    lv_obj_set_style_arc_width(s_ctx.spinner, 6, LV_PART_MAIN);
    lv_obj_set_style_arc_color(s_ctx.spinner, COL_KEY_D, LV_PART_MAIN);
    lv_obj_set_style_arc_width(s_ctx.spinner, 6, LV_PART_INDICATOR);
    lv_obj_set_style_arc_color(s_ctx.spinner, COL_ACCENT, LV_PART_INDICATOR);
    lv_spinner_set_anim_params(s_ctx.spinner, 1000, 200);

    lv_obj_t *l = make_label(s_ctx.root, "正在连接…", &ui_font_22, COL_TEXT);
    lv_obj_align(l, LV_ALIGN_CENTER, 0, 22);

    lv_obj_t *s = make_label(s_ctx.root, s_ctx.ssid, &ui_font_18, COL_SUB);
    lv_label_set_long_mode(s, LV_LABEL_LONG_MODE_DOTS);
    lv_obj_set_width(s, 280);
    lv_obj_set_style_text_align(s, LV_TEXT_ALIGN_CENTER, 0);
    lv_obj_align(s, LV_ALIGN_CENTER, 0, 52);
}

static void on_retry(lv_event_t *e)
{
    (void)e;
    s_ctx.action = ACT_CONNECT;
}

static void on_result_back(lv_event_t *e)
{
    (void)e;
    s_ctx.action = ACT_BACK_LIST;
}

static void ui_show_result(void)
{
    s_ctx.state = ST_RESULT;
    clear_root();
    lv_obj_t *l = make_label(s_ctx.root, "连接失败", &ui_font_22, COL_TEXT);
    lv_obj_align(l, LV_ALIGN_TOP_MID, 0, 88);

    lv_obj_t *msg = make_label(s_ctx.root, s_ctx.err, &ui_font_18, COL_SUB);
    lv_obj_set_width(msg, 300);
    lv_label_set_long_mode(msg, LV_LABEL_LONG_MODE_WRAP);
    lv_obj_set_style_text_align(msg, LV_TEXT_ALIGN_CENTER, 0);
    lv_obj_set_style_text_line_space(msg, 4, 0);
    lv_obj_align(msg, LV_ALIGN_TOP_MID, 0, 132);

    lv_obj_t *retry = make_btn(s_ctx.root, "重试", 150, 46, on_retry, NULL);
    lv_obj_align(retry, LV_ALIGN_CENTER, 0, 36);
    lv_obj_t *back = make_plain_btn(s_ctx.root, "重选网络", 150, 46, on_result_back, NULL);
    lv_obj_align(back, LV_ALIGN_CENTER, 0, 94);
}

static const char *reason_text(int reason)
{
    switch (reason) {
    case WIFI_REASON_AUTH_FAIL:
    case WIFI_REASON_4WAY_HANDSHAKE_TIMEOUT:
    case WIFI_REASON_AUTH_EXPIRE:
    case WIFI_REASON_HANDSHAKE_TIMEOUT:
        return "密码不对，请再试一次";
    case WIFI_REASON_NO_AP_FOUND:
    case WIFI_REASON_NO_AP_FOUND_W_COMPATIBLE_SECURITY:
    case WIFI_REASON_NO_AP_FOUND_IN_AUTHMODE_THRESHOLD:
    case WIFI_REASON_NO_AP_FOUND_IN_RSSI_THRESHOLD:
        return "没找到这个网络，请刷新后重试";
    default:
        return "连接失败，信号太弱或超时，请重试";
    }
}

static void do_scan(void)
{
    wifi_ap_record_t *aps = NULL;
    int n = wifi_mgr_scan(&aps);
    int cnt = (n > 16) ? 16 : n;
    ESP_LOGI(TAG, "scan raw n=%d", n);
    for (int i = 0; i < cnt; i++) {
        ESP_LOGI(TAG, "  ap[%d] '%s' rssi=%d auth=%d", i, (char *)aps[i].ssid, aps[i].rssi, (int)aps[i].authmode);
    }
    bsp_display_lock(-1);
    s_ctx.ap_count = cnt;
    if (aps && cnt > 0) {
        memcpy(s_ctx.aps, aps, sizeof(wifi_ap_record_t) * (size_t)cnt);
    }
    if (s_ctx.state == ST_LIST) ui_show_list();
    bsp_display_unlock();
    free(aps);
    ESP_LOGI(TAG, "scan done: %d ap(s)", cnt);
}

esp_err_t wifi_ui_run(bool allow_cancel)
{
    memset(&s_ctx, 0, sizeof(s_ctx));
    s_ctx.state = ST_LIST;
    s_ctx.allow_cancel = allow_cancel;

    bsp_display_lock(-1);
    lv_obj_t *scr = lv_screen_active();
    s_ctx.root = lv_obj_create(scr);
    lv_obj_remove_flag(s_ctx.root, LV_OBJ_FLAG_SCROLLABLE);
    lv_obj_set_size(s_ctx.root, SCR_W, SCR_H);
    lv_obj_set_pos(s_ctx.root, 0, 0);
    lv_obj_set_style_bg_color(s_ctx.root, COL_BG, 0);
    lv_obj_set_style_bg_opa(s_ctx.root, LV_OPA_COVER, 0);
    lv_obj_set_style_border_width(s_ctx.root, 0, 0);
    lv_obj_set_style_pad_all(s_ctx.root, 0, 0);
    lv_obj_set_style_radius(s_ctx.root, 0, 0);
    bsp_display_unlock();

    do_scan();

    while (!s_ctx.done) {
        prov_action_t act = ACT_NONE;
        bsp_display_lock(-1);
        act = s_ctx.action;
        s_ctx.action = ACT_NONE;
        if (act == ACT_BACK_LIST && (s_ctx.state == ST_PASS || s_ctx.state == ST_SSID)) {
            ui_show_list();
            act = ACT_NONE;
        }
        bsp_display_unlock();

        if (act == ACT_SHOW_PASS) {
            bsp_display_lock(-1);
            ui_show_pass();
            bsp_display_unlock();
        } else if (act == ACT_SCAN) {
            do_scan();
        } else if (act == ACT_CANCEL) {
            s_ctx.cancelled = true;
            s_ctx.done = true;
        } else if (act == ACT_BACK_LIST) {
            bsp_display_lock(-1);
            ui_show_list();
            bsp_display_unlock();
        } else if (act == ACT_CONNECT) {
            bsp_display_lock(-1);
            ui_show_connect();
            bsp_display_unlock();

            int reason = -1;
            esp_err_t err = wifi_mgr_connect(s_ctx.ssid, s_ctx.pass, &reason);
            if (err == ESP_OK) {
                wifi_mgr_save_creds(s_ctx.ssid, s_ctx.pass);
                bsp_display_lock(-1);
                clear_root();
                lv_obj_t *l = make_label(s_ctx.root, "连接成功", &ui_font_22, COL_TEXT);
                lv_obj_align(l, LV_ALIGN_CENTER, 0, 0);
                bsp_display_unlock();
                vTaskDelay(pdMS_TO_TICKS(700));
                s_ctx.ok = true;
                s_ctx.done = true;
            } else {
                strlcpy(s_ctx.err, reason_text(reason), sizeof(s_ctx.err));
                bsp_display_lock(-1);
                ui_show_result();
                bsp_display_unlock();
            }
        }
        vTaskDelay(pdMS_TO_TICKS(20));
    }

    bsp_display_lock(-1);
    if (s_ctx.root) {
        lv_obj_delete(s_ctx.root);
        s_ctx.root = NULL;
    }
    bsp_display_unlock();
    if (s_ctx.cancelled) return ESP_ERR_INVALID_STATE;
    return s_ctx.ok ? ESP_OK : ESP_FAIL;
}
