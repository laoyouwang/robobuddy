#pragma once
#include <stdbool.h>
#include <stdint.h>
#include "esp_err.h"

#ifdef __cplusplus
extern "C" {
#endif

#define REC_FRAME 3200 /* 100ms @16kHz/16bit/mono */

typedef struct {
    const char *err;     /* NULL=成功；否则 "silence"/"too_short"/"aborted"/"interrupted"/"audio" */
    const uint8_t *pre;  /* 预滚 300ms（时间正序） */
    int pre_len;         /* 字节数 */
    const uint8_t *body; /* 语音段（头尾已裁剪） */
    int body_len;        /* 字节数 */
    int bytes;           /* pre_len + body_len */
    int total_ms;        /* 录音总时长 */
    int speech_ms;       /* 开口后累计时长 */
    int keep_ms;         /* 实际上传时长 */
    int peak;            /* 全程峰值 */
    int floor;           /* 估计底噪 RMS */
} recorder_result_t;

esp_err_t recorder_init(void);

/* 阻塞执行一次 VAD 录音；should_abort 非空时每 100ms 调用一次，返回 true 则中止并返回 err="aborted"。
 * wait_ms 是等待用户开口的最长时间（连续对话模式用较长等待，如 10000ms）。
 * 返回的指针在下次调用前有效。 */
const recorder_result_t *recorder_run_ex(bool (*should_abort)(void), int wait_ms);

#define recorder_run(should_abort) recorder_run_ex((should_abort), 6000)

#ifdef __cplusplus
}
#endif
