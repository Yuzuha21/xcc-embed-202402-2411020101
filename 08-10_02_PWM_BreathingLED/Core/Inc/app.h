/**
  ******************************************************************************
  * @file    app.h
  * @brief   实验4：PWM 呼吸灯 应用层接口
  *          三种灯效（常亮/闪烁/呼吸）+ 按键中断消抖切换
  ******************************************************************************
  */
#ifndef __APP_H__
#define __APP_H__

#ifdef __cplusplus
extern "C" {
#endif

#include "main.h"

/* ==========================================================================
 * 可调参数区（验收现场改这里，改完重新编译即可）
 * ========================================================================== */

/* 闪烁：亮灭翻转间隔 (ms)。完整闪烁周期 = 2 x 本值 */
#define APP_BLINK_INTERVAL_MS    800u

/* 呼吸：CCR1 更新间隔 (ms)，基础 1 ms 节拍下每 5 ms 更新一次 */
#define APP_BREATH_INTERVAL_MS   10u
/* 呼吸：每次变化量。4 s 版本改成 10u & 4，或 5u & 2，见报告计算 */
#define APP_BREATH_STEP          2

/* 呼吸曲线选择：
 *   0 = 线性，CCR1 每次 ±APP_BREATH_STEP（作业指导书的原始要求）
 *   1 = gamma 2.2 查表（人眼感知均匀，呼吸效果明显更顺、更"会呼吸"）
 * 两种方式的周期完全相同（都是 2 s），区别只在亮度曲线的形状。
 * 提交前若要求严格对齐指导书，改回 0；保留 1 则写进报告"选做拓展"。 */
#define APP_BREATH_GAMMA         1

/* 按键消抖：连续采样次数（每 1 ms 采样一次 -> 20 次约 20 ms） */
#define APP_KEY_DEBOUNCE_CNT     20u
/* 确认按下的超时保护：超过该时间仍凑不够低电平次数则放弃本次候选事件 */
#define APP_KEY_TIMEOUT_MS       60u

/* 任务1 固定占空比测试：-1 表示关闭；填 0 / 200 / 400 / 800 打开
 * 打开后不处理按键、不跑灯效，CCR1 固定为设定值 */
#define APP_FIXED_CCR_TEST       (-1)

/* 上电默认模式：0 常亮 / 1 闪烁 / 2 呼吸
 * 正常提交用 0（作业要求上电常亮）。
 * 调试"呼吸没反应"时可临时改成 2 —— 跳过按键直接进呼吸，
 * 能立刻区分"PWM 没接管引脚"和"按键没生效"两种原因。 */
#define APP_BOOT_MODE            0u

/* ===== 中断使能后备方案 =====
 * 情况1：CubeMX 的 NVIC 表里勾上了 EXTI0 / TIM6 中断  -> 保持 0
 * 情况2：NVIC 表里找不到对应行、勾不上               -> 改成 1
 *        （用代码使能中断并补齐中断服务函数，效果与 CubeMX 勾选相同）
 * 警告：改 1 后若链接报 "Symbol xxx multiply defined"，说明 stm32f4xx_it.c
 *       里已有同名函数，改回 0 即可。 */
#define APP_IRQ_FALLBACK         0

/* ==========================================================================
 * 接口
 * ========================================================================== */

void App_Init(void);   /* 在 MX_xxx_Init() 之后调用：启动 PWM 与 1 ms 节拍 */
void App_Loop(void);   /* 放在 while(1) 中反复调用，内部绝不阻塞 */

void App_KeyEdgeFromISR(void);   /* 由 HAL_GPIO_EXTI_Callback 调用 */
void App_TickFromISR(void);      /* 由 HAL_TIM_PeriodElapsedCallback 调用 */

#ifdef __cplusplus
}
#endif

#endif /* __APP_H__ */
