#pragma once
#include <stdbool.h>
#include "esp_err.h"

#ifdef __cplusplus
extern "C" {
#endif

typedef void (*key_input_cb_t)(void);

/*
 * 启动侧边按键检测（后台任务轮询）：
 *  - PWR 键（GPIO3，经 AXP2101 SYS_OUT 镜像，按下为高）：短按两下（双击）触发 on_double_click
 *  - BOOT 键（GPIO0，按下为低）：短按两下同样触发 on_double_click（备用）
 * 说明：PWR 长按约 6s 是 AXP2101 硬件关机，固件无法拦截；长按不参与任何逻辑。
 * 回调在按键任务上下文执行，应只做置标志这类轻量操作。
 */
esp_err_t key_input_start(key_input_cb_t on_double_click);

/*
 * 浅睡期间放慢按键轮询：自动 light sleep 真正激活（NO_LIGHT_SLEEP 锁已释放）时，
 * 按键由 GPIO 电平唤醒交给主循环处理，key_task 不需要每 10ms 醒一次把浅睡切碎；
 * 撤防（触摸/按键唤醒）后恢复 10ms 轮询。
 */
void key_input_set_slow_poll(bool slow);

#ifdef __cplusplus
}
#endif
