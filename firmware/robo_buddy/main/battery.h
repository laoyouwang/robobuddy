#pragma once
#include <stdbool.h>
#include <stdint.h>
#include "esp_err.h"

#ifdef __cplusplus
extern "C" {
#endif

typedef struct {
    bool valid;            /* PMU 通信正常、芯片 ID 匹配 */
    bool present;          /* 检测到电池接入 */
    bool vbus;             /* 外部 VBUS/USB 接入 */
    bool charging;         /* 当前处于充电状态（STATUS2[7:5] == 1） */
    uint8_t chg_status;    /* STATUS2[2:0]：0 涓流 / 1 预充 / 2 恒流 / 3 恒压 / 4 充满 / 5 未充电 */
    uint16_t voltage_mv;   /* 电池电压 mV */
    uint16_t vbus_mv;      /* VBUS 电压 mV（无 VBUS 时为 0） */
    int percent;           /* 0..100，未知为 -1 */
} battery_info_t;

/*
 * 只读方式接入 AXP2101（I2C 0x34）：
 *  - 校验芯片 ID，开启电池/VBUS/系统电压 ADC 通道（仅改 0x30 ADC_CHANNEL_CTRL）；
 *  - 不修改充电电流/截止电压/电源轨/中断掩码等任何配置，避免影响板上供电；
 *  - 读取电池电压、电量百分比、充电状态、VBUS 状态；
 *  - AXP2101 不提供实时电流读数，电池真实电流需外部仪表测量或按时间估算。
 */
esp_err_t battery_init(void);

/* 重新读取一次 PMU 并更新缓存；返回 true 表示本次读取成功。
 * 状态变化或首次读取时打印一条日志。 */
bool battery_poll(battery_info_t *out);

/* 最近一次成功读取的缓存值 */
const battery_info_t *battery_get(void);

const char *battery_chg_status_name(uint8_t status);

#ifdef __cplusplus
}
#endif
