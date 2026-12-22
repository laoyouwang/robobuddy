#pragma once
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include "esp_err.h"
#include "esp_wifi.h"

#ifdef __cplusplus
extern "C" {
#endif

// 一次性初始化 NVS / netif / event loop / WiFi STA（内部幂等）。
esp_err_t wifi_mgr_init(void);

// ---- 凭据持久化（NVS 命名空间 robo_wifi） ----
bool wifi_mgr_has_creds(void);
bool wifi_mgr_load_creds(char *ssid, size_t ssid_size, char *pass, size_t pass_size);
esp_err_t wifi_mgr_save_creds(const char *ssid, const char *pass);
esp_err_t wifi_mgr_clear_creds(void);

// 扫描附近 AP：按 SSID 去重保留最强，按 RSSI 从强到弱排序。
// 返回数量（<=0 表示无结果/失败），*out 需调用方 free()。
int wifi_mgr_scan(wifi_ap_record_t **out);

// 用给定凭据连接：按 RSSI 尝试同名 BSSID 最多 4 个，失败后按 SSID 自动选 AP 再试一次。
// reason_out 返回最后一次断开原因码（WIFI_REASON_*），-1 表示超时/未知。
esp_err_t wifi_mgr_connect(const char *ssid, const char *pass, int *reason_out);

// 用 NVS 中保存的凭据连接（无凭据返回 ESP_ERR_NOT_FOUND）。
esp_err_t wifi_mgr_connect_once(void);

// 断开当前 STA 连接（未连接时安全）。
void wifi_mgr_disconnect(void);

// 动态开关 WiFi modem sleep：enable=true -> WIFI_PS_MIN_MODEM，false -> WIFI_PS_NONE。
void wifi_mgr_set_ps(bool enable);

// WiFi 省电等级：normal=MIN_MODEM（待机/亮屏），deep=MAX_MODEM（熄屏浅睡，收包间隔拉长到多 beacon）。
void wifi_mgr_set_ps_level(int level); // 0=normal, 1=deep

// WiFi 硬件级开关（熄屏深睡省电）：off 后 radio 断电零唤醒；on 后回到 IDLE 需重新连接。
esp_err_t wifi_mgr_power_off(void);
esp_err_t wifi_mgr_power_on(void);

// ---- 非阻塞连接状态（供主循环状态机轮询） ----
typedef enum {
    WIFI_STA_IDLE = 0,        // 尚未连接/已主动断开
    WIFI_STA_CONNECTING,      // 正在扫描/认证
    WIFI_STA_CONNECTED,       // L2 已连上，等 DHCP 拿 IP
    WIFI_STA_GOT_IP,          // 可用（有 IP）
    WIFI_STA_DISCONNECTED,    // 本次连接失败/断开（含 AP 不存在）
} wifi_sta_state_t;

wifi_sta_state_t wifi_mgr_state(void);
bool wifi_mgr_is_up(void);
int wifi_mgr_last_reason(void);

// 用 NVS 中保存的凭据发起一次非阻塞连接（只调用一次 esp_wifi_connect，立即返回）。
// 结果通过 wifi_mgr_state() 轮询；无凭据返回 ESP_ERR_NOT_FOUND。
esp_err_t wifi_mgr_connect_async(void);

// 中止正在进行的连接尝试/断开当前连接，并把状态置回 WIFI_STA_IDLE（非阻塞）。
void wifi_mgr_abort_connect(void);

#ifdef __cplusplus
}
#endif
