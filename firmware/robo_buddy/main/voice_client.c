#include <string.h>
#include <stdio.h>
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "freertos/queue.h"
#include "freertos/ringbuf.h"
#include "esp_log.h"
#include "esp_heap_caps.h"
#include "esp_websocket_client.h"
#include "cJSON.h"
#include "voice_client.h"

static const char *TAG = "VC";

#define VC_WS_URI          "ws://150.158.106.241:8787"
#define VC_WS_BUF_SIZE     4096
#define VC_WS_TASK_STACK   8192
#define VC_WS_TASK_PRIO    5
#define VC_PCM_RING_BYTES  (256 * 1024) /* 8s @ 16kHz/16bit/mono，放 PSRAM */
#define VC_EVQ_LEN         12
/* 长回复 JSON 上限：网关 MAX_TOKENS=500，中文 500 token 可产出 ~2KB UTF-8，
 * 加 JSON 包装会超 1024；截断后 JSON 解析失败整条回复被丢弃（审查发现，2026-12-22）。 */
#define VC_TEXT_MAX        4096

static esp_websocket_client_handle_t s_ws = NULL;
/* 事件队列与 WS 客户端解耦：由 voice_client_init() 一次性创建并常驻。
 * 无论网络/WiFi 是否连上、WS 是否已停掉重连，UI 层的点击/长按/触摸都能可靠投递到主循环。 */
static QueueHandle_t s_evq = NULL;
static RingbufHandle_t s_pcm_rb = NULL;
static volatile uint32_t s_pcm_drops = 0;

/* 以下仅在 WS 任务回调（持锁）里使用
 * s_txt 放 PSRAM（init 时动态分配）：4096B 静态数组曾把内部 RAM 最大的连续块
 * 压到 8KB 以下，导致 WS 任务栈（8KB+TCB）分配失败、WS 永远连不上（2026-12-22）。 */
static char *s_txt = NULL;
static int s_txt_len = 0;

static void push_event(vc_ev_type_t type, const char *text, int32_t i1)
{
    if (!s_evq) return;
    vc_event_t ev;
    memset(&ev, 0, sizeof(ev));
    ev.type = (uint8_t)type;
    ev.i1 = i1;
    if (text) {
        strlcpy(ev.text, text, sizeof(ev.text));
    }
    if (xQueueSend(s_evq, &ev, 0) != pdTRUE) {
        ESP_LOGW(TAG, "evq full, drop type=%d", (int)type);
    }
}

static void handle_json(const char *json)
{
    cJSON *root = cJSON_Parse(json);
    if (!root) {
        ESP_LOGW(TAG, "bad json: %.120s", json);
        return;
    }
    const cJSON *jt = cJSON_GetObjectItemCaseSensitive(root, "type");
    const char *t = (cJSON_IsString(jt) && jt->valuestring) ? jt->valuestring : "";
    if (strcmp(t, "hello_ok") == 0) {
        push_event(VC_EV_HELLO_OK, NULL, 0);
    } else if (strcmp(t, "started") == 0) {
        push_event(VC_EV_STARTED, NULL, 0);
    } else if (strcmp(t, "asr") == 0) {
        const cJSON *jh = cJSON_GetObjectItemCaseSensitive(root, "heard");
        push_event(VC_EV_ASR, cJSON_IsString(jh) ? jh->valuestring : "", 0);
    } else if (strcmp(t, "reply") == 0) {
        const cJSON *jr = cJSON_GetObjectItemCaseSensitive(root, "text");
        push_event(VC_EV_REPLY, cJSON_IsString(jr) ? jr->valuestring : "", 0);
    } else if (strcmp(t, "tts_start") == 0) {
        const cJSON *jg = cJSON_GetObjectItemCaseSensitive(root, "gain");
        int32_t gain100 = 100;
        if (cJSON_IsNumber(jg)) {
            gain100 = (int32_t)(jg->valuedouble * 100.0 + 0.5);
        }
        push_event(VC_EV_TTS_START, NULL, gain100);
    } else if (strcmp(t, "tts_end") == 0) {
        const cJSON *jb = cJSON_GetObjectItemCaseSensitive(root, "bytes");
        push_event(VC_EV_TTS_END, NULL, cJSON_IsNumber(jb) ? (int32_t)jb->valuedouble : 0);
    } else if (strcmp(t, "error") == 0) {
        const cJSON *jc = cJSON_GetObjectItemCaseSensitive(root, "code");
        push_event(VC_EV_ERROR, cJSON_IsString(jc) ? jc->valuestring : "", 0);
    } else if (strcmp(t, "aborted") == 0) {
        push_event(VC_EV_ABORTED, NULL, 0);
    } else if (strcmp(t, "pong") == 0) {
        /* ignore */
    } else {
        ESP_LOGD(TAG, "json type=%s", t);
    }
    cJSON_Delete(root);
}

static void handle_data(const esp_websocket_event_data_t *ev)
{
    if (ev->op_code == WS_TRANSPORT_OPCODES_TEXT) {
        if (ev->payload_offset == 0) s_txt_len = 0;
        int n = ev->data_len;
        if (n < 0) n = 0;
        if (s_txt_len + n < VC_TEXT_MAX) {
            memcpy(s_txt + s_txt_len, ev->data_ptr, (size_t)n);
            s_txt_len += n;
        }
        if (ev->payload_offset + ev->data_len >= ev->payload_len) {
            s_txt[s_txt_len] = 0;
            s_txt_len = 0;
            handle_json(s_txt);
        }
    } else if (ev->op_code == WS_TRANSPORT_OPCODES_BINARY || ev->op_code == WS_TRANSPORT_OPCODES_CONT) {
        if (!s_pcm_rb || ev->data_len <= 0) return;
        if (xRingbufferSend(s_pcm_rb, ev->data_ptr, (size_t)ev->data_len, 0) != pdTRUE) {
            s_pcm_drops += (uint32_t)ev->data_len;
            ESP_LOGW(TAG, "pcm ring full, drop %d (total %u)", ev->data_len, (unsigned)s_pcm_drops);
        }
    }
}

static void ws_event_handler(void *arg, esp_event_base_t base, int32_t id, void *data)
{
    (void)arg;
    (void)base;
    esp_websocket_event_data_t *ev = (esp_websocket_event_data_t *)data;
    switch (id) {
    case WEBSOCKET_EVENT_CONNECTED:
        ESP_LOGI(TAG, "ws connected");
        push_event(VC_EV_CONNECTED, NULL, 0);
        break;
    case WEBSOCKET_EVENT_DISCONNECTED:
    case WEBSOCKET_EVENT_CLOSED:
        ESP_LOGW(TAG, "ws disconnected/closed id=%d", (int)id);
        push_event(VC_EV_DISCONNECTED, NULL, 0);
        break;
    case WEBSOCKET_EVENT_ERROR:
        ESP_LOGW(TAG, "ws error type=%d handshake=%d", (int)ev->error_handle.error_type,
                 ev->error_handle.esp_ws_handshake_status_code);
        break;
    case WEBSOCKET_EVENT_DATA:
        handle_data(ev);
        break;
    default:
        break;
    }
}

/* 一次性初始化事件队列（幂等）：放在开机最前面调用，保证没有网络时 UI 触摸/长按事件也不丢 */
esp_err_t voice_client_init(void)
{
    if (!s_txt) {
        s_txt = heap_caps_malloc(VC_TEXT_MAX, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
        if (!s_txt) {
            ESP_LOGE(TAG, "s_txt alloc failed");
            return ESP_ERR_NO_MEM;
        }
    }
    if (s_evq) return ESP_OK;
    s_evq = xQueueCreate(VC_EVQ_LEN, sizeof(vc_event_t));
    if (!s_evq) {
        ESP_LOGE(TAG, "evq alloc failed");
        return ESP_ERR_NO_MEM;
    }
    return ESP_OK;
}

esp_err_t voice_client_start(void)
{
    if (s_ws) return ESP_OK;
    if (voice_client_init() != ESP_OK) return ESP_ERR_NO_MEM;

    /* 复用常驻队列，但先清空上次停止前残留的旧 WS 事件（如断开），
     * 避免恢复连接瞬间被旧 VC_EV_DISCONNECTED 干扰。 */
    {
        vc_event_t tmp;
        while (xQueueReceive(s_evq, &tmp, 0) == pdTRUE) {
        }
    }

    s_pcm_rb = xRingbufferCreateWithCaps(VC_PCM_RING_BYTES, RINGBUF_TYPE_BYTEBUF,
                                         MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    if (!s_pcm_rb) {
        ESP_LOGE(TAG, "pcm ring alloc failed");
        return ESP_ERR_NO_MEM;
    }

    esp_websocket_client_config_t cfg = {
        .uri = VC_WS_URI,
        .transport = WEBSOCKET_TRANSPORT_OVER_TCP,
        .buffer_size = VC_WS_BUF_SIZE,
        .task_prio = VC_WS_TASK_PRIO,
        .task_name = "ws_client",
        .task_stack = VC_WS_TASK_STACK,
        .network_timeout_ms = 5000,
        .reconnect_timeout_ms = 2000,
        .disable_auto_reconnect = false,
        .enable_close_reconnect = true,
        .ping_interval_sec = 15,
        .pingpong_timeout_sec = 30,
    };
    s_ws = esp_websocket_client_init(&cfg);
    if (!s_ws) {
        ESP_LOGE(TAG, "ws init failed");
        if (s_pcm_rb) {
            vRingbufferDeleteWithCaps(s_pcm_rb);
            s_pcm_rb = NULL;
        }
        return ESP_FAIL;
    }
    esp_websocket_register_events(s_ws, WEBSOCKET_EVENT_ANY, ws_event_handler, NULL);
    ESP_LOGI(TAG, "ws start: int_largest=%u int_free=%u psram_free=%u",
             (unsigned)heap_caps_get_largest_free_block(MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT),
             (unsigned)heap_caps_get_free_size(MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT),
             (unsigned)heap_caps_get_free_size(MALLOC_CAP_SPIRAM));
    if (esp_websocket_client_start(s_ws) != ESP_OK) {
        ESP_LOGE(TAG, "ws start failed");
        esp_websocket_client_destroy(s_ws);
        s_ws = NULL;
        if (s_pcm_rb) {
            vRingbufferDeleteWithCaps(s_pcm_rb);
            s_pcm_rb = NULL;
        }
        return ESP_FAIL;
    }
    ESP_LOGI(TAG, "voice client started uri=%s", VC_WS_URI);
    return ESP_OK;
}

void voice_client_stop(void)
{
    if (s_ws) {
        esp_websocket_client_stop(s_ws);
        esp_websocket_client_destroy(s_ws);
        s_ws = NULL;
    }
    if (s_pcm_rb) {
        vRingbufferDeleteWithCaps(s_pcm_rb);
        s_pcm_rb = NULL;
    }
    /* 注意：s_evq 常驻不删，留给 UI 事件继续投递（下次 voice_client_start 复用） */
    ESP_LOGI(TAG, "voice client stopped");
}

bool voice_client_connected(void)
{
    return s_ws && esp_websocket_client_is_connected(s_ws);
}

bool voice_client_send_json(const char *json)
{
    if (!json || !voice_client_connected()) return false;
    int len = (int)strlen(json);
    int ret = esp_websocket_client_send_text(s_ws, json, len, pdMS_TO_TICKS(800));
    if (ret != len) {
        ESP_LOGW(TAG, "send_json failed ret=%d len=%d", ret, len);
        return false;
    }
    return true;
}

bool voice_client_send_pcm(const void *buf, size_t len)
{
    if (!buf || len == 0 || !voice_client_connected()) return false;
    int ret = esp_websocket_client_send_bin(s_ws, (const char *)buf, (int)len, pdMS_TO_TICKS(2000));
    if (ret != (int)len) {
        ESP_LOGW(TAG, "send_pcm failed ret=%d len=%d", ret, (int)len);
        return false;
    }
    return true;
}

void voice_client_post_tap(void)
{
    push_event(VC_EV_TAP, NULL, 0);
}

void voice_client_post_reprov(void)
{
    push_event(VC_EV_REPROV, NULL, 0);
}

void voice_client_post_touch(void)
{
    push_event(VC_EV_TOUCH, NULL, 0);
}

/* 触摸 ISR 上下文专用的唤醒脉冲：让堵在 voice_client_wait_event() 里的主循环
 * 立即返回（熄屏浅睡武装期主循环 1s 才轮询一次 INT 电平，轻点几十 ms 就松手，
 * 靠轮询会整段丢失——实测"摸好几次才亮屏"的根因）。
 * ISR 安全：xQueueSendFromISR + 端口级 yield。 */
void voice_client_post_touch_isr(void)
{
    if (!s_evq) return;
    vc_event_t ev;
    memset(&ev, 0, sizeof(ev));
    ev.type = (uint8_t)VC_EV_TOUCH;
    BaseType_t woken = pdFALSE;
    if (xQueueSendFromISR(s_evq, &ev, &woken) == pdTRUE && woken == pdTRUE) {
        portYIELD_FROM_ISR();
    }
}

bool voice_client_wait_event(vc_event_t *ev, int timeout_ms)
{
    if (!ev) return false;
    if (!s_evq) {
        /* 队列都还没建（极端早期）：按超时休眠，避免空转 */
        if (timeout_ms > 0) vTaskDelay(pdMS_TO_TICKS(timeout_ms));
        return false;
    }
    TickType_t ticks = timeout_ms < 0 ? portMAX_DELAY : pdMS_TO_TICKS(timeout_ms);
    return xQueueReceive(s_evq, ev, ticks) == pdTRUE;
}

void voice_client_flush_events(void)
{
    if (!s_evq) return;
    vc_event_t tmp;
    while (xQueueReceive(s_evq, &tmp, 0) == pdTRUE) {
    }
}

int voice_client_pcm_read(uint8_t *buf, size_t max_len)
{
    if (!s_pcm_rb || !buf || max_len == 0) return 0;
    size_t n = 0;
    uint8_t *p = (uint8_t *)xRingbufferReceiveUpTo(s_pcm_rb, &n, 0, max_len);
    if (!p) return 0;
    if (n > 0) {
        if (n > max_len) n = max_len;
        memcpy(buf, p, n);
    }
    vRingbufferReturnItem(s_pcm_rb, p);
    return (int)n;
}

void voice_client_pcm_clear(void)
{
    if (!s_pcm_rb) return;
    size_t n = 0;
    for (;;) {
        uint8_t *p = (uint8_t *)xRingbufferReceiveUpTo(s_pcm_rb, &n, 0, 4096);
        if (!p) break;
        vRingbufferReturnItem(s_pcm_rb, p);
        if (n == 0) break;
    }
}
