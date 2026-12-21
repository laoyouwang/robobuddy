#pragma once
#include "esp_err.h"

#ifdef __cplusplus
extern "C" {
#endif

#include "battery.h"

typedef enum {
    UI_FRAME_BASE = 0,
    UI_FRAME_SMILE,
    UI_FRAME_MOUTH,
} ui_frame_t;

/* 需在 bsp_display_start() 之后调用；内部会解码 3 张内嵌 JPEG 并创建 LVGL 对象 */
esp_err_t app_ui_init(void);

void app_ui_set_frame(ui_frame_t frame);
void app_ui_set_text(const char *text);
/* 更新顶部偏左的电量状态条（不可点击、不遮挡主 UI） */
void app_ui_set_battery(const battery_info_t *info);

/* 息屏/亮屏：brightness=0 即 AMOLED 完全熄屏；触摸屏幕由 UI 层自动唤醒 */
void app_ui_wake(void);
void app_ui_sleep(void);
bool app_ui_is_screen_off(void);
/* 主循环取走一次触摸标志（LVGL 线程置位） */
bool app_ui_take_touch(void);
/* 主循环取走一次触摸 GPIO 中断标志（ISR 置位；熄屏 LVGL 暂停时用于唤醒） */
bool app_ui_take_touch_irq(void);

/* 动作系统（方案 B）：每套动作 = 若干帧 + 每帧时长，帧 JPEG 内嵌 Flash，
 * 只在播放时按需解码到 PSRAM，播完或被打断即释放。
 * 非阻塞：主循环每轮调 app_ui_action_tick() 推进帧，播完自动恢复 UI_FRAME_BASE。 */
int app_ui_action_count(void);
const char *app_ui_action_name(int id);
bool app_ui_action_start(int id);
void app_ui_action_stop(void);
void app_ui_action_tick(void);
bool app_ui_action_active(void);

#ifdef __cplusplus
}
#endif
