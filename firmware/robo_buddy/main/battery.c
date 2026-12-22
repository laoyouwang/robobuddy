#include "battery.h"
#include "esp_log.h"
#include "esp_check.h"
#include "esp_timer.h"
#include "esp_rtc_time.h"
#include "nvs_flash.h"
#include "nvs.h"
#include <inttypes.h>
#include <stdio.h>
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
#define AXP2101_REG_BAT_IH    0x7A   /* 电池电流高 8 位（12 位有符号，0.5mA/LSB） */
#define AXP2101_REG_BAT_IL    0x7B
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

/* ================= 放电功耗记录器 =================
 * 武装睡眠期间主循环每 ~5s 醒来一次，趁机采一次电池电流。
 * 累积统计平均电流/最小最大/采样数，插回 USB 或复位后 dump 出来，
 * 用于回答"熄屏待机 1 小时掉 X% 对应的真实电流是多少"。
 * 不写任何 AXP2101 配置寄存器，纯读。RTC 内存跨软件复位保留。 */

#define DRAIN_MAGIC 0x4244524Eu  /* "BDRN" */

typedef struct {
    uint32_t magic;          /* 有效性标记 */
    uint32_t samples;        /* 采样次数 */
    uint64_t sum_ma;         /* 电流和（mA，有符号，方向以实测为准） */
    int32_t  min_ma;         /* 最小电流 */
    int32_t  max_ma;         /* 最大电流 */
    int64_t  first_rtc_us;   /* 首次采样 RTC 时刻 */
    int64_t  last_rtc_us;    /* 最近采样 RTC 时刻 */
    int      first_pct;      /* 首次采样百分比 */
    int      last_pct;       /* 最近采样百分比 */
} batt_drain_log_t;

static RTC_NOINIT_ATTR batt_drain_log_t s_drain;

static void drain_log_ensure(void)
{
    if (s_drain.magic != DRAIN_MAGIC) {
        memset(&s_drain, 0, sizeof(s_drain));
        s_drain.magic = DRAIN_MAGIC;
    }
}

/* 打印本轮放电统计并清零。同时把摘要写入 NVS（RTC 内存跨烧录复位不可靠，
 * NVS 里的摘要作为兜底追溯依据，下次采样启动时覆盖）。 */
static void drain_log_dump_and_clear(void)
{
    int64_t dur_s = (s_drain.last_rtc_us - s_drain.first_rtc_us) / 1000000LL;
    int avg_ma = s_drain.samples ? (int)(s_drain.sum_ma / (int64_t)s_drain.samples) : 0;
    ESP_LOGI(TAG, "==== DRAIN SESSION ====");
    ESP_LOGI(TAG, "samples=%" PRIu32 " dur=%llds (%.1fmin)",
             s_drain.samples, (long long)dur_s, dur_s / 60.0);
    ESP_LOGI(TAG, "current: avg=%dmA min=%dmA max=%dmA (sign: board-specific, compare with vbus state)",
             avg_ma, (int)s_drain.min_ma, (int)s_drain.max_ma);
    ESP_LOGI(TAG, "percent: %d%% -> %d%% (delta %d%% in %.1fh => %.1f%%/h)",
             s_drain.first_pct, s_drain.last_pct,
             s_drain.last_pct - s_drain.first_pct,
             dur_s / 3600.0,
             dur_s > 0 ? (double)(s_drain.first_pct - s_drain.last_pct) * 3600.0 / (double)dur_s : 0.0);
    ESP_LOGI(TAG, "==== END DRAIN ====");
    /* NVS 兜底存档（失败不影响主流程） */
    nvs_handle_t h;
    if (nvs_open("batt", NVS_READWRITE, &h) == ESP_OK) {
        char summary[96];
        snprintf(summary, sizeof(summary),
                 "s=%" PRIu32 " d=%llds avg=%dmA %d->%d%%",
                 s_drain.samples, (long long)dur_s, avg_ma,
                 s_drain.first_pct, s_drain.last_pct);
        nvs_set_str(h, "last_drain", summary);
        nvs_commit(h);
        nvs_close(h);
    }
    memset(&s_drain, 0, sizeof(s_drain));
    s_drain.magic = DRAIN_MAGIC;
}

/* 主循环武装期醒来时调用（每 ~5s 一次）。I2C 读取失败静默跳过。
 * 检测到 VBUS 在位（插回 USB）→ 结束本轮：dump 统计并清零。 */
void battery_drain_log_sample(void)
{
    if (!s_dev) return;
    drain_log_ensure();

    uint8_t st1 = 0;
    if (axp_read_u8(AXP2101_REG_STATUS1, &st1) == ESP_OK && (st1 & 0x20) != 0) {
        /* USB 在位：非放电测试期。有未收尾的统计就先收尾。 */
        if (s_drain.samples > 0) {
            drain_log_dump_and_clear();
        }
        return;
    }

    int16_t ma = 0;
    uint8_t h = 0, l = 0, pct = 0;
    if (axp_read_u8(AXP2101_REG_BAT_VH, &h) != ESP_OK ||
        axp_read_u8(AXP2101_REG_BAT_VL, &l) != ESP_OK ||
        !battery_read_current_ma(&ma)) {
        return;
    }
    uint16_t mv = (uint16_t)(((h & 0x1F) << 8) | l);
    bool have_pct = axp_read_u8(AXP2101_REG_BAT_PCT, &pct) == ESP_OK && pct <= 100;

    if (s_drain.samples == 0) {
        s_drain.first_rtc_us = (int64_t)esp_rtc_get_time_us();
        s_drain.first_pct = have_pct ? (int)pct : -1;
        s_drain.min_ma = ma;
        s_drain.max_ma = ma;
        ESP_LOGI(TAG, "drain log: start sampling (pct=%d mv=%u ma=%d)",
                 s_drain.first_pct, mv, ma);
    } else {
        if (ma < s_drain.min_ma) s_drain.min_ma = ma;
        if (ma > s_drain.max_ma) s_drain.max_ma = ma;
        if (have_pct) s_drain.last_pct = (int)pct;
    }
    s_drain.samples++;
    s_drain.sum_ma += ma;
    s_drain.last_rtc_us = (int64_t)esp_rtc_get_time_us();
}

/* 开机时调用：①上次会话（复位/断电前）有未 dump 的放电统计就立即补打印；
 * ②从 NVS 读上一次已收尾测试的摘要（RTC 内存跨烧录复位不可靠，NVS 为兜底存档）。 */
void battery_drain_log_boot_check(void)
{
    drain_log_ensure();
    if (s_drain.samples > 0) {
        ESP_LOGI(TAG, "drain log: unfinished session from previous boot");
        drain_log_dump_and_clear();
    }
    nvs_handle_t h;
    if (nvs_open("batt", NVS_READONLY, &h) == ESP_OK) {
        char summary[96] = {0};
        size_t len = sizeof(summary);
        if (nvs_get_str(h, "last_drain", summary, &len) == ESP_OK) {
            ESP_LOGI(TAG, "drain log: last completed test: %s", summary);
        }
        nvs_close(h);
    }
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

bool battery_read_current_ma(int16_t *out_ma)
{
    if (!s_dev || !out_ma) return false;
    uint8_t h = 0, l = 0;
    if (axp_read_u8(AXP2101_REG_BAT_IH, &h) != ESP_OK ||
        axp_read_u8(AXP2101_REG_BAT_IL, &l) != ESP_OK) {
        return false;
    }
    /* 12 位有符号：[3:0]=高 4 位（含符号扩展），[7:0]=低 8 位 */
    int16_t raw = (int16_t)(((h & 0x0F) << 8) | l);
    if (raw & 0x0800) raw |= 0xF000;   /* 符号扩展到 16 位 */
    *out_ma = (int16_t)(raw / 2);      /* 0.5mA/LSB -> mA */
    return true;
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
    info.current_ma = 0;

    if (info.present) {
        uint8_t h = 0, l = 0, pct = 0;
        esp_err_t e1 = axp_read_u8(AXP2101_REG_BAT_VH, &h);
        esp_err_t e2 = axp_read_u8(AXP2101_REG_BAT_VL, &l);
        if (e1 == ESP_OK && e2 == ESP_OK) {
            info.voltage_mv = (uint16_t)(((h & 0x1F) << 8) | l);
        }
        battery_read_current_ma(&info.current_ma);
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
        ESP_LOGI(TAG, "battery: %d%% %umV %dmA present=%d vbus=%d(%umV) charging=%d status=%s",
                 info.percent, info.voltage_mv, info.current_ma, info.present ? 1 : 0,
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

bool battery_usb_connected(void)
{
    if (!s_dev) return false;
    uint8_t st1 = 0;
    if (axp_read_u8(AXP2101_REG_STATUS1, &st1) != ESP_OK) return false;
    return (st1 & 0x20) != 0; /* STATUS1 bit5: VBUS good */
}
