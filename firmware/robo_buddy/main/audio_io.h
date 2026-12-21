#pragma once
#include <stddef.h>
#include "esp_err.h"

#ifdef __cplusplus
extern "C" {
#endif

// 初始化扬声器(ES8311)与麦克风(ES7210)句柄，并设置音量/增益。
esp_err_t audio_io_init(void);

// 录音（16kHz / 16bit / mono）：打开麦克风。扬声器必须已关闭。
esp_err_t audio_io_record_begin(void);
// 读一块 PCM，len 为期望字节数（如 3200 = 100ms）。返回读到的字节数，负值表示出错。
int audio_io_record_read(void *buf, size_t len);
void audio_io_record_end(void);

// 播放（16kHz / 16bit / mono）：打开扬声器。麦克风必须已关闭。
esp_err_t audio_io_play_begin(void);
esp_err_t audio_io_play_write(const void *buf, size_t len);
void audio_io_play_end(void);

#ifdef __cplusplus
}
#endif
