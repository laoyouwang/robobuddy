#include "audio_io.h"
#include "esp_log.h"
#include "bsp/esp-bsp.h"
#include "esp_codec_dev.h"

static const char *TAG = "AUDIO";

#define AUDIO_VOLUME_PCT   100
/* ES7210 增益档位是离散的：0~30dB 按 3dB 步进，之后只有 34.5/36/37.5dB。
 * 30dB（旧值）拾音太近，37.5dB（上一版）周边声音全收进来。
 * 34.5dB 为中间档，目标拾音距离 30~60cm（2026-12-22）。 */
#define AUDIO_MIC_GAIN_DB  34.5f

static esp_codec_dev_handle_t s_spk = NULL;
static esp_codec_dev_handle_t s_mic = NULL;
static bool s_rec_open = false;
static bool s_play_open = false;

// 设备端与网关统一：16kHz / 16bit / mono（mclk_multiple=0 -> 256x）
static esp_codec_dev_sample_info_t s_fs = {
    .bits_per_sample = 16,
    .channel = 1,
    .channel_mask = 0,
    .sample_rate = 16000,
    .mclk_multiple = 0,
};

esp_err_t audio_io_init(void)
{
    if (s_spk && s_mic) {
        return ESP_OK;
    }
    if (!s_spk) {
        s_spk = bsp_audio_codec_speaker_init();
    }
    if (!s_mic) {
        s_mic = bsp_audio_codec_microphone_init();
    }
    if (!s_spk || !s_mic) {
        ESP_LOGE(TAG, "codec init failed spk=%p mic=%p", s_spk, s_mic);
        return ESP_FAIL;
    }

    // 关键：esp_codec_dev_new 里 volume=0(-50dB) / mic_gain=0dB，esp_codec_dev_open 末尾
    // 的 _update_codec_setting 会把这两个默认值写进硬件，必须显式设置并保存进句柄。
    esp_codec_dev_set_out_vol(s_spk, AUDIO_VOLUME_PCT);
    esp_codec_dev_set_in_gain(s_mic, AUDIO_MIC_GAIN_DB);
    /* 确保初始化完成后 I2S 通道是关闭的：不持有 APB PM 锁，待机可进自动 light sleep */
    bsp_audio_channels_set(false, false);

    ESP_LOGI(TAG, "audio init ok (vol=%d%% mic_gain=%.1fdB)", AUDIO_VOLUME_PCT, AUDIO_MIC_GAIN_DB);
    return ESP_OK;
}

esp_err_t audio_io_record_begin(void)
{
    if (!s_mic) return ESP_ERR_INVALID_STATE;
    if (s_play_open) {
        ESP_LOGE(TAG, "speaker is still open");
        return ESP_ERR_INVALID_STATE;
    }
    int ret = esp_codec_dev_open(s_mic, &s_fs);
    if (ret != ESP_CODEC_DEV_OK) {
        ESP_LOGE(TAG, "mic open failed: %d", ret);
        return ESP_FAIL;
    }
    s_rec_open = true;
    return ESP_OK;
}

int audio_io_record_read(void *buf, size_t len)
{
    if (!s_rec_open || !buf || len == 0) return -1;
    int ret = esp_codec_dev_read(s_mic, buf, (int)len);
    if (ret != ESP_CODEC_DEV_OK) {
        ESP_LOGW(TAG, "mic read failed: %d", ret);
        return -2;
    }
    return (int)len;
}

void audio_io_record_end(void)
{
    if (!s_rec_open) return;
    esp_codec_dev_close(s_mic);
    /* codec_dev_close 只关 RX；set_fs 内部可能把 TX 打开（时钟主设备），这里统一收起，
     * 释放 I2S 驱动的 APB PM 锁，待机才能进入自动 light sleep。 */
    bsp_audio_channels_set(false, false);
    s_rec_open = false;
}

esp_err_t audio_io_play_begin(void)
{
    if (!s_spk) return ESP_ERR_INVALID_STATE;
    if (s_rec_open) {
        ESP_LOGE(TAG, "microphone is still open");
        return ESP_ERR_INVALID_STATE;
    }
    int ret = esp_codec_dev_open(s_spk, &s_fs);
    if (ret != ESP_CODEC_DEV_OK) {
        ESP_LOGE(TAG, "spk open failed: %d", ret);
        return ESP_FAIL;
    }
    s_play_open = true;
    return ESP_OK;
}

esp_err_t audio_io_play_write(const void *buf, size_t len)
{
    if (!s_play_open || !buf || len == 0) return ESP_ERR_INVALID_STATE;
    int ret = esp_codec_dev_write(s_spk, (void *)buf, (int)len);
    return ret == ESP_CODEC_DEV_OK ? ESP_OK : ESP_FAIL;
}

void audio_io_play_end(void)
{
    if (!s_play_open) return;
    esp_codec_dev_close(s_spk);
    bsp_audio_channels_set(false, false);
    s_play_open = false;
}
