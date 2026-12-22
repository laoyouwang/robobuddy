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
    int16_t current_ma;    /* 电池电流 mA（读数失败时为 0）；符号方向实测校准：
                            * 拔线放电状态下读到的符号即放电方向 */
    int percent;           /* 0..100，未知为 -1 */
} battery_info_t;

/*
 * 只读方式接入 AXP2101（I2C 0x34）：
 *  - 校验芯片 ID，开启电池电压/电池电流/VBUS/系统/温度 ADC 通道（仅改 0x30 ADC_CHANNEL_CTRL）；
 *  - 不修改充电电流/截止电压/电源轨/中断掩码等任何配置，避免影响板上供电；
 *  - 读取电池电压、电池电流（0x7A/0x7B，12 位有符号，0.5mA/LSB）、
 *    电量百分比、充电状态、VBUS 状态。
 */
esp_err_t battery_init(void);

/* 重新读取一次 PMU 并更新缓存；返回 true 表示本次读取成功。
 * 状态变化或首次读取时打印一条日志。 */
bool battery_poll(battery_info_t *out);

/* 最近一次成功读取的缓存值 */
const battery_info_t *battery_get(void);

/* USB/VBUS 供电是否在线（直接读 AXP2101 STATUS1 bit5 vbus_good，
 * 不依赖 poll 缓存；读取失败视为未连接，宁可少睡不可误睡掉 USB）。
 * 用于 light sleep 武装判断：比 usb_serial_jtag_is_connected() 可靠——
 * USJ 的 SOF 检测会被主机 USB suspend 误判成断开。 */
bool battery_usb_connected(void);

const char *battery_chg_status_name(uint8_t status);

/* 读一次电池电流（mA，12 位有符号 0.5mA/LSB，符号正=充电 负=放电，以实测为准）。
 * 独立于 poll 缓存：light sleep 武装期主循环醒来时可随时补采，
 * 用于放电测试记录熄屏期间的真实功耗。读取失败返回 false。 */
bool battery_read_current_ma(int16_t *out_ma);

/* 放电功耗记录器：武装睡眠期间主循环醒来时调用（每 ~5s 一次）。
 * 采电池电流/电压/百分比并累积统计；检测到 USB 在位自动结束并 dump。
 * 数据放 RTC 内存，软件复位不丢；开机时配合 battery_drain_log_boot_check 补收尾。 */
void battery_drain_log_sample(void);

/* 开机补收尾：上次会话（复位/断电前）有未 dump 的放电统计就立即打印。 */
void battery_drain_log_boot_check(void);

#ifdef __cplusplus
}
#endif
