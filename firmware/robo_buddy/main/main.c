#include <string.h>
#include <stdio.h>
#include <stdlib.h>
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "esp_log.h"
#include "esp_system.h"
#include "esp_mac.h"
#include "esp_timer.h"
#include "esp_random.h"
#include "esp_heap_caps.h"
#include "esp_pm.h"
#include "esp_sleep.h"
#include "nvs_flash.h"
#include "driver/gpio.h"
#include "driver/usb_serial_jtag.h"
#include "bsp/esp-bsp.h"
#include "lvgl.h"

#include "wifi_mgr.h"
#include "audio_io.h"
#include "recorder.h"
#include "voice_client.h"
#include "app_ui.h"
#include "wifi_ui.h"
#include "key_input.h"
#include "battery.h"
#include "sleep_diag.h"
#include "lwip_timer_suppress.h"
#include "font_check.h"

static const char *TAG = "APP";

#define TAP_COOLDOWN_MS       400
#define THINK_TIMEOUT_MS      15000
#define TTS_STALL_TIMEOUT_MS  8000
#define PLAY_CHUNK            6400 /* 200ms @16kHz/16bit/mono */
#define AUDIO_CHUNK           REC_FRAME /* 3200B = 100ms，与网关/服务端块一致 */

/* 连续对话：点一次进入“对话模式”，每轮回复播完后自动继续听下一句，
 * 直到连续 CONV_IDLE_MS 没有语音输入才退出；对话中触摸屏幕也会退出。 */
#define CONV_IDLE_MS          12000
/* TTS 开播预缓冲：先攒 200ms 再写 I2S，抗 WS 数据到达抖动，避免播放中途断粮 */
#define TTS_PRELOAD_MS        1200
/* 空闲这么久没有任何互动（说话/播放/触摸）就息屏，触摸随时点亮 */
#define SCREEN_SLEEP_MS       60000
/* 熄屏后再过这么久（2 分钟）才开启自动 light sleep（GPIO 唤醒）：
 * 留一段缓冲，避免刚息屏又马上被碰醒时频繁进出 light sleep。 */
#define LIGHT_SLEEP_AFTER_OFF_MS 120000
/* 电池电量/充电状态轮询周期 */
#define BATTERY_POLL_MS       30000
/* 网络（WiFi）自动重连退避：失败后 2s 起倍增至 30s 封顶；熄屏期间不发起新尝试，亮屏/触摸唤醒时立即重试 */
#define NET_RETRY_MIN_MS      2000
#define NET_RETRY_MAX_MS      30000
#define NET_CONNECT_TIMEOUT_MS 20000   /* 单次非阻塞连接最长等待，超时视为失败并断开重来 */

/* 待机随机动作：只在等待（待机、未熄屏、没有在对话）时就随机安排，
 * 聊过天与否都无所谓；每次动作播完后隔 [MIN, MAX] 再随机下一套（最长 ~6s，熄屏前能播完）。 */
#define ACT_DELAY_MIN_MS      2000
#define ACT_DELAY_MAX_MS      20000
/* 退出对话后这么久内忽略残留 TAP（触摸退出时松手才来 CLICKED，避免又立刻重进对话并取消动作） */
#define CONV_EXIT_TAP_GUARD_MS 1500

static void enter_provisioning(bool allow_cancel);
static void action_cancel_pending(void);

static char s_dev_id[32];
static bool s_ready = false;
static int64_t s_busy_until_ms = 0;
static volatile bool s_reprov_req = false;    /* 电源/BOOT 键双击请求重新配网 */
static volatile bool s_conv_exit_req = false; /* 连续对话中触摸屏幕：退出对话 */

/* 网络连接状态机（非阻塞，由主循环 net_tick 推进）：
 * 开机/配网返回后不阻塞主循环；断线后按 2s→4s→…→30s 退避重连；
 * 熄屏期间不发起新的连接尝试（由熄屏触摸唤醒时立即重试），避免电池供电下持续扫描耗电。 */
static bool s_voice_started = false;          /* WS 客户端是否已启动（拿到 IP 后才启动） */
static wifi_sta_state_t s_net_last_state = WIFI_STA_IDLE;
static int64_t s_net_next_retry_ms = 0;       /* 下次允许重连的时间 */
static int64_t s_net_conn_start_ms = 0;       /* 本次连接开始时间（用于超时判断） */
static int s_net_retry_delay_ms = NET_RETRY_MIN_MS;
static bool s_net_text_shown = false;         /* 离线提示语是否已显示（避免重复刷 UI） */
static bool s_net_ever_up = false;            /* 本次开机是否成功拿到过 IP（仅用于提示语措辞） */
static int64_t s_voice_retry_ms = 0;          /* WS 启动失败后的下次重试时间（避免每 tick 刷错误日志） */
static int64_t s_last_activity_ms = 0;        /* 最近一次互动时间（用于息屏计时） */
static bool s_act_pending = false;            /* 有待触发的随机动作 */
static int64_t s_act_due_ms = 0;              /* 随机动作的触发时间 */
static bool s_conv_touch_exit = false;        /* 本次对话是因触摸退出 */
static int64_t s_tap_ignore_until_ms = 0;     /* 这段时间内的 TAP 忽略（触摸退出的松手点击） */

/* 熄屏后自动 light sleep 武装状态：
 * 开机即开启 light_sleep（此时内部 RAM 充裕，可完成 S3 CPU/tagmem retention 分配），
 * 平时用 NO_LIGHT_SLEEP 锁挡住自动浅睡；熄屏 LIGHT_SLEEP_AFTER_OFF_MS 后配好 GPIO
 * 唤醒源再释放该锁允许浅睡，唤醒时先重新上锁再清理唤醒配置。 */
static bool s_ls_armed = false;
static esp_pm_lock_handle_t s_ls_lock = NULL;
static bool s_ls_gate_held = false;           /* 我们的 NO_LIGHT_SLEEP 锁当前是否持有（禁止浅睡） */
static bool s_wifi_off = false;               /* 熄屏武装时 WiFi 硬件被关停（撤防时重新上电） */
static int64_t s_scr_off_ms = 0;              /* 最近一次熄屏的时间 */
static int64_t s_last_batt_poll_ms = 0;

static int64_t now_ms(void)
{
    return esp_timer_get_time() / 1000;
}

static void battery_poll_and_update(bool force);

/* ================= 网络连接状态机（非阻塞） =================
 * 设计目标：
 *  1) 开机/配网返回后不阻塞主循环：屏幕、触摸、熄屏、浅睡、按键都照常工作；
 *  2) 拿到 IP 后才启动 WS 客户端；WiFi 掉线/离开范围时停掉 WS，按退避节奏重连；
 *  3) 熄屏期间不发起新连接尝试（省电，避免持续扫描），触摸/按键唤醒时立即重试；
 *  4) 断线时 UI 提示“连接断了，正在重连…”，恢复后自动 hello 并回到“点我说话”。
 * 状态变量 s_net_* 定义在上方静态区，函数在这里集中实现。 */

static void voice_start_if_needed(void)
{
    if (s_voice_started) return;
    int64_t now = now_ms();
    if (now < s_voice_retry_ms) return;
    if (voice_client_start() == ESP_OK) {
        s_voice_started = true;
        s_voice_retry_ms = 0;
        ESP_LOGI(TAG, "voice client started");
    } else {
        ESP_LOGE(TAG, "voice client start failed");
        s_voice_retry_ms = now + 3000; /* 失败 3s 后再试，避免日志刷屏 */
    }
}

static void voice_stop_if_running(void)
{
    if (!s_voice_started) return;
    voice_client_stop();
    s_voice_started = false;
    s_ready = false;
    ESP_LOGI(TAG, "voice client stopped");
}

/* 更新 UI 的离线提示（仅在状态变化时刷；熄屏时不改文字也不消耗这次提示，
 * 等用户点亮屏幕后真正能看见时才显示一次） */
static void net_show_text_once(const char *txt)
{
    if (s_net_text_shown) return;
    if (app_ui_is_screen_off()) return;
    s_net_text_shown = true;
    app_ui_set_frame(UI_FRAME_BASE);
    app_ui_set_text(txt);
}

/* WiFi 失败后的下一次重试时间（指数退避，封顶 NET_RETRY_MAX_MS） */
static void net_schedule_retry(int64_t now)
{
    s_net_next_retry_ms = now + s_net_retry_delay_ms;
    ESP_LOGI(TAG, "wifi retry in %dms", s_net_retry_delay_ms);
    s_net_retry_delay_ms *= 2;
    if (s_net_retry_delay_ms > NET_RETRY_MAX_MS) s_net_retry_delay_ms = NET_RETRY_MAX_MS;
}

/* 立即发起一次非阻塞连接（不等待结果） */
static void net_start_connect(int64_t now)
{
    esp_err_t err = wifi_mgr_connect_async();
    if (err == ESP_OK) {
        s_net_conn_start_ms = now;
        s_net_last_state = WIFI_STA_CONNECTING;
        return;
    }
    if (err == ESP_ERR_NOT_FOUND) {
        /* 无凭据：不能连，提示用户配网（长按 3s / 双击） */
        net_show_text_once("未配置网络，长按屏幕配网");
        s_net_last_state = WIFI_STA_IDLE;
        s_net_next_retry_ms = 0;
        return;
    }
    ESP_LOGW(TAG, "wifi connect_async failed: %s", esp_err_to_name(err));
    s_net_last_state = WIFI_STA_DISCONNECTED;
    net_schedule_retry(now);
}

/* 网络状态机 tick：每轮主循环调用（非阻塞） */
static void net_tick(void)
{
    int64_t now = now_ms();
    wifi_sta_state_t st = wifi_mgr_state();

    /* 1) 状态变化处理 */
    if (st != s_net_last_state) {
        switch (st) {
        case WIFI_STA_CONNECTED:
            ESP_LOGI(TAG, "net: wifi l2 connected, waiting DHCP");
            s_net_text_shown = false;
            net_show_text_once("连接中…");
            break;
        case WIFI_STA_GOT_IP:
            ESP_LOGI(TAG, "net: wifi up (took %lldms)", (long long)(now - s_net_conn_start_ms));
            s_net_ever_up = true;
            s_net_retry_delay_ms = NET_RETRY_MIN_MS; /* 成功后重置退避 */
            s_net_text_shown = false;
            if (!app_ui_is_screen_off()) {
                app_ui_set_frame(UI_FRAME_BASE);
                app_ui_set_text("连接中…");
            }
            /* 与 VC_EV_CONNECTED 文字一致：后续收到 hello_ok 才变成“点我说话” */
            voice_start_if_needed();
            break;
        case WIFI_STA_DISCONNECTED:
            ESP_LOGW(TAG, "net: wifi disconnected (reason=%d)", wifi_mgr_last_reason());
            voice_stop_if_running();
            action_cancel_pending();
            app_ui_action_stop();
            s_net_text_shown = false;
            net_show_text_once(s_net_ever_up ? "连接断了，正在重连…" : "还没连上网络，正在重试…");
            net_schedule_retry(now);
            break;
        case WIFI_STA_IDLE:
            voice_stop_if_running();
            break;
        default:
            break;
        }
        s_net_last_state = st;
    }

    /* 亮屏且 WiFi 已有 IP、但 WS 客户端未运行（熄屏时停掉 / 安全兜底）：拉起 WS */
    if (st == WIFI_STA_GOT_IP && !s_voice_started && !app_ui_is_screen_off()) {
        voice_start_if_needed();
    }

    /* 2) 连接中：超时则断开重来 */
    if (st == WIFI_STA_CONNECTING || st == WIFI_STA_CONNECTED) {
        if (s_net_conn_start_ms && (now - s_net_conn_start_ms) > NET_CONNECT_TIMEOUT_MS) {
            ESP_LOGW(TAG, "net: wifi connect timeout (%lldms), aborting", (long long)(now - s_net_conn_start_ms));
            wifi_mgr_abort_connect();
            s_net_conn_start_ms = 0;
            s_net_last_state = WIFI_STA_DISCONNECTED;
            voice_stop_if_running();
            s_net_text_shown = false;
            net_show_text_once(s_net_ever_up ? "连接断了，正在重连…" : "还没连上网络，正在重试…");
            net_schedule_retry(now);
        }
        return;
    }

    /* 3) 未连上：到点且亮屏时重试；熄屏期间不发起新尝试（省电） */
    if (st == WIFI_STA_IDLE || st == WIFI_STA_DISCONNECTED) {
        if (!wifi_mgr_has_creds()) {
            /* 无凭据：绝不自动扫描（wifi_mgr_scan 会阻塞数秒且耗电），只提示用户配网 */
            net_show_text_once("未配置网络，长按屏幕配网");
            return;
        }
        if (app_ui_is_screen_off()) return;
        if (now < s_net_next_retry_ms) return;
        net_start_connect(now);
    }
}

/* 熄屏触摸/按键唤醒时调用：立即发起一次重连（不等退避）。
 * 不改状态机状态（避免打断正在进行的连接），只把下一次允许重试的时间清零；
 * 若正在 DISC/IDLE，net_tick 下一轮就会立即重试。 */
static void net_kick_on_wake(void)
{
    if (wifi_mgr_is_up()) return;
    s_net_next_retry_ms = 0;
}

/* 熄屏瞬间调用：若正在连接/等 DHCP，主动中止（否则 WiFi 处于连接过程会拖住 PM 锁
 * 让浅睡进不去）；已拿到 IP 的连接保留（modem sleep 下与 light sleep 共存）。
 * 熄屏期间断开的重连等触摸/按键唤醒时由 net_kick_on_wake() 立即触发。 */
static void net_on_screen_off(void)
{
    wifi_sta_state_t st = wifi_mgr_state();
    if (st == WIFI_STA_CONNECTING || st == WIFI_STA_CONNECTED) {
        ESP_LOGI(TAG, "screen off: abort pending wifi connect (state=%d)", (int)st);
        wifi_mgr_abort_connect();
        s_net_conn_start_ms = 0;
    }
    s_net_next_retry_ms = 0;
}

static void on_key_double_click(void)
{
    s_reprov_req = true;
}

/* 取消尚未触发的随机动作（进入对话/配网/息屏时） */
static void action_cancel_pending(void)
{
    s_act_pending = false;
}

/* 在 [ACT_DELAY_MIN, ACT_DELAY_MAX] 内随机安排下一次动作 */
static void action_schedule_random(void)
{
    int span = ACT_DELAY_MAX_MS - ACT_DELAY_MIN_MS;
    int64_t delay = ACT_DELAY_MIN_MS + (int64_t)(span > 0 ? esp_random() % (uint32_t)span : 0);
    s_act_due_ms = now_ms() + delay;
    s_act_pending = true;
    ESP_LOGI(TAG, "action scheduled in %llds", (long long)(delay / 1000));
}

/* 到达随机时间点：播一套随机动作（动作由 app_ui 非阻塞驱动，idle_tick 里推进） */
static void action_try_trigger(void)
{
    if (!s_act_pending || app_ui_is_screen_off() || app_ui_action_active()) return;
    if (now_ms() < s_act_due_ms) return;
    s_act_pending = false;
    int n = app_ui_action_count();
    if (n <= 0) return;
    int id = (int)(esp_random() % (uint32_t)n);
    if (!app_ui_action_start(id)) {
        ESP_LOGW(TAG, "action '%s' start failed", app_ui_action_name(id));
        return;
    }
    ESP_LOGI(TAG, "random action: %s", app_ui_action_name(id));
    /* 不刷新 s_last_activity_ms：动作不延长息屏倒计时 */
}

/* ---------------- 熄屏后自动 light sleep ----------------
 * 前置条件：I2S 通道在录音/播放结束后已关闭（不持 APB PM 锁）、LVGL 已 pause（不持
 * NO_LIGHT_SLEEP 锁）、WiFi 已在 tickless 下注册自己的 skip/wakeup 回调。
 * 真机唤醒源：CST9217 触摸 INT(GPIO11，低有效) 低电平 -> GPIO 唤醒；PWR/BOOT 键也作为
 * GPIO 唤醒源，避免 light sleep 中按键完全无反应。
 * 进睡前关掉 GPIO11 边沿中断（防止手指按住使 INT 持续低导致中断风暴），改由 RTC 电平唤醒；
 * 唤醒后恢复边沿中断，并清掉 GPIO 唤醒源、重新上 NO_LIGHT_SLEEP 锁。
 * USB/充电线是否插着用 AXP2101 VBUS 检测（battery_usb_connected）：
 * usb_serial_jtag_is_connected() 靠 SOF 包判断，Mac 的 USB suspend/复位间隙会短暂停发
 * SOF 造成误判"已断开"→ 插着线也放锁进浅睡 → USB PHY 掉线（2026-12-21 实测踩坑）。
 * VBUS 5V 插着线就恒在；PMU 不可用时保守视为插着（宁可少睡不可掉 USB）。 */
static bool usb_power_connected(void)
{
    /* 去抖：VBUS 读失败可能是 I2C 毛刺，连续 DEBOUNCE 次失败才认定拔线；
     * 任一次读到 VBUS good 立即恢复"插着"判定。 */
    static int s_vbus_fail_streak = 0;
    static bool s_vbus_debounced = true; /* 初始假定插着（开机一般插着 USB 调试） */
    if (battery_usb_connected()) {
        s_vbus_fail_streak = 0;
        s_vbus_debounced = true;
        return true;
    }
    const battery_info_t *info = battery_get();
    if (!(info && info->valid)) return true; /* PMU 完全没通：保守当插着 */
    if (++s_vbus_fail_streak >= 3) {
        s_vbus_debounced = false;
    }
    return s_vbus_debounced;
}

static void light_sleep_arm(void)
{
    if (s_ls_armed) return;
    if (s_ls_lock == NULL) {
        ESP_LOGW(TAG, "light sleep lock not ready");
        return;
    }

    /* 触摸边沿中断保持使能（ISR 只投事件队列唤醒脉冲，见 on_touch_irq），
     * 同时配 GPIO 电平唤醒源兜底浅睡中的唤醒。
     * 旧方案 arm 时禁中断，导致 CPU 清醒窗口内（WiFi beacon 等）的轻点
     * 无人接收、唤醒后要等主循环 1s 轮询窗口——"摸好几次才亮屏"的根因。 */
    esp_err_t e1 = gpio_wakeup_enable(BSP_LCD_TOUCH_INT, GPIO_INTR_LOW_LEVEL);
    esp_err_t e2 = gpio_wakeup_enable(GPIO_NUM_3, GPIO_INTR_HIGH_LEVEL); /* PWR 按下为高 */
    esp_err_t e3 = gpio_wakeup_enable(GPIO_NUM_0, GPIO_INTR_LOW_LEVEL);  /* BOOT 按下为低 */
    esp_err_t e4 = esp_sleep_enable_gpio_wakeup();
    if (e1 != ESP_OK || e2 != ESP_OK || e3 != ESP_OK || e4 != ESP_OK) {
        ESP_LOGW(TAG, "gpio wakeup config failed: %s/%s/%s/%s",
                 esp_err_to_name(e1), esp_err_to_name(e2), esp_err_to_name(e3), esp_err_to_name(e4));
        /* 任一步失败都回滚，不留半配置的唤醒源 */
        gpio_wakeup_disable(BSP_LCD_TOUCH_INT);
        gpio_wakeup_disable(GPIO_NUM_3);
        gpio_wakeup_disable(GPIO_NUM_0);
        (void)esp_sleep_disable_wakeup_source(ESP_SLEEP_WAKEUP_GPIO);
        gpio_set_intr_type(BSP_LCD_TOUCH_INT, GPIO_INTR_NEGEDGE);
        gpio_intr_enable(BSP_LCD_TOUCH_INT);
        return;
    }

    /* 省电：熄屏武装即停 WS，并直接关停 WiFi 硬件（radio 断电零唤醒）。
     * 电池实测：仅 MAX_MODEM 时 WiFi 唤醒仍占浅睡唤醒 64%（11850/72min），
     * 浅睡全被切成 ~185ms 碎片；关硬件后唤醒只剩 timer/触摸。
     * 亮屏时 touch_activity → net 状态机重新 start+connect（2~5s）。 */
    voice_stop_if_running();
    if (wifi_mgr_is_up()) {
        wifi_mgr_power_off();
        s_wifi_off = true;
    }

    /* WiFi 已关停：摘掉 lwIP 全局循环定时器（etharp/dhcp_coarse/nd6 等 1s 周期）。
     * 这些定时器挂在 tcpip 线程超时链表上，esp_wifi_stop 拦不住——不摘的话
     * tcpip 线程每秒醒一次，tickless 浅睡窗口被切碎（T6 实测 0.8s/次、9.3%/h）。
     * USB 插着的 deferred 分支同样生效：之后 gate_tick 拔线放锁时定时器须已摘除。 */
    lwip_timer_suppress(true);

    /* 唤醒源已就绪。USB/充电线插着时暂不放锁（浅睡会掉 USB 且主机不重枚举） */
    if (usb_power_connected()) {
        s_ls_armed = true;
        s_ls_gate_held = true;
        sleep_diag_note_armed();
        /* 诊断：武装时 dump 当前 esp_timer 全表 + 浅睡统计快照，
         * 不拔 USB 也能看到谁在产生高频 alarm 打碎浅睡窗口。 */
        ESP_LOGI(TAG, "---- esp_timer dump (armed diagnostics) ----");
        esp_timer_dump(stdout);
        sleep_diag_snapshot();
        ESP_LOGI(TAG, "---- end dump ----");
        ESP_LOGI(TAG, "screen off %llds: light sleep prepared, deferred while USB connected",
                 (long long)(LIGHT_SLEEP_AFTER_OFF_MS / 1000));
        return;
    }
    esp_err_t err = esp_pm_lock_release(s_ls_lock);
    if (err != ESP_OK) {
        ESP_LOGW(TAG, "release light sleep lock failed: %s", esp_err_to_name(err));
        gpio_wakeup_disable(BSP_LCD_TOUCH_INT);
        gpio_wakeup_disable(GPIO_NUM_3);
        gpio_wakeup_disable(GPIO_NUM_0);
        (void)esp_sleep_disable_wakeup_source(ESP_SLEEP_WAKEUP_GPIO);
        gpio_set_intr_type(BSP_LCD_TOUCH_INT, GPIO_INTR_NEGEDGE);
        gpio_intr_enable(BSP_LCD_TOUCH_INT);
        return;
    }
    s_ls_armed = true;
    s_ls_gate_held = false;
    sleep_diag_note_armed();
    sleep_diag_note_gate_open();
    key_input_set_slow_poll(true); /* 按键已由 GPIO 唤醒兜底，轮询放慢别切碎浅睡 */
    ESP_LOGI(TAG, "screen off %llds: auto light sleep armed (touch INT low / PWR / BOOT wake)",
             (long long)(LIGHT_SLEEP_AFTER_OFF_MS / 1000));
}

/* 武装期间的 USB 状态巡检（主循环每轮调用）：
 * - 锁还持着（USB 插着）且检测到拔线 → 放锁，浅睡真正开始；
 * - 锁已放（电池浅睡中）且检测到插回 USB/充电线 → 立即撤防重新上锁，
 *   USB Serial/JTAG 恢复正常工作（S3 浅睡中插入不会自动复位重枚举，
 *   唤醒后主机也无法重枚举，必须趁浅睡间隔主动恢复）；
 *   若正处浅睡中来不及，触摸/按键唤醒后的 light_sleep_disarm() 也会补上锁。 */
static void light_sleep_gate_tick(void)
{
    if (!s_ls_armed || !s_ls_lock) return;
    bool usb_in = usb_power_connected();
    if (s_ls_gate_held) {
        if (!usb_in) {
            esp_err_t err = esp_pm_lock_release(s_ls_lock);
            if (err == ESP_OK) {
                s_ls_gate_held = false;
                sleep_diag_note_gate_open();
                key_input_set_slow_poll(true);
                ESP_LOGI(TAG, "usb disconnected: light sleep now active");
            } else {
                ESP_LOGW(TAG, "release light sleep lock failed: %s", esp_err_to_name(err));
            }
        }
    } else if (usb_in) {
        /* 浅睡中插回了线：S3 的 USJ 控制器在浅睡期间已掉电挂起，运行态无法恢复
         * USB 枚举（2026-12-22 实测：插回线后主机端口不出现，触摸唤醒/拔插线均无效）。
         * 唯一可靠恢复 = 芯片复位（软件复位保留 RTC 内存，USJ 随重启重新上电枚举）。
         * 注意：此处不做放电统计 dump——此刻串口可能还是死的，dump 会打进黑洞且被
         * 清零；重启后开机 battery_drain_log_boot_check() 会在活串口上补打。 */
        esp_err_t err = esp_pm_lock_acquire(s_ls_lock);
        if (err == ESP_OK) {
            s_ls_gate_held = true;
            ESP_LOGI(TAG, "usb reconnected while armed: restart to recover usb serial");
            vTaskDelay(pdMS_TO_TICKS(500));
            esp_restart();
        }
    }
}

static void light_sleep_disarm(void)
{
    if (!s_ls_armed) return;

    /* 先重新上 NO_LIGHT_SLEEP 锁禁止自动浅睡，避免配置唤醒源期间又睡下去 */
    if (s_ls_lock && !s_ls_gate_held) {
        esp_err_t err = esp_pm_lock_acquire(s_ls_lock);
        if (err != ESP_OK) {
            ESP_LOGW(TAG, "acquire light sleep lock failed: %s", esp_err_to_name(err));
        } else {
            s_ls_gate_held = true;
        }
    }
    gpio_wakeup_disable(BSP_LCD_TOUCH_INT);
    gpio_wakeup_disable(GPIO_NUM_3);
    gpio_wakeup_disable(GPIO_NUM_0);
    (void)esp_sleep_disable_wakeup_source(ESP_SLEEP_WAKEUP_GPIO);
    /* gpio_wakeup_enable 把触摸 INT 中断类型改成了电平（并清了 clr-on-entry 位），
     * 撤防后 LVGL 触摸驱动要靠下降沿中断收事件，必须恢复 NEGEDGE（中断保持使能）。 */
    gpio_set_intr_type(BSP_LCD_TOUCH_INT, GPIO_INTR_NEGEDGE);
    gpio_intr_enable(BSP_LCD_TOUCH_INT);
    s_ls_armed = false;
    key_input_set_slow_poll(false);
    /* 熄屏武装期间 WiFi 被硬件关停：撤防即重新上电（回到 IDLE），
     * 由 net_tick 状态机自动发起重连；WS 由 net_tick / touch_activity 拉起 */
    if (s_wifi_off) {
        wifi_mgr_power_on();
        s_wifi_off = false;
    }
    wifi_mgr_set_ps(true);
    /* 撤防即恢复网络活动：把摘掉的 lwIP 循环定时器原样挂回（DHCP/ARP/ND 重新驱动）。
     * 放在 wifi_mgr_power_on 之后——WiFi 重启会重建 netif/DHCP 事务，依赖这些定时器。 */
    lwip_timer_suppress(false);
    sleep_diag_note_disarmed();
    ESP_LOGI(TAG, "auto light sleep disarmed");
}

static void touch_activity(void)
{
    s_last_activity_ms = now_ms();
    light_sleep_disarm();
    if (app_ui_is_screen_off()) {
        app_ui_wake();
        s_scr_off_ms = 0;
        /* 唤醒后立刻刷新一次电量显示（睡眠期间跳过轮询，不打扰 light sleep） */
        battery_poll_and_update(true);
        if (wifi_mgr_is_up()) {
            /* WiFi 还在：若 WS 在熄屏期间被停掉（如熄屏时 WS 断开），这里重新拉起 */
            if (!s_voice_started) voice_start_if_needed();
        } else {
            /* 唤醒后立即尝试恢复网络（熄屏期间不主动扫描/重连） */
            net_kick_on_wake();
            if (wifi_mgr_has_creds()) {
                /* 熄屏期间掉线/未连上：亮屏时补显示离线文案（熄屏时 net_show_text_once 会跳过） */
                s_net_text_shown = false;
                net_show_text_once(s_net_ever_up ? "连接断了，正在重连…" : "还没连上网络，正在重试…");
            }
        }
    }
}

/* 熄屏期间 LVGL 已暂停，不再读取触摸；触摸 GPIO 中断仍会触发，
 * 由 app_ui 的 ISR 回调置位 s_touch_irq（主循环每 ~60ms 醒来时检查），
 * 同时轮询 INT 引脚低电平作兜底（不依赖中断是否刚好在边界丢失）。
 * light sleep 武装期间 GPIO11 边沿中断被关掉，改为检查 INT 低电平 + PWR/BOOT 按键电平：
 * 任一唤醒源有效就撤防并唤醒屏幕。 */
static void screen_off_touch_poll(void)
{
    light_sleep_gate_tick();
    if (!app_ui_is_screen_off()) {
        (void)app_ui_take_touch_irq(); /* 亮屏时清掉残留，避免熄屏瞬间误唤醒 */
        if (s_ls_armed) light_sleep_disarm();
        s_scr_off_ms = 0;
        return;
    }
    if (s_ls_armed) {
        bool key_wake = gpio_get_level(GPIO_NUM_3) == 1 || gpio_get_level(GPIO_NUM_0) == 0;
        if (gpio_get_level(BSP_LCD_TOUCH_INT) == 0 || key_wake) {
            bool by_touch = gpio_get_level(BSP_LCD_TOUCH_INT) == 0;
            ESP_LOGI(TAG, "light sleep wake (%s)", by_touch ? "touch" : "key");
            sleep_diag_note_wake(!by_touch);
            touch_activity();
        }
        return;
    }
    if (app_ui_take_touch_irq() || gpio_get_level(BSP_LCD_TOUCH_INT) == 0) {
        ESP_LOGI(TAG, "touch wake from screen off");
        touch_activity();
        return;
    }
    /* 熄屏满 LIGHT_SLEEP_AFTER_OFF_MS 后武装自动 light sleep */
    if (s_scr_off_ms && (now_ms() - s_scr_off_ms) >= LIGHT_SLEEP_AFTER_OFF_MS) {
        light_sleep_arm();
    }
}

static void battery_poll_and_update(bool force)
{
    int64_t t = now_ms();
    if (!force && (t - s_last_batt_poll_ms) < BATTERY_POLL_MS) return;
    s_last_batt_poll_ms = t;
    battery_info_t info;
    if (battery_poll(&info)) {
        app_ui_set_battery(&info);
    }
}

static const char *map_error_text(const char *code)
{
    if (!code) return "出了点小问题，再试一次吧";
    if (strcmp(code, "too_short") == 0 || strcmp(code, "empty") == 0) return "没听清，再说一次吧";
    if (strcmp(code, "llm_failed") == 0) return "网络开小差了，再试一次吧";
    if (strcmp(code, "tts_failed") == 0) return "声音没出来，再试一次吧";
    return "出了点小问题，再试一次吧";
}

static void send_hello(void)
{
    char j[128];
    snprintf(j, sizeof(j), "{\"type\":\"hello\",\"device\":\"%s\",\"proto\":1}", s_dev_id);
    if (!voice_client_send_json(j)) {
        ESP_LOGW(TAG, "hello send failed");
    }
}

static bool rec_should_abort(void)
{
    return !voice_client_connected();
}

/* 连续对话中监听：连接断了/按键请求配网/触摸屏幕 → 中止本轮录音 */
static bool conv_should_abort(void)
{
    if (!voice_client_connected()) return true;
    if (app_ui_take_touch()) {
        s_conv_exit_req = true;
        s_conv_touch_exit = true;
    }
    return s_conv_exit_req || s_reprov_req;
}

/* 发送一段 PCM，按 3200B 切块逐条 WS binary 消息 */
static bool send_pcm_block(const uint8_t *buf, int len)
{
    for (int off = 0; off < len; off += AUDIO_CHUNK) {
        int n = len - off;
        if (n > AUDIO_CHUNK) n = AUDIO_CHUNK;
        if (!voice_client_send_pcm(buf + off, (size_t)n)) return false;
    }
    return true;
}

/* 流式播放 TTS：0=成功，-1=出错，-2=断开 */
static int play_tts(int32_t gain100)
{
    if (audio_io_play_begin() != ESP_OK) {
        ESP_LOGE(TAG, "play begin failed");
        return -1;
    }
    uint8_t *buf = (uint8_t *)malloc(PLAY_CHUNK);
    if (!buf) {
        audio_io_play_end();
        return -1;
    }
    int pending = 0, flip = 0, total = 0;
    bool ended = false, error = false, disc = false;
    int64_t last_rx = now_ms();
    int gain = (gain100 > 50 && gain100 < 400) ? (int)gain100 : 100;
    /* 开播前先攒一个 PLAY_CHUNK（200ms）再开始写 I2S：网络抖动时（WS 数据一阵一阵到）
     * I2S DMA 里始终有余粮，避免播到一半等数据出现卡顿/断句。攒料超时兜底 1.2s。 */
    int64_t preload_deadline = now_ms() + TTS_PRELOAD_MS;
    while (pending < PLAY_CHUNK && !ended) {
        int n = voice_client_pcm_read(buf + pending, (size_t)(PLAY_CHUNK - pending));
        if (n > 0) {
            pending += n;
            last_rx = now_ms();
            continue;
        }
        vc_event_t ev;
        if (voice_client_wait_event(&ev, 10)) {
            if (ev.type == VC_EV_TTS_END) ended = true;
            else if (ev.type == VC_EV_ERROR) break;
            else if (ev.type == VC_EV_DISCONNECTED) break;
        }
        if (now_ms() >= preload_deadline) break; /* 攒不满也开播（短回复场景） */
    }
    ended = false;
    if (pending > 0) ESP_LOGI(TAG, "play preload %dms", pending / 32);

    for (;;) {
        while (pending < PLAY_CHUNK) {
            int n = voice_client_pcm_read(buf + pending, (size_t)(PLAY_CHUNK - pending));
            if (n <= 0) break;
            pending += n;
            last_rx = now_ms();
        }
        if (ended && pending == 0) break;

        if (pending >= PLAY_CHUNK || (ended && pending > 0)) {
            int len = pending & ~1;
            if (len > 0) {
                if (gain != 100) {
                    int16_t *p = (int16_t *)buf;
                    int ns = len / 2;
                    for (int i = 0; i < ns; i++) {
                        int32_t v = (int32_t)p[i] * gain / 100;
                        /* 软限幅：超过 28000 的部分按 1/4 压缩，避免硬削顶破音 */
                        int32_t a = v < 0 ? -v : v;
                        if (a > 28000) {
                            a = 28000 + (a - 28000) / 4;
                            if (a > 32000) a = 32000;
                            v = v < 0 ? -a : a;
                        }
                        p[i] = (int16_t)v;
                    }
                }
                if (audio_io_play_write(buf, (size_t)len) != ESP_OK) {
                    ESP_LOGE(TAG, "play write failed at %d", total);
                    error = true;
                    break;
                }
                total += len;
            }
            pending = 0;
            flip++;
            app_ui_set_frame((flip & 1) ? UI_FRAME_MOUTH : UI_FRAME_BASE);
            s_last_activity_ms = now_ms();
            continue;
        }

        vc_event_t ev;
        if (voice_client_wait_event(&ev, 20)) {
            if (ev.type == VC_EV_TTS_END) {
                ended = true;
            } else if (ev.type == VC_EV_ERROR) {
                ESP_LOGW(TAG, "tts error code=%s", ev.text);
                error = true;
                break;
            } else if (ev.type == VC_EV_DISCONNECTED) {
                disc = true;
                break;
            }
        }
        if (!ended && (now_ms() - last_rx) > TTS_STALL_TIMEOUT_MS) {
            ESP_LOGW(TAG, "tts stall, played=%d", total);
            error = true;
            break;
        }
    }

    audio_io_play_end();
    free(buf);
    ESP_LOGI(TAG, "play done total=%d (%dms) ended=%d error=%d", total, total / 32, ended ? 1 : 0,
             error ? 1 : 0);
    if (disc) return -2;
    if (error) return -1;
    return 0;
}

typedef enum {
    TURN_OK = 0,
    TURN_FAIL,      /* 网络/服务端失败，提示已显示 */
    TURN_DISCONNECTED,
    TURN_SILENCE,   /* 等待开口超时（没听到有效语音） */
    TURN_ABORTED,
} turn_result_t;

/* 一次“听→想→说”回合。in_conv=true 时等待开口更久（连续对话）。 */
static turn_result_t do_turn(bool in_conv)
{
    int64_t t0 = now_ms();
    voice_client_pcm_clear();
    voice_client_flush_events();
    if (!voice_client_connected()) {
        s_ready = false;
        app_ui_set_frame(UI_FRAME_BASE);
        app_ui_set_text("连接断了，正在重连…");
        return TURN_DISCONNECTED;
    }

    app_ui_set_frame(UI_FRAME_SMILE);
    app_ui_set_text(in_conv ? "我在听，请说…" : "我在听…");

    const recorder_result_t *r = recorder_run_ex(in_conv ? conv_should_abort : rec_should_abort,
                                                 in_conv ? CONV_IDLE_MS : 6000);
    ESP_LOGI(TAG, "rec done err=%s total=%dms speech=%dms keep=%dms bytes=%d peak=%d floor=%d",
             r->err ? r->err : "ok", r->total_ms, r->speech_ms, r->keep_ms, r->bytes, r->peak, r->floor);

    if (r->err) {
        if (strcmp(r->err, "aborted") == 0) {
            if (!voice_client_connected()) {
                s_ready = false;
                app_ui_set_text("连接断了，正在重连…");
                return TURN_DISCONNECTED;
            }
            app_ui_set_frame(UI_FRAME_BASE);
            return TURN_ABORTED;
        }
        if (strcmp(r->err, "silence") == 0) {
            return TURN_SILENCE;
        }
        if (strcmp(r->err, "too_short") == 0) {
            app_ui_set_text("没听清，再说一次吧");
            app_ui_set_frame(UI_FRAME_BASE);
            return TURN_FAIL;
        }
        app_ui_set_text("出了点小问题，再试一次吧");
        app_ui_set_frame(UI_FRAME_BASE);
        return TURN_FAIL;
    }

    if (!voice_client_connected()) {
        s_ready = false;
        app_ui_set_frame(UI_FRAME_BASE);
        app_ui_set_text("连接断了，正在重连…");
        return TURN_DISCONNECTED;
    }

    s_last_activity_ms = now_ms();
    app_ui_set_text("让我想想…");
    const char *fail_text = NULL;
    if (!voice_client_send_json("{\"type\":\"start\",\"sr\":16000,\"fmt\":\"s16le\"}")) {
        fail_text = "网络开小差了，再试一次吧";
    } else if (!send_pcm_block(r->pre, r->pre_len) || !send_pcm_block(r->body, r->body_len)) {
        fail_text = "网络开小差了，再试一次吧";
    } else if (!voice_client_send_json("{\"type\":\"stop\"}")) {
        fail_text = "网络开小差了，再试一次吧";
    }

    int64_t t_up = now_ms();
    bool tts_started = false;
    int32_t gain100 = 190; /* TTS 默认放大 1.9 倍（网关下发 gain 覆盖此值） */
    int64_t deadline = now_ms() + THINK_TIMEOUT_MS;

    while (!tts_started && !fail_text) {
        int64_t left = deadline - now_ms();
        if (left <= 0) {
            ESP_LOGW(TAG, "think timeout");
            fail_text = "网络开小差了，再试一次吧";
            break;
        }
        vc_event_t ev;
        if (!voice_client_wait_event(&ev, (int)(left > 200 ? left : 200))) continue;
        switch (ev.type) {
        case VC_EV_ASR:
            ESP_LOGI(TAG, "heard: %s", ev.text);
            break;
        case VC_EV_REPLY:
            ESP_LOGI(TAG, "reply: %s", ev.text);
            s_last_activity_ms = now_ms();
            app_ui_set_text(ev.text);
            break;
        case VC_EV_TTS_START:
            tts_started = true;
            gain100 = ev.i1;
            break;
        case VC_EV_ERROR:
            ESP_LOGW(TAG, "gateway error: %s", ev.text);
            fail_text = map_error_text(ev.text);
            break;
        case VC_EV_DISCONNECTED:
            s_ready = false;
            fail_text = "连接断了，正在重连…";
            break;
        default:
            break;
        }
    }

    if (tts_started) {
        ESP_LOGI(TAG, "turn tts_start after %lldms (upload %lldms)", (long long)(now_ms() - t0),
                 (long long)(now_ms() - t_up));
        int pr = play_tts(gain100);
        app_ui_set_frame(UI_FRAME_BASE);
        s_busy_until_ms = now_ms() + TAP_COOLDOWN_MS;
        s_last_activity_ms = now_ms();
        voice_client_flush_events();
        if (pr == 0) {
            app_ui_set_text("点我说话");
            return TURN_OK;
        }
        if (pr == -2) {
            s_ready = false;
            app_ui_set_text("连接断了，正在重连…");
            return TURN_DISCONNECTED;
        }
        app_ui_set_text("声音没出来，再试一次吧");
        return TURN_FAIL;
    }

    app_ui_set_frame(UI_FRAME_BASE);
    app_ui_set_text(fail_text ? fail_text : "出了点小问题，再试一次吧");
    ESP_LOGI(TAG, "turn done in %lldms", (long long)(now_ms() - t0));
    s_busy_until_ms = now_ms() + TAP_COOLDOWN_MS;
    s_last_activity_ms = now_ms();
    voice_client_flush_events();
    return (fail_text && strstr(fail_text, "连接断了")) ? TURN_DISCONNECTED : TURN_FAIL;
}

/* 连续对话：循环执行回合，直到等待开口超时、触摸退出、断开或配网请求 */
static void run_conversation(void)
{
    ESP_LOGI(TAG, "conversation start");
    s_conv_exit_req = false;
    s_conv_touch_exit = false;
    /* 对话/录音/上传/TTS 期间关闭 modem sleep，保证上下行走 WiFi 全速、降低音频抖动 */
    wifi_mgr_set_ps(false);
    for (;;) {
        if (s_reprov_req) break;
        if (s_conv_exit_req) {
            ESP_LOGI(TAG, "conversation exit by touch");
            break;
        }
        turn_result_t res = do_turn(true);
        if (res == TURN_ABORTED) s_conv_touch_exit = true;
        if (res == TURN_DISCONNECTED || res == TURN_ABORTED) break;
        if (res == TURN_SILENCE) {
            ESP_LOGI(TAG, "conversation idle timeout");
            break;
        }
        if (s_conv_exit_req) {
            ESP_LOGI(TAG, "conversation exit by touch");
            break;
        }
        if (s_reprov_req) break;
    }
    s_conv_exit_req = false;
    app_ui_action_stop();
    if (s_ready) {
        app_ui_set_frame(UI_FRAME_BASE);
        app_ui_set_text("点我说话");
    }
    s_last_activity_ms = now_ms();
    /* 清掉对话结束时积压的 TAP/TOUCH，避免残留的点击立刻又进下一段对话 */
    voice_client_flush_events();
    s_busy_until_ms = now_ms() + TAP_COOLDOWN_MS;
    if (s_conv_touch_exit) {
        /* 触摸退出后松手还会补一个 CLICKED，窗口内忽略，别又立刻开下一段对话 */
        s_tap_ignore_until_ms = now_ms() + CONV_EXIT_TAP_GUARD_MS;
        s_conv_touch_exit = false;
    }
    ESP_LOGI(TAG, "conversation end");
    /* 回到待机：恢复 modem sleep，并重排下一次随机动作（idle_tick 也会兜底排程） */
    wifi_mgr_set_ps(true);
    action_cancel_pending();
}

static void handle_event_idle(const vc_event_t *ev)
{
    switch (ev->type) {
    case VC_EV_CONNECTED:
        ESP_LOGI(TAG, "ws up, sending hello");
        s_net_text_shown = false;
        app_ui_set_frame(UI_FRAME_BASE);
        app_ui_set_text("连接中…");
        send_hello();
        break;
    case VC_EV_HELLO_OK:
        ESP_LOGI(TAG, "hello_ok, ready");
        s_ready = true;
        s_net_text_shown = false;
        app_ui_set_frame(UI_FRAME_BASE);
        app_ui_set_text("点我说话");
        s_last_activity_ms = now_ms();
        action_cancel_pending(); /* 连上网进入待机：由 idle_tick 开始随机排程 */
        break;
    case VC_EV_DISCONNECTED:
        ESP_LOGW(TAG, "ws down");
        s_ready = false;
        action_cancel_pending();
        app_ui_action_stop();
        s_net_text_shown = false;
        net_show_text_once("连接断了，正在重连…");
        if (app_ui_is_screen_off()) {
            /* 熄屏期间不后台重连：停掉 WS，亮屏后由 touch_activity / net_tick 重新拉起 */
            voice_stop_if_running();
        }
        break;
    case VC_EV_TAP:
        if (now_ms() < s_tap_ignore_until_ms) {
            /* 触摸退出对话后松手补发的 CLICKED：忽略，避免又立刻重进对话 */
            break;
        }
        if (s_ready && now_ms() >= s_busy_until_ms) {
            /* 点击会打断正在播的随机动作，并取消尚未触发的排程 */
            action_cancel_pending();
            app_ui_action_stop();
            touch_activity();
            run_conversation();
        }
        break;
    case VC_EV_TOUCH:
        (void)app_ui_take_touch();
        touch_activity();
        break;
    case VC_EV_REPROV:
        action_cancel_pending();
        app_ui_action_stop();
        enter_provisioning(true);
        break;
    default:
        break;
    }
}

static void idle_tick(void)
{
    static int64_t next_blink = 0;
    static int64_t blink_end = 0;
    static bool blinking = false;
    int64_t t = now_ms();

    /* 推进随机动作：到点触发、按帧时长切帧、播完自动恢复待机表情 */
    app_ui_action_tick();

    /* 息屏省电：长时间没互动就熄屏（触摸会唤醒并刷新活动时间） */
    if (!app_ui_is_screen_off() && (t - s_last_activity_ms) > SCREEN_SLEEP_MS) {
        ESP_LOGI(TAG, "idle %llds, screen off", (long long)((t - s_last_activity_ms) / 1000));
        action_cancel_pending();
        app_ui_action_stop();
        app_ui_sleep();
        net_on_screen_off();
        s_scr_off_ms = t;
        blinking = false;
        next_blink = 0;
        return;
    }
    screen_off_touch_poll();
    /* 电池轮询：亮屏且未进 light sleep 时每 30s 刷新一次；light sleep 武装后交给唤醒时刷新 */
    if (!s_ls_armed) {
        battery_poll_and_update(false);
    } else if (battery_usb_connected() == false) {
        /* 武装睡眠期（USB 已拔）：趁主循环每 5s 醒来采一次电池电流，
         * 累积放电统计；插回 USB 后自动 dump 统计并清零 */
        battery_drain_log_sample();
    }
    if (!s_ready || app_ui_is_screen_off()) {
        blinking = false;
        next_blink = 0;
        return;
    }

    /* 待机时持续随机做动作：没有排程就排一个，到点播一套；播完自动排下一次。
     * 只在等待状态（ready、亮屏、没在对话）生效，对话中主循环不跑 idle_tick。 */
    if (!app_ui_action_active()) {
        if (!s_act_pending) action_schedule_random();
        action_try_trigger();
    }
    if (app_ui_action_active()) {
        blinking = false;
        next_blink = 0;
        return;
    }
    if (blinking) {
        if (t >= blink_end) {
            blinking = false;
            app_ui_set_frame(UI_FRAME_BASE);
            next_blink = t + 2500 + (int64_t)(esp_random() % 3500);
        }
    } else if (next_blink == 0) {
        next_blink = t + 2500 + (int64_t)(esp_random() % 3500);
    } else if (t >= next_blink) {
        blinking = true;
        blink_end = t + 200;
        app_ui_set_frame(UI_FRAME_SMILE);
    }
}

/* 进入配网：先停掉语音客户端，配网期间不连网关；完成后重启让 WiFi/语音从干净状态启动。
 * 取消或失败不再阻塞等 WiFi，而是交回非阻塞状态机（net_tick）按退避重连。 */
static void enter_provisioning(bool allow_cancel)
{
    ESP_LOGI(TAG, "enter provisioning (allow_cancel=%d)", allow_cancel ? 1 : 0);
    s_ready = false;
    action_cancel_pending();
    app_ui_action_stop();
    light_sleep_disarm();
    s_scr_off_ms = 0;
    app_ui_wake();
    voice_stop_if_running();
    wifi_mgr_disconnect();
    /* 复位网络状态机：配网期间的状态变化不带出来 */
    s_net_last_state = WIFI_STA_IDLE;
    s_net_conn_start_ms = 0;
    s_net_next_retry_ms = 0;
    s_net_retry_delay_ms = NET_RETRY_MIN_MS;
    s_net_text_shown = false;

    esp_err_t err = wifi_ui_run(allow_cancel);
    if (err == ESP_OK) {
        ESP_LOGI(TAG, "provisioning ok, restarting");
        vTaskDelay(pdMS_TO_TICKS(300));
        esp_restart();
    }
    if (err == ESP_ERR_INVALID_STATE) {
        ESP_LOGI(TAG, "provisioning cancelled, restoring wifi");
    } else {
        ESP_LOGW(TAG, "provisioning failed, restoring wifi");
    }
    /* 取消或失败：丢弃配网期间残留的点击事件，交给 net_tick 立即重连（不阻塞主循环） */
    voice_client_flush_events();
    wifi_mgr_disconnect();
    s_net_last_state = wifi_mgr_state();
    s_net_conn_start_ms = 0;
    s_net_next_retry_ms = 0;
    s_net_retry_delay_ms = NET_RETRY_MIN_MS;
    s_net_text_shown = false;
    net_show_text_once("连接中…");
    s_reprov_req = false; /* 配网期间的双击不要带回来 */
    s_last_activity_ms = now_ms();
}

static void app_task(void *arg)
{
    (void)arg;
    uint8_t mac[6] = {0};
    esp_read_mac(mac, ESP_MAC_WIFI_STA);
    /* 用完整 6 字节 eFuse MAC 作为设备 ID（esp32-<12位hex>），避免 3 字节截断撞车 */
    snprintf(s_dev_id, sizeof(s_dev_id), "esp32-%02x%02x%02x%02x%02x%02x",
             mac[0], mac[1], mac[2], mac[3], mac[4], mac[5]);
    ESP_LOGI(TAG, "device=%s", s_dev_id);

    /* 事件队列先建好（常驻）：之后无论有没有网络，UI 的点击/长按/触摸都能进主循环 */
    voice_client_init();
    if (audio_io_init() != ESP_OK) ESP_LOGE(TAG, "audio init failed");
    if (recorder_init() != ESP_OK) ESP_LOGE(TAG, "recorder init failed");
    if (app_ui_init() != ESP_OK) ESP_LOGE(TAG, "ui init failed");
    font_check_boot(); /* 诊断：开机校验字体数据完整性（源/ELF/运行时三方比对） */
    app_ui_set_text("连接中…");
    s_last_activity_ms = now_ms();

    /* AXP2101 只读电量：初始化并显示到 UI（失败不阻塞主流程） */
    if (battery_init() != ESP_OK) {
        ESP_LOGW(TAG, "battery init failed, battery display disabled");
    } else {
        battery_drain_log_boot_check(); /* 上次放电测试未收尾的统计先补打印 */
        battery_poll_and_update(true);
    }
    /* 电源键/BOOT 键双击进入重新配网（长按 PWR 是 PMIC 硬件关机，固件拦不住）。
     * 放在连网之前启动：没有 WiFi/连不上时也能双击重新配网，不会卡死。 */
    if (key_input_start(on_key_double_click) != ESP_OK) {
        ESP_LOGW(TAG, "key input start failed");
    }

    if (wifi_mgr_init() != ESP_OK) ESP_LOGE(TAG, "wifi init failed");
    ESP_LOGI(TAG, "after wifi init: int_free=%u int_largest=%u psram_free=%u",
             (unsigned)heap_caps_get_free_size(MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT),
             (unsigned)heap_caps_get_largest_free_block(MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT),
             (unsigned)heap_caps_get_free_size(MALLOC_CAP_SPIRAM));

    /* 首次开机（NVS 无凭据）或之前配网失败：进入屏幕配网（这是唯一会阻塞主循环的入口，
     * 且必须先把凭据存进 NVS 才能重启，属于用户主动流程） */
    while (!wifi_mgr_has_creds()) {
        ESP_LOGI(TAG, "no wifi creds, entering provisioning");
        if (wifi_ui_run(false) == ESP_OK) {
            ESP_LOGI(TAG, "provisioning ok, restarting");
            vTaskDelay(pdMS_TO_TICKS(300));
            esp_restart();
        }
    }

    /* 不再阻塞等 WiFi：初始化网络状态机后立即进入主循环，由 net_tick 在后台连接。
     * 屏幕、触摸、按键、熄屏、浅睡都照常工作；连上拿 IP 后才启动语音客户端。 */
    s_net_last_state = wifi_mgr_state();
    s_net_conn_start_ms = 0;
    s_net_next_retry_ms = 0;
    s_net_retry_delay_ms = NET_RETRY_MIN_MS;
    s_net_text_shown = false;
    ESP_LOGI(TAG, "entering main loop (net state machine active, int_free=%u int_largest=%u)",
             (unsigned)heap_caps_get_free_size(MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT),
             (unsigned)heap_caps_get_largest_free_block(MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT));

    for (;;) {
        vc_event_t ev;
        /* 主循环轮询周期分级（实测数据驱动）：
         * - 亮屏未武装：60ms（UI 响应）
         * - 熄屏武装浅睡：5000ms。触摸/按键唤醒走 ISR→事件队列立即打断等待
         *   （on_touch_irq / key_task 双击），不依赖本轮询；GPIO 电平唤醒兜底
         *   也在浅睡退出时立即生效。电池实测 1s 轮询是 timer 唤醒全部来源
         *   （8760 次/2.77h），拉长到 5s 后 timer 唤醒降为 1/5，浅睡保持电流占比进一步下降。 */
        int wait_ms = s_ls_armed ? 5000 : 60;
        if (voice_client_wait_event(&ev, wait_ms)) {
            handle_event_idle(&ev);
        }
        net_tick();
        idle_tick();
        if (app_ui_take_touch()) {
            touch_activity();
        }
        if (s_reprov_req) {
            s_reprov_req = false;
            ESP_LOGI(TAG, "key double click: enter provisioning");
            enter_provisioning(true);
            s_reprov_req = false; /* 配网期间的双击不带出到下一轮 */
        }
    }
}

void app_main(void)
{
    /* NVS 必须最先初始化：battery_drain_log_boot_check 的兜底存档
     * （namespace "batt"）在 app_task 早期就要读写，此前 NVS 只在
     * wifi_mgr_init 里初始化（太晚），插线重启后的存档曾静默写失败，
     * 开机历史摘要也因此读不出来（2026-12-22 T5 数据丢失复盘）。
     * wifi_mgr_init 里的 nvs_flash_init 是幂等的，重复调用无副作用。 */
    esp_err_t nvs_err = nvs_flash_init();
    if (nvs_err == ESP_ERR_NVS_NO_FREE_PAGES || nvs_err == ESP_ERR_NVS_NEW_VERSION_FOUND) {
        ESP_ERROR_CHECK(nvs_flash_erase());
        ESP_ERROR_CHECK(nvs_flash_init());
    }
    /* 浅睡诊断：放在最前，开机第一时间打印上次会话的浅睡统计 */
    sleep_diag_init();
    /* 动态调频（DFS）：最高 240MHz，无锁空闲时降到 80MHz。
     * 自动 light sleep 也在开机时一次开启（此时内部 RAM 充裕，S3 的 CPU/tagmem
     * retention 缓冲能够分配成功；运行久了内部 RAM 碎片化会导致分配失败、CPU 无法断电）。
     * 平时用 NO_LIGHT_SLEEP 锁挡住自动浅睡，熄屏 2 分钟后武装 GPIO 唤醒源并释放该锁。 */
    /* 先建锁并上锁，再开启 light sleep，保证从开启第一刻起就不会误入浅睡 */
    if (esp_pm_lock_create(ESP_PM_NO_LIGHT_SLEEP, 0, "app_light_sleep_gate", &s_ls_lock) == ESP_OK && s_ls_lock) {
        esp_err_t lerr = esp_pm_lock_acquire(s_ls_lock);
        if (lerr != ESP_OK) {
            ESP_LOGW(TAG, "light sleep lock acquire failed: %s", esp_err_to_name(lerr));
        }
    } else {
        ESP_LOGW(TAG, "light sleep lock create failed, auto light sleep stays off");
        s_ls_lock = NULL;
    }
    esp_pm_config_t pm_cfg = {
        .max_freq_mhz = 240,
        .min_freq_mhz = 80,
        .light_sleep_enable = (s_ls_lock != NULL),
    };
    esp_err_t pm_err = esp_pm_configure(&pm_cfg);
    if (pm_err == ESP_OK) {
        ESP_LOGI(TAG, "pm configured: max=240MHz min=80MHz light_sleep=%s",
                 s_ls_lock ? "on (locked until screen off)" : "off");
    } else {
        ESP_LOGW(TAG, "pm configure failed: %s", esp_err_to_name(pm_err));
    }
    /* 注册 PM 浅睡 enter/exit 回调（真实进入浅睡的次数与时长靠它们统计） */
    if (pm_err == ESP_OK) sleep_diag_install_pm_callbacks();
    bsp_display_start();
    xTaskCreate(app_task, "app", 12288, NULL, 4, NULL);
}
