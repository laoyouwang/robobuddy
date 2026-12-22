#include <string.h>
#include <stdlib.h>
#include <math.h>
#include <stdbool.h>
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "esp_log.h"
#include "esp_heap_caps.h"
#include "audio_io.h"
#include "recorder.h"

static const char *TAG = "REC";

#define CHUNK          REC_FRAME
#define MAX_CHUNKS     80   /* 8000ms / 100ms */
#define POP_SKIP       4    /* 触摸后跳过前 4 块，避开拍击爆音 */
#define FLOOR_CHUNKS   8    /* 底噪校准块数（取最小） */
#define START_RMS      550  /* 开口阈值下限（配合更高 mic 增益，允许稍远/小声） */
#define SIL_RMS        350  /* 静音阈值下限 */
#define AGC_TARGET     18000 /* 上传前归一化目标峰值（约 -5dBFS，利于 ASR） */
#define AGC_MAX_Q8     (4 * 256) /* 最大软件放大 4 倍（12dB） */
#define PREROLL        3    /* 预滚 3 块 = 0.3s */
#define WAIT_MS        6000 /* 等待开口最长时间 */
#define TRAIL_MS       1200 /* 结束静音时长 */
#define MAX_MS         8000 /* 最长录音 */
#define MIN_BYTES      16000 /* 有效语音下限 0.5s */

static uint8_t *s_sp = NULL;       /* MAX_CHUNKS * CHUNK (PSRAM) */
static uint8_t *s_pre_ring = NULL; /* PREROLL * CHUNK */
static uint8_t *s_pre_out = NULL;  /* PREROLL * CHUNK，开口时刻的时间正序拷贝 */
static uint16_t s_rms[MAX_CHUNKS];
static int16_t s_tmp[CHUNK / 2];
static recorder_result_t s_res;

esp_err_t recorder_init(void)
{
    if (s_sp && s_pre_ring && s_pre_out) return ESP_OK;
    if (!s_sp) {
        s_sp = heap_caps_malloc((size_t)MAX_CHUNKS * CHUNK, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    }
    if (!s_pre_ring) {
        /* 预滚环 9.6KB：必须显式走 PSRAM。≤16KB 的 malloc 受
         * CONFIG_SPIRAM_MALLOC_ALWAYSINTERNAL=16384 影响会优先吃内部 RAM，
         * 而 19.2KB×2 是内部堆最大的闲杂占用（2026-12-22 内存预算审计） */
        s_pre_ring = heap_caps_malloc((size_t)PREROLL * CHUNK, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    }
    if (!s_pre_out) {
        s_pre_out = heap_caps_malloc((size_t)PREROLL * CHUNK, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    }
    if (!s_sp || !s_pre_ring || !s_pre_out) {
        ESP_LOGE(TAG, "alloc failed sp=%p ring=%p out=%p", s_sp, s_pre_ring, s_pre_out);
        return ESP_ERR_NO_MEM;
    }
    return ESP_OK;
}

static uint32_t calc_rms(const int16_t *p, int n, int *peak)
{
    uint64_t sum = 0;
    for (int i = 0; i < n; i++) {
        int32_t v = p[i];
        sum += (uint64_t)((int64_t)v * v);
        int32_t a = v < 0 ? -v : v;
        if (a > *peak) *peak = a;
    }
    if (n <= 0) return 0;
    double r = sqrt((double)sum / (double)n);
    if (r != r) return 0; /* NaN 防御 */
    return (uint32_t)(r + 0.5);
}

static inline int imax(int a, int b) { return a > b ? a : b; }
static inline int imin(int a, int b) { return a < b ? a : b; }

/* 对 int16 PCM 就地乘以 q8 增益（q8=256 为 1.0），带软限幅防溢出 */
static void apply_gain_q8(int16_t *p, int n, int q8)
{
    for (int i = 0; i < n; i++) {
        int32_t v = ((int32_t)p[i] * q8) >> 8;
        if (v > 32000) v = 32000;
        if (v < -32000) v = -32000;
        p[i] = (int16_t)v;
    }
}

const recorder_result_t *recorder_run_ex(bool (*should_abort)(void), int wait_ms)
{
    recorder_result_t *r = &s_res;
    memset(r, 0, sizeof(*r));
    if (wait_ms <= 0) wait_ms = WAIT_MS;
    if (wait_ms > 30000) wait_ms = 30000;

    if (!s_sp && recorder_init() != ESP_OK) {
        r->err = "audio";
        return r;
    }

    int pre_w = 0, pre_n = 0;
    int pre_count_saved = 0, pre_start_saved = 0;
    int sp_n = 0;
    bool started = false, calibrated = false;
    int skip_left = POP_SKIP, floor_n = 0, start_hits = 0;
    int floor_min = -1, floor = 300;
    int start_thr = START_RMS, sil_thr = SIL_RMS;
    int sil_ms = 0, total_ms = 0, peak_all = 0;
    bool aborted = false, read_fail = false;

    if (audio_io_record_begin() != ESP_OK) {
        r->err = "audio";
        return r;
    }

    while (1) {
        if (should_abort && should_abort()) {
            aborted = true;
            break;
        }
        int n = audio_io_record_read(s_tmp, CHUNK);
        if (n != CHUNK) {
            read_fail = true;
            break;
        }
        total_ms += 100;
        uint32_t rms = calc_rms(s_tmp, CHUNK / 2, &peak_all);

        if (!started) {
            memcpy(s_pre_ring + pre_w * CHUNK, s_tmp, CHUNK);
            pre_w = (pre_w + 1) % PREROLL;
            if (pre_n < PREROLL) pre_n++;
        }

        if (skip_left > 0) {
            skip_left--;
        } else if (!calibrated) {
            if (floor_min < 0 || (int)rms < floor_min) floor_min = (int)rms;
            floor_n++;
            if ((int)rms > START_RMS) start_hits++;
            else start_hits = 0;

            if (start_hits >= 2) {
                floor = floor_min >= 0 ? floor_min : 300;
                calibrated = true;
                started = true;
                pre_count_saved = pre_n;
                pre_start_saved = (pre_n == PREROLL) ? pre_w : 0;
                ESP_LOGI(TAG, "VAD_SPEECH early rms=%u at_ms=%d thr=%d", (unsigned)rms, total_ms, start_thr);
            } else if (floor_n >= FLOOR_CHUNKS) {
                floor = floor_min >= 0 ? floor_min : 300;
                start_thr = imax(START_RMS, floor * 3);
                sil_thr = imax(SIL_RMS, floor * 2);
                calibrated = true;
                ESP_LOGI(TAG, "VAD_CAL floor=%d start=%d sil=%d", floor, start_thr, sil_thr);
            }
        } else if (!started) {
            if ((int)rms > start_thr) {
                start_hits++;
                if (start_hits >= 2) {
                    started = true;
                    pre_count_saved = pre_n;
                    pre_start_saved = (pre_n == PREROLL) ? pre_w : 0;
                    ESP_LOGI(TAG, "VAD_SPEECH rms=%u at_ms=%d", (unsigned)rms, total_ms);
                }
            } else {
                start_hits = 0;
            }
            if (!started && total_ms >= wait_ms) {
                break;
            }
        } else {
            if (sp_n < MAX_CHUNKS) {
                memcpy(s_sp + (size_t)sp_n * CHUNK, s_tmp, CHUNK);
                s_rms[sp_n] = (uint16_t)(rms > 65535 ? 65535 : rms);
                sp_n++;
            }
            if ((int)rms < start_thr) {
                if (floor_min < 0 || (int)rms < floor_min) floor_min = (int)rms;
                floor = floor_min;
                start_thr = imax(START_RMS, floor * 3);
                sil_thr = imax(SIL_RMS, imin(floor * 2, 1200));
            }
            if ((int)rms < sil_thr) {
                sil_ms += 100;
                if (sil_ms >= TRAIL_MS) break;
            } else {
                sil_ms = 0;
            }
            if (total_ms >= MAX_MS) break;
        }
    }

    audio_io_record_end();

    r->total_ms = total_ms;
    r->peak = peak_all;
    r->floor = floor;

    if (aborted) {
        r->err = "aborted";
        return r;
    }
    if (read_fail) {
        ESP_LOGE(TAG, "read failed at %dms", total_ms);
        r->err = "audio";
        return r;
    }
    if (!started) {
        ESP_LOGI(TAG, "VAD_TIMEOUT silence %dms floor=%d peak=%d", total_ms, floor, peak_all);
        r->err = "silence";
        return r;
    }
    if (sp_n <= 0) {
        r->err = "silence";
        return r;
    }

    /* 预滚：开口时刻的环形队列拷贝为时间正序 */
    for (int k = 0; k < pre_count_saved; k++) {
        int idx = (pre_start_saved + k) % PREROLL;
        memcpy(s_pre_out + (size_t)k * CHUNK, s_pre_ring + (size_t)idx * CHUNK, CHUNK);
    }

    /* 头尾静音裁剪（块级） */
    int head = 0, tail = sp_n - 1;
    while (head <= tail && (int)s_rms[head] < sil_thr) head++;
    while (tail >= head && (int)s_rms[tail] < sil_thr) tail--;
    if (tail - head + 1 < 8) {
        head = 0;
        tail = sp_n - 1;
    }
    if (tail < head) {
        head = 0;
        tail = sp_n - 1;
    }
    int keep_head = imax(0, head - 2);
    int keep_tail = imin(sp_n - 1, tail + 2);
    int keep_chunks = keep_tail - keep_head + 1;

    r->pre = s_pre_out;
    r->pre_len = pre_count_saved * CHUNK;
    r->body = s_sp + (size_t)keep_head * CHUNK;
    r->body_len = keep_chunks * CHUNK;
    r->bytes = r->pre_len + r->body_len;
    r->speech_ms = sp_n * 100;
    r->keep_ms = r->bytes / 32; /* 32 字节/ms */

    /* 上传前自动电平归一化：把语音段峰值拉到 AGC_TARGET，最多放大 4 倍（12dB）。
     * 网关和云端 ASR 不做归一化，远场/小声录音不放大时识别率会明显下降。 */
    {
        int agc_peak = 0;
        int16_t *pp = (int16_t *)s_pre_out;
        for (int i = 0; i < r->pre_len / 2; i++) {
            int a = pp[i] < 0 ? -pp[i] : pp[i];
            if (a > agc_peak) agc_peak = a;
        }
        int16_t *bp = (int16_t *)r->body;
        for (int i = 0; i < r->body_len / 2; i++) {
            int a = bp[i] < 0 ? -bp[i] : bp[i];
            if (a > agc_peak) agc_peak = a;
        }
        if (agc_peak > 0 && agc_peak < AGC_TARGET) {
            int q8 = (AGC_TARGET * 256) / agc_peak;
            if (q8 > AGC_MAX_Q8) q8 = AGC_MAX_Q8;
            if (q8 > 256) {
                apply_gain_q8((int16_t *)s_pre_out, r->pre_len / 2, q8);
                apply_gain_q8((int16_t *)r->body, r->body_len / 2, q8);
                ESP_LOGI(TAG, "AGC peak=%d gain=%.2fx", agc_peak, q8 / 256.0);
            }
        }
    }

    ESP_LOGI(TAG, "TRIM speech=%dms keep=%dms head_cut=%dms tail_cut=%dms thr=%d pre=%dms",
             sp_n * 100, r->keep_ms, head * 100, (sp_n - 1 - tail) * 100, sil_thr, pre_count_saved * 100);

    if (r->bytes < MIN_BYTES) {
        ESP_LOGI(TAG, "VAD_TOO_SHORT bytes=%d", r->bytes);
        r->err = "too_short";
        return r;
    }
    r->err = NULL;
    return r;
}
