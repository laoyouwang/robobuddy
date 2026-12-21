#include "battery.h"
#include "esp_log.h"
#include "esp_check.h"
#include "driver/i2c_master.h"
#include "bsp/esp-bsp.h"

static const char *TAG = "BATT";

#define AXP2101_ADDR          0x34
#define AXP2101_REG_STATUS1   0x00
#define AXP2101_REG_STATUS2   0x01
#define AXP2101_REG_IC_TYPE   0x03
#define AXP2101_REG_ADC_CTRL  0x30
#define AXP2101_REG_BAT_VH    0x34
#define AXP2101_REG_BAT_VL    0x35
#define AXP2101_REG_VBUS_VH   0x38
#define AXP2101_REG_VBUS_VL   0x39
#define AXP2101_REG_BAT_PCT   0xA4
#define AXP2101_CHIP_ID       0x4A

#define I2C_TIMEOUT_MS        100

static i2c_master_dev_handle_t s_dev = NULL;
static battery_info_t s_info;
static bool s_have_last = false;
static battery_info_t s_last;

static esp_err_t axp_read(uint8_t reg, uint8_t *data, size_t len)
{
    if (!s_dev || !data || len == 0) return ESP_ERR_INVALID_STATE;
    return i2c_master_transmit_receive(s_dev, &reg, 1, data, len, I2C_TIMEOUT_MS);
}

static esp_err_t axp_write(uint8_t reg, uint8_t val)
{
    if (!s_dev) return ESP_ERR_INVALID_STATE;
    uint8_t buf[2] = {reg, val};
    return i2c_master_transmit(s_dev, buf, sizeof(buf), I2C_TIMEOUT_MS);
}

static esp_err_t axp_read_u8(uint8_t reg, uint8_t *val)
{
    return axp_read(reg, val, 1);
}

const char *battery_chg_status_name(uint8_t status)
{
    switch (status & 0x07) {
    case 0: return "tri_charge";
    case 1: return "pre_charge";
    case 2: return "cc_charge";
    case 3: return "cv_charge";
    case 4: return "charge_done";
    case 5: return "not_charge";
    default: return "unknown";
    }
}

bool battery_poll(battery_info_t *out)
{
    if (!s_dev) return false;

    uint8_t st1 = 0, st2 = 0;
    if (axp_read_u8(AXP2101_REG_STATUS1, &st1) != ESP_OK ||
        axp_read_u8(AXP2101_REG_STATUS2, &st2) != ESP_OK) {
        /* 读取失败时保留 valid 标记但清掉 present，避免 UI 显示过期数据 */
        s_info.valid = false;
        s_info.present = false;
        s_info.vbus = false;
        s_info.charging = false;
        s_info.percent = -1;
        if (out) *out = s_info;
        return false;
    }

    battery_info_t info = {0};
    info.valid = true;
    info.present = (st1 & 0x08) != 0;               /* STATUS1 bit3: battery connected */
    bool vbus_good = (st1 & 0x20) != 0;             /* STATUS1 bit5: VBUS good */
    info.vbus = ((st2 & 0x08) == 0) && vbus_good;   /* STATUS2 bit3 == 0 且 VBUS good */
    info.charging = ((st2 >> 5) == 0x01);
    info.chg_status = (uint8_t)(st2 & 0x07);
    info.percent = -1;
    info.voltage_mv = 0;
    info.vbus_mv = 0;

    if (info.present) {
        uint8_t h = 0, l = 0, pct = 0;
        esp_err_t e1 = axp_read_u8(AXP2101_REG_BAT_VH, &h);
        esp_err_t e2 = axp_read_u8(AXP2101_REG_BAT_VL, &l);
        if (e1 == ESP_OK && e2 == ESP_OK) {
            info.voltage_mv = (uint16_t)(((h & 0x1F) << 8) | l);
        }
        if (axp_read_u8(AXP2101_REG_BAT_PCT, &pct) == ESP_OK && pct <= 100) {
            info.percent = (int)pct;
        }
    }
    if (info.vbus) {
        uint8_t h = 0, l = 0;
        if (axp_read_u8(AXP2101_REG_VBUS_VH, &h) == ESP_OK &&
            axp_read_u8(AXP2101_REG_VBUS_VL, &l) == ESP_OK) {
            info.vbus_mv = (uint16_t)(((h & 0x3F) << 8) | l);
        }
    }

    s_info = info;
    if (out) *out = info;

    bool changed = !s_have_last ||
                   s_last.present != info.present ||
                   s_last.vbus != info.vbus ||
                   s_last.charging != info.charging ||
                   s_last.chg_status != info.chg_status ||
                   s_last.percent != info.percent ||
                   (s_last.voltage_mv / 50) != (info.voltage_mv / 50);
    if (changed) {
        ESP_LOGI(TAG, "battery: %d%% %umV present=%d vbus=%d(%umV) charging=%d status=%s",
                 info.percent, info.voltage_mv, info.present ? 1 : 0,
                 info.vbus ? 1 : 0, info.vbus_mv, info.charging ? 1 : 0,
                 battery_chg_status_name(info.chg_status));
        s_last = info;
        s_have_last = true;
    }
    return true;
}

const battery_info_t *battery_get(void)
{
    return &s_info;
}

esp_err_t battery_init(void)
{
    if (s_dev) {
        battery_poll(NULL);
        return ESP_OK;
    }

    i2c_master_bus_handle_t bus = bsp_i2c_get_handle();
    if (!bus) {
        ESP_LOGE(TAG, "i2c bus not available");
        return ESP_FAIL;
    }
    i2c_device_config_t dev_cfg = {
        .dev_addr_length = I2C_ADDR_BIT_LEN_7,
        .device_address = AXP2101_ADDR,
        .scl_speed_hz = 100000,
    };
    esp_err_t err = i2c_master_bus_add_device(bus, &dev_cfg, &s_dev);
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "add device failed: %s", esp_err_to_name(err));
        s_dev = NULL;
        return err;
    }

    uint8_t chip_id = 0;
    err = axp_read_u8(AXP2101_REG_IC_TYPE, &chip_id);
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "read chip id failed: %s", esp_err_to_name(err));
        i2c_master_bus_rm_device(s_dev);
        s_dev = NULL;
        return ESP_FAIL;
    }
    if (chip_id != AXP2101_CHIP_ID) {
        ESP_LOGW(TAG, "unexpected AXP2101 chip id 0x%02x (expect 0x%02x)", chip_id, AXP2101_CHIP_ID);
        /* 继续尝试读取，不直接删除设备：兼容可能的 ID 差异，读取失败会由 poll 标记 invalid */
    }

    /* 只读方案：仅使能电池电压/VBUS/系统/温度 ADC 通道（读改写 0x30，清 bit1 TS pin），
     * 不写充电配置、不切换电源轨、不改中断设置。 */
    uint8_t adc = 0;
    if (axp_read_u8(AXP2101_REG_ADC_CTRL, &adc) == ESP_OK) {
        uint8_t want = (uint8_t)((adc | 0x1D) & ~0x02); /* bit4/3/2/0 置 1，bit1 清 0 */
        if (want != adc) {
            esp_err_t we = axp_write(AXP2101_REG_ADC_CTRL, want);
            if (we != ESP_OK) {
                ESP_LOGW(TAG, "adc channel ctrl write failed: %s", esp_err_to_name(we));
            } else {
                ESP_LOGI(TAG, "adc channel ctrl 0x%02x -> 0x%02x", adc, want);
            }
        }
    } else {
        ESP_LOGW(TAG, "adc channel ctrl read failed");
    }

    bool ok = battery_poll(NULL);
    ESP_LOGI(TAG, "battery init %s chip_id=0x%02x pct=%d mv=%u present=%d",
             ok ? "ok" : "read_failed", chip_id, s_info.percent, s_info.voltage_mv,
             s_info.present ? 1 : 0);
    return ok ? ESP_OK : ESP_FAIL;
}
