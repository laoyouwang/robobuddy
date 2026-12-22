#pragma once
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include "esp_err.h"

/* 部署注意：voice_client.c 里 VC_WS_URI 为内网 ws:// 硬编码且未带 ?token=，
 * 网关开启 GW_TOKEN 后设备将握手失败。公网部署时需改为 wss + token
 * （服务端需求文档 v1.0 第 10.2 节：公网前必须 wss）。 */
#ifdef __cplusplus
extern "C" {
#endif

typedef enum {
    VC_EV_NONE = 0,
    VC_EV_CONNECTED,    /* WS 已连上（还没 hello） */
    VC_EV_DISCONNECTED, /* WS 断开 / 关闭（auto reconnect 会自动重连） */
    VC_EV_HELLO_OK,     /* 网关 hello_ok，可以开始对话 */
    VC_EV_STARTED,
    VC_EV_ASR,          /* text = heard */
    VC_EV_REPLY,        /* text = reply */
    VC_EV_TTS_START,    /* i1 = gain*100（网关提示的播放增益） */
    VC_EV_TTS_END,      /* i1 = bytes */
    VC_EV_ERROR,        /* text = code（empty/too_short/llm_failed/tts_failed/...） */
    VC_EV_ABORTED,
    VC_EV_TAP,          /* 用户点击屏幕（由 LVGL 回调投递） */
    VC_EV_REPROV,       /* 用户长按屏幕：请求重新配网 */
    VC_EV_TOUCH,        /* 任何触摸按下（由 UI 层直接投递，用于聊天天段内打断/熄屏点亮） */
} vc_ev_type_t;

typedef struct {
    uint8_t type;
    int32_t i1;
    /* UI 气泡上限 TXT_MAX_CHARS=46 字（UTF-8 ≤138B），ASR/回复文本取
     * 前 255B 截断显示足够；512B×12 深的事件队列会多占 3KB 内部堆 */
    char text[256];
} vc_event_t;

/* 一次性初始化事件队列（幂等，常驻不随 voice_client_stop 销毁）：
 * 开机最前面调用，保证没有网络/WS 未启动时 UI 的点击、长按、触摸事件也不丢。 */
esp_err_t voice_client_init(void);

/* 创建事件队列 / PSRAM PCM 环缓冲 / 启动 WS 客户端（自动重连） */
esp_err_t voice_client_start(void);

bool voice_client_connected(void);

bool voice_client_send_json(const char *json);
bool voice_client_send_pcm(const void *buf, size_t len);

/* 供 UI 回调调用：投递一次点击事件（非阻塞，可在 LVGL 线程里调用） */
void voice_client_post_tap(void);

/* 供 UI 回调调用：投递一次长按“重新配网”事件 */
void voice_client_post_reprov(void);

/* 供 UI 回调调用：投递一次触摸按下事件（非阻塞，可在 LVGL 线程里调用） */
void voice_client_post_touch(void);

/* 触摸 ISR 上下文专用：投递唤醒脉冲让堵在 wait_event 的主循环立即醒来
 * （熄屏浅睡武装期主循环 1s 一轮，轻点靠轮询会整段丢失） */
void voice_client_post_touch_isr(void);

/* 停止并销毁 WS 客户端（进入配网前调用），之后可再次 voice_client_start() */
void voice_client_stop(void);

/* 阻塞等待事件，timeout_ms<0 表示永久等待 */
bool voice_client_wait_event(vc_event_t *ev, int timeout_ms);

/* 丢弃当前积压的所有事件（开始新一轮前调用） */
void voice_client_flush_events(void);

/* 从 PSRAM 环缓冲取 TTS PCM；返回字节数，0 表示暂无数据 */
int voice_client_pcm_read(uint8_t *buf, size_t max_len);
void voice_client_pcm_clear(void);

#ifdef __cplusplus
}
#endif
