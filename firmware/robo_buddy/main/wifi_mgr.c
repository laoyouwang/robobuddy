#include <string.h>
#include <stdlib.h>
#include <stdbool.h>
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "freertos/event_groups.h"
#include "esp_wifi.h"
#include "esp_event.h"
#include "esp_log.h"
#include "esp_netif.h"
#include "nvs_flash.h"
#include "nvs.h"

#include "wifi_mgr.h"

#define NVS_NS        "robo_wifi"
#define NVS_K_SSID    "ssid"
#define NVS_K_PASS    "pass"
#define MAX_AP_LIST   16
#define CONN_TIMEOUT_MS 6000

static const char *TAG = "WIFI";
static EventGroupHandle_t s_ev;
#define EV_GOT_IP        BIT0
#define EV_CONNECTED     BIT1
#define EV_DISCONNECTED  BIT2

static bool s_inited = false;
static volatile int s_reason = -1;
static volatile wifi_sta_state_t s_sta_state = WIFI_STA_IDLE;

static void wifi_event_handler(void *arg, esp_event_base_t base, int32_t id, void *data)
{
    if (base == WIFI_EVENT) {
        switch (id) {
        case WIFI_EVENT_STA_CONNECTED: {
            wifi_event_sta_connected_t *c = (wifi_event_sta_connected_t *)data;
            ESP_LOGI(TAG, "sta_connected ssid='%s' bssid=%02x:%02x:%02x:%02x:%02x:%02x ch=%d",
                     (char *)c->ssid,
                     c->bssid[0], c->bssid[1], c->bssid[2], c->bssid[3], c->bssid[4], c->bssid[5],
                     c->channel);
            s_sta_state = WIFI_STA_CONNECTED;
            xEventGroupSetBits(s_ev, EV_CONNECTED);
            break;
        }
        case WIFI_EVENT_STA_DISCONNECTED: {
            wifi_event_sta_disconnected_t *d = (wifi_event_sta_disconnected_t *)data;
            s_reason = d->reason;
            ESP_LOGW(TAG, "sta_disconnected reason=%d", d->reason);
            s_sta_state = WIFI_STA_DISCONNECTED;
            xEventGroupSetBits(s_ev, EV_DISCONNECTED);
            break;
        }
        default:
            break;
        }
    } else if (base == IP_EVENT && id == IP_EVENT_STA_GOT_IP) {
        ip_event_got_ip_t *e = (ip_event_got_ip_t *)data;
        ESP_LOGI(TAG, "GOT_IP ip=" IPSTR " gw=" IPSTR,
                 IP2STR(&e->ip_info.ip), IP2STR(&e->ip_info.gw));
        s_sta_state = WIFI_STA_GOT_IP;
        xEventGroupSetBits(s_ev, EV_GOT_IP);
    }
}

wifi_sta_state_t wifi_mgr_state(void)
{
    return s_sta_state;
}

bool wifi_mgr_is_up(void)
{
    return s_sta_state == WIFI_STA_GOT_IP;
}

int wifi_mgr_last_reason(void)
{
    return s_reason;
}

/* 用 NVS 凭据发起一次非阻塞连接：只 set_config + esp_wifi_connect，立即返回，
 * 结果通过事件回调更新 s_sta_state，主循环轮询 wifi_mgr_state() 即可。 */
esp_err_t wifi_mgr_connect_async(void)
{
    if (!s_inited) return ESP_ERR_INVALID_STATE;
    char ssid[33], pass[65];
    if (!wifi_mgr_load_creds(ssid, sizeof(ssid), pass, sizeof(pass))) {
        return ESP_ERR_NOT_FOUND;
    }

    wifi_config_t wc = {0};
    strlcpy((char *)wc.sta.ssid, ssid, sizeof(wc.sta.ssid));
    strlcpy((char *)wc.sta.password, pass, sizeof(wc.sta.password));
    wc.sta.threshold.authmode = pass[0] ? WIFI_AUTH_WPA2_PSK : WIFI_AUTH_OPEN;
    wc.sta.pmf_cfg.capable = true;
    wc.sta.scan_method = WIFI_ALL_CHANNEL_SCAN;
    wc.sta.sort_method = WIFI_CONNECT_AP_BY_SIGNAL;
    wc.sta.failure_retry_cnt = 1;

    xEventGroupClearBits(s_ev, EV_GOT_IP | EV_CONNECTED | EV_DISCONNECTED);
    s_reason = -1;
    esp_err_t err = esp_wifi_set_config(WIFI_IF_STA, &wc);
    if (err != ESP_OK) {
        ESP_LOGW(TAG, "set_config failed: %s", esp_err_to_name(err));
        return err;
    }
    s_sta_state = WIFI_STA_CONNECTING;
    err = esp_wifi_connect();
    if (err != ESP_OK) {
        ESP_LOGW(TAG, "connect failed: %s", esp_err_to_name(err));
        s_sta_state = WIFI_STA_DISCONNECTED;
        return err;
    }
    ESP_LOGI(TAG, "async connect ssid='%s'", ssid);
    return ESP_OK;
}

static int scan_and_dump(wifi_ap_record_t **out)
{
    wifi_scan_config_t cfg = {
        .ssid = NULL, .bssid = NULL, .channel = 0, .show_hidden = false,
        .scan_type = WIFI_SCAN_TYPE_ACTIVE,
        /* 驻留时间加长一点，尽量扫到弱信号 AP（-80dBm 以下） */
        .scan_time.active.min = 120, .scan_time.active.max = 400,
    };
    *out = NULL;
    esp_err_t err = esp_wifi_scan_start(&cfg, true);
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "scan start failed: %s", esp_err_to_name(err));
        return 0;
    }
    uint16_t n = 0;
    esp_wifi_scan_get_ap_num(&n);
    wifi_ap_record_t *recs = calloc(n ? n : 1, sizeof(*recs));
    if (!recs) return 0;
    esp_wifi_scan_get_ap_records(&n, recs);
    for (int i = 0; i < n; i++) {
        ESP_LOGD(TAG, "AP ssid='%s' bssid=%02x:%02x:%02x:%02x:%02x:%02x ch=%d rssi=%d auth=%d",
                 (char *)recs[i].ssid,
                 recs[i].bssid[0], recs[i].bssid[1], recs[i].bssid[2],
                 recs[i].bssid[3], recs[i].bssid[4], recs[i].bssid[5],
                 recs[i].primary, recs[i].rssi, (int)recs[i].authmode);
    }
    *out = recs;
    return n;
}

static bool try_connect_bssid(const char *ssid, const char *pass,
                              const uint8_t bssid[6], int channel, int rssi,
                              int *reason_out)
{
    wifi_config_t wc = {0};
    strlcpy((char *)wc.sta.ssid, ssid, sizeof(wc.sta.ssid));
    strlcpy((char *)wc.sta.password, pass ? pass : "", sizeof(wc.sta.password));
    wc.sta.threshold.authmode = (pass && pass[0]) ? WIFI_AUTH_WPA2_PSK : WIFI_AUTH_OPEN;
    wc.sta.pmf_cfg.capable = true;
    wc.sta.scan_method = WIFI_FAST_SCAN;
    wc.sta.failure_retry_cnt = 1;
    memcpy(wc.sta.bssid, bssid, 6);
    wc.sta.bssid_set = true;
    wc.sta.channel = (uint8_t)channel;

    xEventGroupClearBits(s_ev, EV_GOT_IP | EV_CONNECTED | EV_DISCONNECTED);
    s_reason = -1;
    s_sta_state = WIFI_STA_CONNECTING;
    ESP_ERROR_CHECK(esp_wifi_set_config(WIFI_IF_STA, &wc));
    ESP_LOGI(TAG, "TRY bssid=%02x:%02x:%02x:%02x:%02x:%02x ch=%d rssi=%d",
             bssid[0], bssid[1], bssid[2], bssid[3], bssid[4], bssid[5], channel, rssi);
    esp_wifi_connect();
    EventBits_t bits = xEventGroupWaitBits(s_ev, EV_GOT_IP | EV_DISCONNECTED,
                                           pdFALSE, pdFALSE, pdMS_TO_TICKS(CONN_TIMEOUT_MS));
    if (bits & EV_GOT_IP) {
        ESP_LOGI(TAG, "RESULT=GOT_IP");
        return true;
    }
    if (reason_out) *reason_out = (bits & EV_DISCONNECTED) ? s_reason : -1;
    ESP_LOGW(TAG, "RESULT=%s reason=%d", (bits & EV_DISCONNECTED) ? "DISCONNECTED" : "TIMEOUT", s_reason);
    esp_wifi_disconnect();
    vTaskDelay(pdMS_TO_TICKS(300));
    xEventGroupClearBits(s_ev, EV_DISCONNECTED | EV_CONNECTED);
    return false;
}

void wifi_mgr_set_ps(bool enable)
{
    if (!s_inited) return;
    esp_err_t err = esp_wifi_set_ps(enable ? WIFI_PS_MIN_MODEM : WIFI_PS_NONE);
    if (err != ESP_OK) {
        ESP_LOGW(TAG, "set_ps(%d) failed: %s", enable ? 1 : 0, esp_err_to_name(err));
    }
}

void wifi_mgr_set_ps_level(int level)
{
    if (!s_inited) return;
    esp_err_t err = esp_wifi_set_ps((level >= 1) ? WIFI_PS_MAX_MODEM : WIFI_PS_MIN_MODEM);
    if (err != ESP_OK) {
        ESP_LOGW(TAG, "set_ps_level(%d) failed: %s", level, esp_err_to_name(err));
    } else {
        ESP_LOGI(TAG, "wifi ps level -> %s", (level >= 1) ? "MAX_MODEM (deep)" : "MIN_MODEM");
    }
}

/* WiFi 硬件级开关（熄屏深睡用）：
 * - off：esp_wifi_stop()，WiFi 任务停跑、radio 断电，不再产生任何 WiFi 唤醒
 *   （电池实测 WiFi 唤醒占浅睡唤醒 64%，是熄屏掉电主因，见 2026-12-22 日志）
 * - on：esp_wifi_start()，回到初始 STA 状态（IDLE），由上层重新发起连接
 * 注意：start() 后 s_sta_state 归 IDLE、需要重连（约 2~5s），由 net 状态机驱动。 */
esp_err_t wifi_mgr_power_off(void)
{
    if (!s_inited) return ESP_ERR_INVALID_STATE;
    esp_err_t err = esp_wifi_stop();
    if (err != ESP_OK) {
        ESP_LOGW(TAG, "wifi stop failed: %s", esp_err_to_name(err));
        return err;
    }
    s_sta_state = WIFI_STA_IDLE;
    s_reason = -1;
    ESP_LOGI(TAG, "wifi powered off (deep sleep power save)");
    return ESP_OK;
}

esp_err_t wifi_mgr_power_on(void)
{
    if (!s_inited) return ESP_ERR_INVALID_STATE;
    esp_err_t err = esp_wifi_start();
    if (err != ESP_OK) {
        ESP_LOGW(TAG, "wifi start failed: %s", esp_err_to_name(err));
        return err;
    }
    ESP_LOGI(TAG, "wifi powered on, reconnecting");
    return ESP_OK;
}

esp_err_t wifi_mgr_init(void)
{
    if (s_inited) return ESP_OK;

    esp_err_t ret = nvs_flash_init();
    if (ret == ESP_ERR_NVS_NO_FREE_PAGES || ret == ESP_ERR_NVS_NEW_VERSION_FOUND) {
        ESP_ERROR_CHECK(nvs_flash_erase());
        ret = nvs_flash_init();
    }
    ESP_ERROR_CHECK(ret);
    ESP_ERROR_CHECK(esp_netif_init());
    ESP_ERROR_CHECK(esp_event_loop_create_default());
    esp_netif_create_default_wifi_sta();

    esp_log_level_set("wifi", ESP_LOG_WARN);

    wifi_init_config_t cfg = WIFI_INIT_CONFIG_DEFAULT();
    ESP_ERROR_CHECK(esp_wifi_init(&cfg));

    s_ev = xEventGroupCreate();
    ESP_ERROR_CHECK(esp_event_handler_instance_register(WIFI_EVENT, ESP_EVENT_ANY_ID, &wifi_event_handler, NULL, NULL));
    ESP_ERROR_CHECK(esp_event_handler_instance_register(IP_EVENT, ESP_EVENT_ANY_ID, &wifi_event_handler, NULL, NULL));

    ESP_ERROR_CHECK(esp_wifi_set_mode(WIFI_MODE_STA));
    /* 默认开启 modem sleep（每个 DTIM 醒来收缓存包），待机/熄屏省电；
     * 对话录音/上传/TTS 期间由主流程切回 WIFI_PS_NONE 降低下行抖动。 */
    ESP_ERROR_CHECK(esp_wifi_set_ps(WIFI_PS_MIN_MODEM));
    ESP_ERROR_CHECK(esp_wifi_start());
    vTaskDelay(pdMS_TO_TICKS(500));

    s_inited = true;
    return ESP_OK;
}

/* ---------------- NVS 凭据 ---------------- */

bool wifi_mgr_load_creds(char *ssid, size_t ssid_size, char *pass, size_t pass_size)
{
    if (!ssid || !pass || ssid_size < 2 || pass_size < 2) return false;
    ssid[0] = '\0';
    pass[0] = '\0';

    nvs_handle_t h;
    if (nvs_open(NVS_NS, NVS_READONLY, &h) != ESP_OK) return false;
    size_t sl = ssid_size;
    bool ok = (nvs_get_str(h, NVS_K_SSID, ssid, &sl) == ESP_OK) && ssid[0] != '\0';
    if (ok) {
        size_t pl = pass_size;
        if (nvs_get_str(h, NVS_K_PASS, pass, &pl) != ESP_OK) {
            pass[0] = '\0';
        }
    }
    nvs_close(h);
    return ok;
}

bool wifi_mgr_has_creds(void)
{
    char ssid[33], pass[65];
    return wifi_mgr_load_creds(ssid, sizeof(ssid), pass, sizeof(pass));
}

esp_err_t wifi_mgr_save_creds(const char *ssid, const char *pass)
{
    if (!ssid || !ssid[0]) return ESP_ERR_INVALID_ARG;
    nvs_handle_t h;
    esp_err_t err = nvs_open(NVS_NS, NVS_READWRITE, &h);
    if (err != ESP_OK) return err;
    err = nvs_set_str(h, NVS_K_SSID, ssid);
    if (err == ESP_OK) err = nvs_set_str(h, NVS_K_PASS, pass ? pass : "");
    if (err == ESP_OK) err = nvs_commit(h);
    nvs_close(h);
    ESP_LOGI(TAG, "creds saved ssid='%s' err=%d", ssid, (int)err);
    return err;
}

esp_err_t wifi_mgr_clear_creds(void)
{
    nvs_handle_t h;
    esp_err_t err = nvs_open(NVS_NS, NVS_READWRITE, &h);
    if (err != ESP_OK) return err;
    nvs_erase_key(h, NVS_K_SSID);
    nvs_erase_key(h, NVS_K_PASS);
    err = nvs_commit(h);
    nvs_close(h);
    return err;
}

/* ---------------- 扫描 / 连接 ---------------- */

int wifi_mgr_scan(wifi_ap_record_t **out)
{
    if (!out) return 0;
    *out = NULL;
    if (!s_inited) return 0;

    wifi_ap_record_t *recs = NULL;
    int n = scan_and_dump(&recs);
    if (n <= 0) {
        free(recs);
        return 0;
    }

    wifi_ap_record_t *uniq = calloc((size_t)n, sizeof(*uniq));
    if (!uniq) {
        free(recs);
        return 0;
    }
    int m = 0;
    for (int i = 0; i < n; i++) {
        if (recs[i].ssid[0] == '\0') continue;
        if (recs[i].rssi <= -127) continue;
        int found = -1;
        for (int j = 0; j < m; j++) {
            if (strcmp((char *)uniq[j].ssid, (char *)recs[i].ssid) == 0) {
                found = j;
                break;
            }
        }
        if (found < 0) {
            uniq[m++] = recs[i];
        } else if (recs[i].rssi > uniq[found].rssi) {
            uniq[found] = recs[i];
        }
    }
    free(recs);

    /* 按 RSSI 从强到弱插入排序 */
    for (int i = 1; i < m; i++) {
        wifi_ap_record_t key = uniq[i];
        int j = i - 1;
        while (j >= 0 && uniq[j].rssi < key.rssi) {
            uniq[j + 1] = uniq[j];
            j--;
        }
        uniq[j + 1] = key;
    }
    if (m > MAX_AP_LIST) m = MAX_AP_LIST;
    *out = uniq;
    return m;
}

static bool try_connect_plain(const char *ssid, const char *pass, int *reason_out)
{
    wifi_config_t wc = {0};
    strlcpy((char *)wc.sta.ssid, ssid, sizeof(wc.sta.ssid));
    strlcpy((char *)wc.sta.password, pass ? pass : "", sizeof(wc.sta.password));
    wc.sta.threshold.authmode = (pass && pass[0]) ? WIFI_AUTH_WPA2_PSK : WIFI_AUTH_OPEN;
    wc.sta.pmf_cfg.capable = true;
    wc.sta.scan_method = WIFI_ALL_CHANNEL_SCAN;
    wc.sta.sort_method = WIFI_CONNECT_AP_BY_SIGNAL;
    wc.sta.failure_retry_cnt = 1;

    xEventGroupClearBits(s_ev, EV_GOT_IP | EV_CONNECTED | EV_DISCONNECTED);
    s_reason = -1;
    s_sta_state = WIFI_STA_CONNECTING;
    ESP_ERROR_CHECK(esp_wifi_set_config(WIFI_IF_STA, &wc));
    ESP_LOGI(TAG, "TRY plain ssid='%s'", ssid);
    esp_wifi_connect();
    EventBits_t bits = xEventGroupWaitBits(s_ev, EV_GOT_IP | EV_DISCONNECTED,
                                           pdFALSE, pdFALSE, pdMS_TO_TICKS(CONN_TIMEOUT_MS));
    if (bits & EV_GOT_IP) {
        ESP_LOGI(TAG, "RESULT=GOT_IP (plain)");
        return true;
    }
    if (reason_out) *reason_out = (bits & EV_DISCONNECTED) ? s_reason : -1;
    ESP_LOGW(TAG, "RESULT=%s reason=%d (plain)", (bits & EV_DISCONNECTED) ? "DISCONNECTED" : "TIMEOUT", s_reason);
    esp_wifi_disconnect();
    vTaskDelay(pdMS_TO_TICKS(300));
    xEventGroupClearBits(s_ev, EV_DISCONNECTED | EV_CONNECTED);
    return false;
}

esp_err_t wifi_mgr_connect(const char *ssid, const char *pass, int *reason_out)
{
    if (!s_inited) return ESP_ERR_INVALID_STATE;
    if (!ssid || !ssid[0]) return ESP_ERR_INVALID_ARG;
    if (reason_out) *reason_out = -1;
    if (!pass) pass = "";

    wifi_ap_record_t *recs = NULL;
    int n = scan_and_dump(&recs);

    bool connected = false;
    int tried = 0;
    int last_reason = -1;
    for (int r = 0; r < 4 && tried < 4; r++) {
        int best = -1;
        for (int i = 0; i < n; i++) {
            if (strcmp((char *)recs[i].ssid, ssid) != 0) continue;
            if (recs[i].rssi == -127) continue;
            if (best < 0 || recs[i].rssi > recs[best].rssi) best = i;
        }
        if (best < 0) break;
        wifi_ap_record_t ap = recs[best];
        recs[best].rssi = -127;
        if (try_connect_bssid(ssid, pass, ap.bssid, ap.primary, ap.rssi, &last_reason)) {
            connected = true;
            break;
        }
        tried++;
    }
    free(recs);

    if (!connected) {
        /* 逐个 BSSID 的认证帧都没得到响应时，退回按 SSID 自动选 AP 再试一次 */
        connected = try_connect_plain(ssid, pass, &last_reason);
    }
    if (reason_out) *reason_out = last_reason;
    if (!connected) {
        ESP_LOGE(TAG, "connect failed ssid='%s' reason=%d", ssid, last_reason);
        return ESP_FAIL;
    }
    wifi_ap_record_t ap;
    if (esp_wifi_sta_get_ap_info(&ap) == ESP_OK) {
        ESP_LOGI(TAG, "AP_INFO ssid='%s' ch=%d rssi=%d", (char *)ap.ssid, ap.primary, ap.rssi);
    }
    return ESP_OK;
}

esp_err_t wifi_mgr_connect_once(void)
{
    char ssid[33], pass[65];
    if (!wifi_mgr_load_creds(ssid, sizeof(ssid), pass, sizeof(pass))) {
        return ESP_ERR_NOT_FOUND;
    }
    return wifi_mgr_connect(ssid, pass, NULL);
}

void wifi_mgr_disconnect(void)
{
    if (!s_inited) return;
    esp_wifi_disconnect();
    s_sta_state = WIFI_STA_IDLE;
    vTaskDelay(pdMS_TO_TICKS(200));
}

void wifi_mgr_abort_connect(void)
{
    if (!s_inited) return;
    esp_wifi_disconnect();
    s_sta_state = WIFI_STA_IDLE;
}
