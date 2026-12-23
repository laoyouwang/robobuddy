/* lwIP 循环定时器浅睡抑制（2026-12-23 T6 复盘产物）
 *
 * 问题：lwIP 的全局循环定时器（etharp_tmr/dhcp_coarse_tmr/nd6_tmr 等）在
 * sys_timeouts_init() 里挂在 tcpip 线程的超时链表上，与 netif 状态无关，
 * esp_wifi_stop() 拦不住。tcpip_timeouts_mbox_fetch() 用
 * xQueueReceive(mbox, sleeptime) 等消息——只要链表上有 1s 周期定时器，
 * tcpip 线程每秒醒一次，tickless 的低功耗窗口被切碎（T6 实测浅睡
 * 4595 次/62min，平均 0.8s/次，掉电 9.3%/h；T2 无此机制 4.3%/h）。
 *
 * 方案：熄屏武装浅睡时，在 tcpip 线程上下文调用 sys_timeouts_deinit()
 * 把全部循环定时器从超时链表摘除；撤防时用 sys_timeouts_init() 原样挂回。
 * 这对官方 API 内部正是按 lwip_cyclic_timers[] 表逐项 un/timeout（timeouts.c
 * L268-287），语义完全一致，且避开了 lwip_cyclic_timer 本身是 static 无法
 * 外部引用的问题（2026-12-23 编译期发现，改用官方对）。
 *
 * 注意：摘除期间任何依赖这些定时器的活动（新建 TCP 连接的 retransmit、
 * DHCP 续租等）都不会被驱动——武装期本来就已 esp_wifi_stop + WS 停止，
 * 不存在这类活动；若武装期内网络被唤醒使用，touch_activity 会先撤防。 */
#include "esp_log.h"
#include "esp_err.h"
#include <string.h>
#include "lwip/timeouts.h"
#include "lwip/tcpip.h"
#include "lwip/priv/tcpip_priv.h"
#include "lwip_timer_suppress.h"

static const char *TAG = "LWIPTMR";

static bool s_suppressed = false;

static err_t suppress_api(struct tcpip_api_call_data *call)
{
    (void)call;
    sys_timeouts_deinit(); /* 摘掉全部循环定时器（官方 API，语义同 sys_timeouts_init 的逆操作） */
    return ERR_OK;
}

static err_t restore_api(struct tcpip_api_call_data *call)
{
    (void)call;
    sys_timeouts_init(); /* 按表重挂全部循环定时器（tcp_tmr 仍保持按需启动约定） */
    return ERR_OK;
}

esp_err_t lwip_timer_suppress(bool suppress)
{
    if (suppress == s_suppressed) return ESP_OK;
    /* 本项目 CONFIG_LWIP_TCPIP_CORE_LOCKING 未开启：tcpip_api_call 走 mbox 分支，
     * tcpip 线程会写 call->err 并 signal call->sem——call 必须是真实结构体，
     * 传 NULL 会空指针崩溃（2026-12-23 接线前对照 tcpip.c 契约发现）。
     * 栈上分配即可：本函数调用线程阻塞等待 tcpip 线程完成，栈生命周期覆盖全程。 */
    struct tcpip_api_call_data call;
    memset(&call, 0, sizeof(call));
    tcpip_api_call_fn fn = suppress ? suppress_api : restore_api;
    err_t err = tcpip_api_call(fn, &call);
    if (err != ERR_OK) {
        ESP_LOGW(TAG, "%s failed: %d", suppress ? "suppress" : "restore", (int)err);
        return ESP_FAIL;
    }
    s_suppressed = suppress;
    ESP_LOGI(TAG, "%s lwip cyclic timers (%s)", suppress ? "suppressed" : "restored",
             suppress ? "light sleep windows clean" : "network active");
    return ESP_OK;
}
