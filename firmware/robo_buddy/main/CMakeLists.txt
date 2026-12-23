idf_component_register(
    SRCS
        "main.c"
        "wifi_mgr.c"
        "wifi_ui.c"
        "audio_io.c"
        "recorder.c"
        "voice_client.c"
        "app_ui.c"
        "key_input.c"
        "battery.c"
        "sleep_diag.c"
        "lwip_timer_suppress.c"
        "font_check.c"
        "ui_font_18.c"
        "ui_font_22.c"
    INCLUDE_DIRS "."
    REQUIRES
        esp_wifi esp_event esp_netif nvs_flash lwip
        esp_websocket_client json
        espressif__esp_codec_dev
        espressif__esp_new_jpeg
        lvgl__lvgl
        espressif__esp_lvgl_adapter
        waveshare__esp32_s3_touch_amoled_1_75c
        esp_hw_support esp_driver_i2s esp_driver_gpio esp_driver_i2c esp_ringbuf esp_timer
        esp_driver_usb_serial_jtag
        esp_pm)

# 字体源文件用 #include "lvgl/lvgl.h"，本项目 include 路径下是 "lvgl.h"
target_compile_definitions(${COMPONENT_LIB} PRIVATE LV_LVGL_H_INCLUDE_SIMPLE)

# 宠物帧图片内嵌进固件（生成 _binary_img_*_jpg_start/_end 与 img_*_jpg_length）
# 方案 B：JPEG 存在 app 分区 Flash，运行时按需解码到 PSRAM。
# 前 3 张为常驻表情（base/smile/mouth），后 8 张只给动作系统按需解码。
target_add_binary_data(${COMPONENT_LIB} "assets/img_base.jpg" BINARY RENAME_TO img_base_jpg)
target_add_binary_data(${COMPONENT_LIB} "assets/img_smile.jpg" BINARY RENAME_TO img_smile_jpg)
target_add_binary_data(${COMPONENT_LIB} "assets/img_mouth.jpg" BINARY RENAME_TO img_mouth_jpg)
target_add_binary_data(${COMPONENT_LIB} "assets/img_sleep1.jpg" BINARY RENAME_TO img_sleep1_jpg)
target_add_binary_data(${COMPONENT_LIB} "assets/img_sleep2.jpg" BINARY RENAME_TO img_sleep2_jpg)
target_add_binary_data(${COMPONENT_LIB} "assets/img_happy2.jpg" BINARY RENAME_TO img_happy2_jpg)
target_add_binary_data(${COMPONENT_LIB} "assets/img_curious1.jpg" BINARY RENAME_TO img_curious1_jpg)
target_add_binary_data(${COMPONENT_LIB} "assets/img_curious2.jpg" BINARY RENAME_TO img_curious2_jpg)
target_add_binary_data(${COMPONENT_LIB} "assets/img_think1.jpg" BINARY RENAME_TO img_think1_jpg)
target_add_binary_data(${COMPONENT_LIB} "assets/img_yawn1.jpg" BINARY RENAME_TO img_yawn1_jpg)
target_add_binary_data(${COMPONENT_LIB} "assets/img_play1.jpg" BINARY RENAME_TO img_play1_jpg)
