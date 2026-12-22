#pragma once
#include <stdbool.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

/*
 * 浅睡诊断（RTC_NOINIT 持久化）：
 *  - 在 RTC 内存里保存一份带 magic 的统计结构，软件/USB 复位和浅睡后内容保留（只有完全掉电才丢）；
 *  - 每次开机打印“上一次运行”的浅睡情况：是否武装过、是否真的进过 light sleep、
 *    进入次数 / 累计时长 / 平均与最长单次时长 / 唤醒原因细分 / 睡眠时长直方图 / 唤醒间隔直方图，
 *    并保留最近一次有浅睡行为的会话，避免一次空会话把结果冲掉；
 *  - 真实进入浅睡由 esp_pm 的 enter/exit 回调统计（需 CONFIG_PM_LIGHT_SLEEP_CALLBACKS）；
 *  - 计数器均为 uint64_t，不会回绕溢出。
 */
void sleep_diag_init(void);

/* 注册 esp_pm light sleep enter/exit 回调（在 esp_pm_configure 之后调用） */
void sleep_diag_install_pm_callbacks(void);

/* 主流程打点 */
void sleep_diag_note_armed(void);      /* light_sleep_arm 配好唤醒源并进入 armed */
void sleep_diag_note_gate_open(void);  /* NO_LIGHT_SLEEP 锁释放，真正允许自动浅睡 */
void sleep_diag_note_disarmed(void);   /* light_sleep_disarm 撤防 */
void sleep_diag_note_wake(bool by_key);/* 熄屏/武装期间被触摸或按键唤醒 */

/* 运行中打印当前会话的浅睡统计快照（串口观测用，不落盘） */
void sleep_diag_snapshot(void);

#ifdef __cplusplus
}
#endif
