#include <string.h>
#include <inttypes.h>
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "esp_log.h"
#include "esp_attr.h"
#include "esp_system.h"
#include "esp_timer.h"
#include "esp_pm.h"
#include "esp_sleep.h"
#include "esp_rtc_time.h"
#include "sdkconfig.h"

#include "sleep_diag.h"

static const char *TAG = "SLEEPDIAG";

/* 结构体放 .rtc_noinit（S3 默认在 RTC slow 内存）：
 * 上电时启动代码不清零/不初始化，内容靠 RTC 域供电保持；
 * 软件重启、USB 芯片复位、light sleep 都不丢，只有完全断电（拔电池/PMIC 关机）才丢。
 * 因此必须靠 magic 校验内容是否有效。 */
#define SLEEP_DIAG_MAGIC 0x534C5031u /* "SLP1" */

/* 唤醒源（按 esp_sleep_get_wakeup_causes() 的位判断；GPIO 再在主线里细分触摸/按键） */
enum {
    WAKE_SRC_TIMER = 0,
    WAKE_SRC_GPIO,
    WAKE_SRC_OTHER,
    WAKE_SRC_COUNT,
};

typedef struct {
    uint32_t magic;
    uint32_t boot_count;

    /* 上一次带浅睡行为的会话（不会被本次空会话冲掉） */
    uint32_t last_session_valid;   /* 1=last_* 有效 */
    uint32_t last_armed;           /* light_sleep_arm 成功次数（含 USB 延迟） */
    uint32_t last_gate_open;       /* 释放 NO_LIGHT_SLEEP 锁、真正允许浅睡的次数 */
    uint32_t last_enter;           /* 真实进入 light sleep 次数（exit 回调 slept>=500us） */
    uint32_t last_reject;          /* 进了 esp_light_sleep_start 但很快返回（slept<500us） */
    uint32_t last_enter_req_us;    /* enter 回调给的预期睡眠总时长 µs */
    uint32_t last_sleep_us;        /* 实际睡眠总时长 µs */
    uint32_t last_max_us;          /* 单次最长实际睡眠 µs */
    uint32_t last_wake[WAKE_SRC_COUNT];
    uint32_t last_wake_touch;      /* 熄屏中被触摸唤醒（主线判断，非浅睡回调口径） */
    uint32_t last_wake_key;        /* 熄屏中被 PWR/BOOT 唤醒 */
    uint32_t last_end_reason;      /* 1=正常复位/主动收尾, 2=armed 窗口内复位(含睡前/睡中), 3=掉电 */
    int64_t  last_start_rtc_us;    /* 会话开始时的 RTC 计数器（开机不归零） */
    int64_t  last_end_rtc_us;      /* 下一次开机的 RTC 计数器 */

    /* 当前会话（每次打点直接写 RTC 内存，复位瞬间也不丢） */
    uint32_t cur_armed;
    uint32_t cur_gate_open;
    uint32_t cur_enter;
    uint32_t cur_reject;
    uint32_t cur_enter_req_us;
    uint32_t cur_sleep_us;
    uint32_t cur_max_us;
    uint32_t cur_wake[WAKE_SRC_COUNT];
    uint32_t cur_wake_touch;
    uint32_t cur_wake_key;
    int64_t  cur_start_rtc_us;
    uint32_t cur_armed_at_reset;   /* 1=当前处于 armed 窗口且尚未 disarm */

    uint32_t prev_boot_reset_reason;
    uint32_t boot_reset_reason;
} sleep_diag_t;

static RTC_NOINIT_ATTR sleep_diag_t s_diag;

/* 仅 RAM：enter 回调记下预期时长，供随后的 exit 回调累加（按核分开避免双核 IDLE 互相覆盖） */
static int64_t s_expected_us[2] = {0, 0};

static bool cur_has_activity(void)
{
    return s_diag.cur_armed || s_diag.cur_gate_open || s_diag.cur_enter || s_diag.cur_reject ||
           s_diag.cur_wake_touch || s_diag.cur_wake_key;
}

static void cur_clear(void)
{
    s_diag.cur_armed = 0;
    s_diag.cur_gate_open = 0;
    s_diag.cur_enter = 0;
    s_diag.cur_reject = 0;
    s_diag.cur_enter_req_us = 0;
    s_diag.cur_sleep_us = 0;
    s_diag.cur_max_us = 0;
    memset(s_diag.cur_wake, 0, sizeof(s_diag.cur_wake));
    s_diag.cur_wake_touch = 0;
    s_diag.cur_wake_key = 0;
    s_diag.cur_start_rtc_us = 0;
    s_diag.cur_armed_at_reset = 0;
}

/* 开始一个会话：记下 RTC 起点（只在首次打点时调用） */
static void ensure_session_started(void)
{
    if (s_diag.cur_start_rtc_us == 0) {
        s_diag.cur_start_rtc_us = (int64_t)esp_rtc_get_time_us();
    }
}

/* 退出回调（IDLE 任务、vApplicationSleep 持临界区 → 不可阻塞）。
 * 不做引脚电平判断（gpio_get_level 在 flash 里），只按 RTC 唤醒原因寄存器分类；
 * 触摸/按键细分由主线在醒来后的 light sleep wake 分支里打点。 */
static esp_err_t pm_light_sleep_enter_cb(int64_t sleep_time_us, void *arg)
{
    (void)arg;
    s_expected_us[xPortGetCoreID() & 1] = sleep_time_us;
    return ESP_OK; /* 返回 ESP_OK 允许进入浅睡 */
}

static esp_err_t pm_light_sleep_exit_cb(int64_t sleep_time_us, void *arg)
{
    (void)arg;
    if (s_diag.magic != SLEEP_DIAG_MAGIC) return ESP_OK;
    if (sleep_time_us >= 500) {
        /* 真正睡着了（tickless 最小睡眠约 8ms，500us 只是余量门槛） */
        int64_t exp_us = s_expected_us[xPortGetCoreID() & 1];
        s_diag.cur_enter++;
        s_diag.cur_enter_req_us += (uint32_t)(exp_us > 0 ? exp_us : 0);
        s_diag.cur_sleep_us += (uint32_t)sleep_time_us;
        if ((uint32_t)sleep_time_us > s_diag.cur_max_us) s_diag.cur_max_us = (uint32_t)sleep_time_us;
        uint32_t cause = esp_sleep_get_wakeup_causes();
        if (cause & BIT(ESP_SLEEP_WAKEUP_GPIO)) s_diag.cur_wake[WAKE_SRC_GPIO]++;
        else if (cause & BIT(ESP_SLEEP_WAKEUP_TIMER)) s_diag.cur_wake[WAKE_SRC_TIMER]++;
        else s_diag.cur_wake[WAKE_SRC_OTHER]++;
    } else if (sleep_time_us > 0) {
        s_diag.cur_reject++;
    }
    return ESP_OK;
}

void sleep_diag_install_pm_callbacks(void)
{
#if CONFIG_PM_LIGHT_SLEEP_CALLBACKS
    static esp_pm_sleep_cbs_register_config_t cbs = {
        .enter_cb = pm_light_sleep_enter_cb,
        .exit_cb = pm_light_sleep_exit_cb,
        .enter_cb_user_arg = NULL,
        .exit_cb_user_arg = NULL,
        .enter_cb_prior = 0,
        .exit_cb_prior = 0,
    };
    esp_err_t err = esp_pm_light_sleep_register_cbs(&cbs);
    if (err == ESP_OK) {
        ESP_LOGI(TAG, "pm light sleep callbacks registered (enter/exit ground truth on)");
    } else {
        ESP_LOGW(TAG, "pm light sleep callback register failed: %s", esp_err_to_name(err));
    }
#else
    ESP_LOGW(TAG, "CONFIG_PM_LIGHT_SLEEP_CALLBACKS not enabled: 浅睡进入次数/时长将无法统计");
#endif
}

void sleep_diag_init(void)
{
    esp_reset_reason_t rst = esp_reset_reason();
    bool fresh = false;
    if (s_diag.magic != SLEEP_DIAG_MAGIC) {
        /* 上电后 RTC 内存是随机/未定义值，magic 不匹配就整体清零 */
        memset(&s_diag, 0, sizeof(s_diag));
        s_diag.magic = SLEEP_DIAG_MAGIC;
        fresh = true;
    }

    s_diag.boot_count++;
    s_diag.prev_boot_reset_reason = s_diag.boot_reset_reason;
    s_diag.boot_reset_reason = (uint32_t)rst;

    if (fresh) {
        ESP_LOGI(TAG, "fresh init (RTC 内存无有效数据：首次上电或完全掉电) reset_reason=%d", (int)rst);
    } else if (cur_has_activity()) {
        /* 上次运行留下了浅睡打点且没走到收尾（直接复位/掉电）：
         * 落盘成 last_*，结束时间就是现在开机的 RTC 计数器。 */
        s_diag.last_session_valid = 1;
        s_diag.last_armed = s_diag.cur_armed;
        s_diag.last_gate_open = s_diag.cur_gate_open;
        s_diag.last_enter = s_diag.cur_enter;
        s_diag.last_reject = s_diag.cur_reject;
        s_diag.last_enter_req_us = s_diag.cur_enter_req_us;
        s_diag.last_sleep_us = s_diag.cur_sleep_us;
        s_diag.last_max_us = s_diag.cur_max_us;
        memcpy(s_diag.last_wake, s_diag.cur_wake, sizeof(s_diag.last_wake));
        s_diag.last_wake_touch = s_diag.cur_wake_touch;
        s_diag.last_wake_key = s_diag.cur_wake_key;
        s_diag.last_start_rtc_us = s_diag.cur_start_rtc_us;
        s_diag.last_end_rtc_us = (int64_t)esp_rtc_get_time_us();
        if (rst == ESP_RST_POWERON || rst == ESP_RST_BROWNOUT) {
            s_diag.last_end_reason = 3; /* 短暂掉电/欠压复位但 RTC 内容还在 */
        } else if (s_diag.cur_armed_at_reset) {
            s_diag.last_end_reason = 2; /* 在 armed 窗口内复位（睡中/刚醒/熄屏中拔插） */
        } else {
            s_diag.last_end_reason = 1; /* 已 disarm 后正常复位 */
        }
    }

    if (s_diag.last_session_valid) {
        int64_t dur_s = 0;
        if (s_diag.last_end_rtc_us >= s_diag.last_start_rtc_us) {
            dur_s = (s_diag.last_end_rtc_us - s_diag.last_start_rtc_us) / 1000000LL;
        }
        const char *end_txt = "normal reset";
        if (s_diag.last_end_reason == 2) end_txt = "reset while armed/sleeping";
        else if (s_diag.last_end_reason == 3) end_txt = "power loss";
        ESP_LOGI(TAG,
                 "prev session: armed=%" PRIu32 " gate_open=%" PRIu32 " entered=%" PRIu32
                 " reject=%" PRIu32 " slept=%" PRIu32 "ms (max=%" PRIu32 "ms, expected=%" PRIu32 "ms)"
                 " wake[timer=%" PRIu32 " gpio=%" PRIu32 " other=%" PRIu32
                 "] touch=%" PRIu32 " key=%" PRIu32 " dur=%llds end=%s",
                 s_diag.last_armed, s_diag.last_gate_open, s_diag.last_enter, s_diag.last_reject,
                 s_diag.last_sleep_us / 1000, s_diag.last_max_us / 1000,
                 s_diag.last_enter_req_us / 1000,
                 s_diag.last_wake[WAKE_SRC_TIMER], s_diag.last_wake[WAKE_SRC_GPIO],
                 s_diag.last_wake[WAKE_SRC_OTHER], s_diag.last_wake_touch, s_diag.last_wake_key,
                 (long long)dur_s, end_txt);
        ESP_LOGI(TAG, "prev verdict: %s",
                 s_diag.last_enter > 0 ? "ENTERED light sleep (counted by PM exit callback)"
                 : (s_diag.last_gate_open > 0 ? "gate was open but NEVER slept in light sleep"
                                              : "armed only, gate kept closed (USB connected?)"));
    } else {
        ESP_LOGI(TAG, "no previous light sleep session recorded yet");
    }

    ESP_LOGI(TAG, "boot#%" PRIu32 " reset_reason=%d prev_boot_reset=%d",
             s_diag.boot_count, (int)rst, (int)s_diag.prev_boot_reset_reason);

    cur_clear();
}

void sleep_diag_note_armed(void)
{
    if (s_diag.magic != SLEEP_DIAG_MAGIC) return;
    ensure_session_started();
    s_diag.cur_armed++;
    s_diag.cur_armed_at_reset = 1;
}

void sleep_diag_note_gate_open(void)
{
    if (s_diag.magic != SLEEP_DIAG_MAGIC) return;
    ensure_session_started();
    s_diag.cur_gate_open++;
    s_diag.cur_armed_at_reset = 1;
}

void sleep_diag_note_disarmed(void)
{
    if (s_diag.magic != SLEEP_DIAG_MAGIC) return;
    s_diag.cur_armed_at_reset = 0;
    if (cur_has_activity()) ensure_session_started();
}

void sleep_diag_note_wake(bool by_key)
{
    if (s_diag.magic != SLEEP_DIAG_MAGIC) return;
    ensure_session_started();
    if (by_key) s_diag.cur_wake_key++;
    else s_diag.cur_wake_touch++;
}
