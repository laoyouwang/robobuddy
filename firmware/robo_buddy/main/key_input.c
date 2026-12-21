#include "key_input.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "driver/gpio.h"
#include "esp_log.h"
#include "esp_timer.h"

static const char *TAG = "KEY";

#define PWR_GPIO      GPIO_NUM_3 /* PWR 键：经 AXP2101 SYS_OUT 镜像，按下为高 */
#define BOOT_GPIO     GPIO_NUM_0 /* BOOT 键：按下为低（拉低进入下载模式） */

#define POLL_MS       10
#define DEBOUNCE_N    3   /* 连续 3 次采样一致（约 30ms）才算稳定 */
#define CLICK_MIN_MS  30  /* 小于 30ms 视为抖动 */
#define CLICK_MAX_MS  900 /* 超过 900ms 视为长按，不参与双击 */
#define DBL_GAP_MS    550 /* 两次短按间隔上限 */

typedef struct {
    int gpio;
    bool active_level;
    bool last_raw;
    bool pressed;
    int stable;
    int64_t press_ms;
    int64_t last_click_ms;
} key_t;

static key_input_cb_t s_cb = NULL;
static volatile bool s_slow_poll = false;

/* 慢轮询周期：浅睡激活时按键已由 GPIO 唤醒兜底，这里只做兜底扫描 */
#define SLOW_POLL_MS  300

void key_input_set_slow_poll(bool slow)
{
    s_slow_poll = slow;
}

static bool read_pressed(const key_t *k)
{
    return gpio_get_level((gpio_num_t)k->gpio) == (int)k->active_level;
}

static void scan_one(key_t *k, int64_t now)
{
    bool raw = read_pressed(k);
    if (raw != k->last_raw) {
        k->last_raw = raw;
        k->stable = 0;
        return;
    }
    if (k->stable < DEBOUNCE_N) {
        k->stable++;
        if (k->stable < DEBOUNCE_N) return;
    }

    if (raw && !k->pressed) {
        k->pressed = true;
        k->press_ms = now;
        ESP_LOGI(TAG, "gpio%d down", k->gpio);
    } else if (!raw && k->pressed) {
        k->pressed = false;
        int64_t dur = k->press_ms ? (now - k->press_ms) : 0;
        k->press_ms = 0;
        ESP_LOGI(TAG, "gpio%d up (%lldms)", k->gpio, (long long)dur);
        if (dur >= CLICK_MIN_MS && dur <= CLICK_MAX_MS) {
            if (k->last_click_ms && (now - k->last_click_ms) <= DBL_GAP_MS) {
                k->last_click_ms = 0;
                ESP_LOGI(TAG, "gpio%d double click -> reprov", k->gpio);
                if (s_cb) s_cb();
            } else {
                k->last_click_ms = now;
            }
        } else if (dur > CLICK_MAX_MS) {
            /* 长按（含按住 PWR 触发 PMIC 关机）：清掉点击计数，不算双击 */
            k->last_click_ms = 0;
        }
    }
}

static void key_task(void *arg)
{
    (void)arg;
    key_t keys[2] = {
        { .gpio = PWR_GPIO,  .active_level = true  },
        { .gpio = BOOT_GPIO, .active_level = false },
    };
    for (int i = 0; i < 2; i++) {
        keys[i].last_raw = read_pressed(&keys[i]);
        keys[i].stable = 0;
        /* 上电瞬间已按下（如长按 PWR 开机）：标记为已按下但 press_ms=0，
         * 松开时不产生点击，避免开机误触发 */
        keys[i].pressed = keys[i].last_raw;
        keys[i].press_ms = 0;
        keys[i].last_click_ms = 0;
    }
    ESP_LOGI(TAG, "key input started (pwr=%d boot=%d)", gpio_get_level(PWR_GPIO), gpio_get_level(BOOT_GPIO));

    for (;;) {
        int64_t now = esp_timer_get_time() / 1000;
        scan_one(&keys[0], now);
        scan_one(&keys[1], now);
        vTaskDelay(pdMS_TO_TICKS(s_slow_poll ? SLOW_POLL_MS : POLL_MS));
    }
}

esp_err_t key_input_start(key_input_cb_t on_double_click)
{
    s_cb = on_double_click;

    gpio_config_t pwr = {
        .pin_bit_mask = 1ULL << PWR_GPIO,
        .mode = GPIO_MODE_INPUT,
        .pull_up_en = GPIO_PULLUP_DISABLE,
        .pull_down_en = GPIO_PULLDOWN_ENABLE,
        .intr_type = GPIO_INTR_DISABLE,
    };
    esp_err_t err = gpio_config(&pwr);
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "pwr gpio config failed: %s", esp_err_to_name(err));
        return err;
    }
    gpio_config_t boot = {
        .pin_bit_mask = 1ULL << BOOT_GPIO,
        .mode = GPIO_MODE_INPUT,
        .pull_up_en = GPIO_PULLUP_ENABLE,
        .pull_down_en = GPIO_PULLDOWN_DISABLE,
        .intr_type = GPIO_INTR_DISABLE,
    };
    err = gpio_config(&boot);
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "boot gpio config failed: %s", esp_err_to_name(err));
        return err;
    }

    if (xTaskCreate(key_task, "key_input", 3072, NULL, 3, NULL) != pdPASS) {
        ESP_LOGE(TAG, "key task create failed");
        return ESP_ERR_NO_MEM;
    }
    return ESP_OK;
}
