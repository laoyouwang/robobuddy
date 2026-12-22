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
#define SLEEP_DIAG_MAGIC 0x534C5032u /* "SLP2"（v2：uint64 计数器 + 直方图 + 唤醒原因细分） */

/* 唤醒原因（exit 回调按 esp_sleep_get_wakeup_causes() 的位判断，必须在中断上下文可调）：
 * GPIO / TIMER 直接分列；WIFI、UNDEFINED（多为未真正入睡的失败调用）、其余各一列。 */
enum {
    WAKE_SRC_TIMER = 0,
    WAKE_SRC_GPIO,
    WAKE_SRC_WIFI,
    WAKE_SRC_UNDEF,
    WAKE_SRC_OTHER,
    WAKE_SRC_COUNT,
};

/* 单次实际睡眠时长直方图（µs 上界，最后一桶为兜底） */
static const uint32_t k_dur_buckets[] = {
    1000,        /* <1ms   */
    5000,        /* <5ms   */
    10000,       /* <10ms  */
    25000,       /* <25ms  */
    50000,       /* <50ms  */
    100000,      /* <100ms */
    1000000,     /* <1s    */
};
#define DUR_BUCKETS (sizeof(k_dur_buckets) / sizeof(k_dur_buckets[0]) + 1) /* 8 */

/* 相邻两次“真正睡着”之间的唤醒间隔直方图（µs 上界）。
 * 间隔小 = 有东西频繁把 CPU 弄醒；间隔分布直接暴露碎片源。 */
static const uint32_t k_gap_buckets[] = {
    1000,        /* <1ms   */
    5000,        /* <5ms   */
    10000,       /* <10ms  */
    50000,       /* <50ms  */
    100000,      /* <100ms */
    500000,      /* <500ms */
};
#define GAP_BUCKETS (sizeof(k_gap_buckets) / sizeof(k_gap_buckets[0]) + 1) /* 7 */

typedef struct {
    uint32_t magic;
    uint32_t boot_count;

    /* 上一次带浅睡行为的会话（不会被本次空会话冲掉） */
    uint32_t last_session_valid;   /* 1=last_* 有效 */
    uint32_t last_armed;           /* light_sleep_arm 成功次数（含 USB 延迟） */
    uint32_t last_gate_open;       /* 释放 NO_LIGHT_SLEEP 锁、真正允许浅睡的次数 */
    uint32_t last_reject;          /* 进了 esp_light_sleep_start 但很快返回（slept<500us） */
    uint32_t last_wake_touch;      /* 熄屏中被触摸唤醒（主线判断，非浅睡回调口径） */
    uint32_t last_wake_key;        /* 熄屏中被 PWR/BOOT 唤醒 */
    uint32_t last_end_reason;      /* 1=正常复位/主动收尾, 2=armed 窗口内复位(含睡前/睡中), 3=掉电 */
    int64_t  last_start_rtc_us;    /* 会话开始时的 RTC 计数器（开机不归零） */
    int64_t  last_end_rtc_us;      /* 下一次开机的 RTC 计数器 */

    uint64_t last_enter;           /* 真实进入 light sleep 次数（exit 回调 slept>=500us） */
    uint64_t last_sleep_us;        /* 实际睡眠总时长 µs */
    uint64_t last_max_us;          /* 单次最长实际睡眠 µs */
    uint64_t last_wake[WAKE_SRC_COUNT];
    uint64_t last_dur_hist[DUR_BUCKETS];
    uint64_t last_gap_hist[GAP_BUCKETS];

    /* 当前会话（每次打点直接写 RTC 内存，复位瞬间也不丢） */
    uint32_t cur_armed;
    uint32_t cur_gate_open;
    uint32_t cur_reject;
    uint32_t cur_wake_touch;
    uint32_t cur_wake_key;
    int64_t  cur_start_rtc_us;
    uint32_t cur_armed_at_reset;   /* 1=当前处于 armed 窗口且尚未 disarm */

    uint64_t cur_enter;
    uint64_t cur_sleep_us;
    uint64_t cur_max_us;
    uint64_t cur_wake[WAKE_SRC_COUNT];
    uint64_t cur_dur_hist[DUR_BUCKETS];
    uint64_t cur_gap_hist[GAP_BUCKETS];
    int64_t  cur_last_wake_us;     /* 上一次成功睡眠醒来的 esp_timer 时刻（间隔直方图用） */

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
    s_diag.cur_max_us = 0;
    s_diag.cur_sleep_us = 0;
    memset(s_diag.cur_wake, 0, sizeof(s_diag.cur_wake));
    memset(s_diag.cur_dur_hist, 0, sizeof(s_diag.cur_dur_hist));
    memset(s_diag.cur_gap_hist, 0, sizeof(s_diag.cur_gap_hist));
    s_diag.cur_wake_touch = 0;
    s_diag.cur_wake_key = 0;
    s_diag.cur_start_rtc_us = 0;
    s_diag.cur_armed_at_reset = 0;
    s_diag.cur_last_wake_us = 0;
}

/* 开始一个会话：记下 RTC 起点（只在首次打点时调用） */
static void ensure_session_started(void)
{
    if (s_diag.cur_start_rtc_us == 0) {
        s_diag.cur_start_rtc_us = (int64_t)esp_rtc_get_time_us();
    }
}

/* 退出回调（IDLE 任务、vApplicationSleep 持临界区 → 不可阻塞、不可碰 flash）。
 * esp_sleep_get_wakeup_causes() 只读 RTC 寄存器，IRAM/ROM 路径，安全。 */
static esp_err_t pm_light_sleep_enter_cb(int64_t sleep_time_us, void *arg)
{
    (void)arg;
    s_expected_us[xPortGetCoreID() & 1] = sleep_time_us;
    return ESP_OK; /* 返回 ESP_OK 允许进入浅睡 */
}

static inline void hist_add(uint64_t *hist, int n, const uint32_t *bounds, uint32_t v)
{
    for (int i = 0; i < n - 1; i++) {
        if (v < bounds[i]) { hist[i]++; return; }
    }
    hist[n - 1]++;
}

static void print_hist64(const char *label, const uint64_t *hist, int n, const uint32_t *bounds)
{
    char buf[256];
    int pos = 0;
    pos += snprintf(buf + pos, sizeof(buf) - pos, "%s [", label);
    for (int i = 0; i < n; i++) {
        const char *sep = (i == 0) ? "" : " ";
        if (i == n - 1)      pos += snprintf(buf + pos, sizeof(buf) - pos, "%s>=%u:%" PRIu64, sep, bounds[n - 2], hist[i]);
        else if (i == 0)     pos += snprintf(buf + pos, sizeof(buf) - pos, "%s<%u:%" PRIu64, sep, bounds[0], hist[i]);
        else                 pos += snprintf(buf + pos, sizeof(buf) - pos, "%s%u-%u:%" PRIu64, sep, bounds[i - 1], bounds[i], hist[i]);
    }
    ESP_LOGI(TAG, "%s", buf);
}

static esp_err_t pm_light_sleep_exit_cb(int64_t sleep_time_us, void *arg)
{
    (void)arg;
    if (s_diag.magic != SLEEP_DIAG_MAGIC) return ESP_OK;
    if (sleep_time_us >= 500) {
        /* 真正睡着了（tickless 最小睡眠约 8ms，500us 只是余量门槛） */
        int64_t now_us = esp_timer_get_time();
        s_diag.cur_enter++;
        s_diag.cur_sleep_us += (uint64_t)sleep_time_us;
        if ((uint64_t)sleep_time_us > s_diag.cur_max_us) s_diag.cur_max_us = (uint64_t)sleep_time_us;
        hist_add(s_diag.cur_dur_hist, DUR_BUCKETS, k_dur_buckets, (uint32_t)sleep_time_us);
        if (s_diag.cur_last_wake_us > 0) {
            int64_t gap = now_us - s_diag.cur_last_wake_us;
            if (gap < 0) gap = 0;
            if (gap <= 2000000) { /* 间隔 >2s 没有分析意义，不进直方图 */
                hist_add(s_diag.cur_gap_hist, GAP_BUCKETS, k_gap_buckets, (uint32_t)gap);
            }
        }
        s_diag.cur_last_wake_us = now_us;

        uint32_t cause = esp_sleep_get_wakeup_causes();
        if (cause & BIT(ESP_SLEEP_WAKEUP_GPIO)) s_diag.cur_wake[WAKE_SRC_GPIO]++;
        else if (cause & BIT(ESP_SLEEP_WAKEUP_TIMER)) s_diag.cur_wake[WAKE_SRC_TIMER]++;
        else if (cause & BIT(ESP_SLEEP_WAKEUP_WIFI)) s_diag.cur_wake[WAKE_SRC_WIFI]++;
        else if (cause & BIT(ESP_SLEEP_WAKEUP_UNDEFINED)) s_diag.cur_wake[WAKE_SRC_UNDEF]++;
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

static void log_session(int64_t dur_s, const char *end_txt)
{
    ESP_LOGI(TAG,
             "prev session: armed=%" PRIu32 " gate_open=%" PRIu32 " entered=%" PRIu64
             " reject=%" PRIu32 " slept=%" PRIu64 "ms (max=%" PRIu64 "ms)"
             " wake[timer=%" PRIu64 " gpio=%" PRIu64 " wifi=%" PRIu64 " undef=%" PRIu64 " other=%" PRIu64
             "] touch=%" PRIu32 " key=%" PRIu32 " dur=%llds end=%s",
             s_diag.last_armed, s_diag.last_gate_open, s_diag.last_enter, s_diag.last_reject,
             s_diag.last_sleep_us / 1000, s_diag.last_max_us / 1000,
             s_diag.last_wake[WAKE_SRC_TIMER], s_diag.last_wake[WAKE_SRC_GPIO],
             s_diag.last_wake[WAKE_SRC_WIFI], s_diag.last_wake[WAKE_SRC_UNDEF],
             s_diag.last_wake[WAKE_SRC_OTHER],
             s_diag.last_wake_touch, s_diag.last_wake_key,
             (long long)dur_s, end_txt);
    print_hist64("prev dur_hist(ms)", s_diag.last_dur_hist, DUR_BUCKETS, k_dur_buckets);
    print_hist64("prev gap_hist(ms)", s_diag.last_gap_hist, GAP_BUCKETS, k_gap_buckets);
    ESP_LOGI(TAG, "prev verdict: %s",
             s_diag.last_enter > 0 ? "ENTERED light sleep (counted by PM exit callback)"
             : (s_diag.last_gate_open > 0 ? "gate was open but NEVER slept in light sleep"
                                          : "armed only, gate kept closed (USB connected?)"));
}

void sleep_diag_init(void)
{
    esp_reset_reason_t rst = esp_reset_reason();
    bool fresh = false;
    if (s_diag.magic != SLEEP_DIAG_MAGIC) {
        /* 上电后 RTC 内存是随机/未定义值，magic 不匹配就整体清零（含 v1 结构尺寸变化） */
        memset(&s_diag, 0, sizeof(s_diag));
        s_diag.magic = SLEEP_DIAG_MAGIC;
        fresh = true;
    }

    s_diag.boot_count++;
    s_diag.prev_boot_reset_reason = s_diag.boot_reset_reason;
    s_diag.boot_reset_reason = (uint32_t)rst;

    if (fresh) {
        ESP_LOGI(TAG, "fresh init (RTC 内存无有效数据：首次上电/完全掉电/结构版本变更) reset_reason=%d", (int)rst);
    } else if (cur_has_activity()) {
        /* 上次运行留下了浅睡打点且没走到收尾（直接复位/掉电）：
         * 落盘成 last_*，结束时间就是现在开机的 RTC 计数器。 */
        s_diag.last_session_valid = 1;
        s_diag.last_armed = s_diag.cur_armed;
        s_diag.last_gate_open = s_diag.cur_gate_open;
        s_diag.last_enter = s_diag.cur_enter;
        s_diag.last_reject = s_diag.cur_reject;
        s_diag.last_sleep_us = s_diag.cur_sleep_us;
        s_diag.last_max_us = s_diag.cur_max_us;
        memcpy(s_diag.last_wake, s_diag.cur_wake, sizeof(s_diag.last_wake));
        memcpy(s_diag.last_dur_hist, s_diag.cur_dur_hist, sizeof(s_diag.last_dur_hist));
        memcpy(s_diag.last_gap_hist, s_diag.cur_gap_hist, sizeof(s_diag.last_gap_hist));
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
        log_session(dur_s, end_txt);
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

void sleep_diag_snapshot(void)
{
    if (s_diag.magic != SLEEP_DIAG_MAGIC) return;
    uint64_t avg_us = s_diag.cur_enter ? s_diag.cur_sleep_us / s_diag.cur_enter : 0;
    int64_t now_s = (int64_t)esp_timer_get_time() / 1000000LL;
    int64_t start_s = s_diag.cur_start_rtc_us ? (s_diag.cur_start_rtc_us / 1000000LL) : 0;
    (void)now_s; (void)start_s; /* dur 用 esp_timer 口径在 main 侧已打印，这里不重复 */
    ESP_LOGI(TAG,
             "snapshot: armed=%" PRIu32 " gate_open=%" PRIu32 " entered=%" PRIu64
             " reject=%" PRIu32 " slept=%" PRIu64 "ms avg=%" PRIu64 "us max=%" PRIu64 "ms"
             " wake[timer=%" PRIu64 " gpio=%" PRIu64 " wifi=%" PRIu64 " undef=%" PRIu64 " other=%" PRIu64 "]",
             s_diag.cur_armed, s_diag.cur_gate_open, s_diag.cur_enter, s_diag.cur_reject,
             s_diag.cur_sleep_us / 1000, avg_us, s_diag.cur_max_us / 1000,
             s_diag.cur_wake[WAKE_SRC_TIMER], s_diag.cur_wake[WAKE_SRC_GPIO],
             s_diag.cur_wake[WAKE_SRC_WIFI], s_diag.cur_wake[WAKE_SRC_UNDEF],
             s_diag.cur_wake[WAKE_SRC_OTHER]);
    print_hist64("cur dur_hist(us)", s_diag.cur_dur_hist, DUR_BUCKETS, k_dur_buckets);
    print_hist64("cur gap_hist(us)", s_diag.cur_gap_hist, GAP_BUCKETS, k_gap_buckets);
}
