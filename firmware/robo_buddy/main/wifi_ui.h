#pragma once
#include <stdbool.h>
#include <stdint.h>
#include "esp_err.h"

#ifdef __cplusplus
extern "C" {
#endif

// 阻塞式配网流程（必须在 bsp_display_start() 之后、不持 LVGL 锁时调用）。
// 成功：凭据写入 NVS 并返回 ESP_OK；
// 取消（仅 allow_cancel=true 且用户点“返回”）：返回 ESP_ERR_INVALID_STATE；
// 其他失败：返回 ESP_FAIL。
esp_err_t wifi_ui_run(bool allow_cancel);

#ifdef __cplusplus
}
#endif
