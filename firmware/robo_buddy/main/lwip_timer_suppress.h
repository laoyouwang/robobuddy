#pragma once
#include <stdbool.h>
#include "esp_err.h"

/* lwIP 循环定时器浅睡抑制：
 * suppress=true 摘掉 tcpip 线程超时链表上的全部 lwIP 循环定时器
 * （etharp_tmr/dhcp_coarse_tmr/nd6_tmr 等 1s 周期唤醒源），
 * suppress=false 恢复。熄屏武装浅睡前调用 true，触摸唤醒撤防时调用 false。
 * 摘除期间网络协议栈定时驱动全部暂停——武装期 WiFi 已关停，安全。 */
esp_err_t lwip_timer_suppress(bool suppress);
