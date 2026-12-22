#pragma once
#include <stddef.h>

#ifdef __cplusplus
extern "C" {
#endif

/* 字体数据完整性自检：
 * 1) boot_check：开机时校验 ui_font_22/18 关键字形数据 + cmap，与编译期常量比对。
 * 2) live_check：运行期随时可调（比如气泡更新时），校验同一组数据是否被改坏。
 * 两者用同一张期望表。数据坏 → 说明 PSRAM/flash 读取出错；数据好但屏幕仍错 → 渲染环节错。 */

void font_check_boot(void);   /* 开机一次，打日志 FONTCHK: boot ... */
void font_check_live(const char *where); /* 运行期校验，打日志 FONTCHK: live ...（仅在数据变坏时打印） */

#ifdef __cplusplus
}
#endif
