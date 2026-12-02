/**
  ******************************************************************************
  * @file    app.c
  * @brief   实验4：PWM 呼吸灯
  *          - EXTI0 只记录"有候选边沿"
  *          - TIM6 每 1 ms 更新应用时间 s_app_ms
  *          - 主循环完成 消抖 / 切换模式 / 按时间条件更新 CCR1
  *          - TIM10_CH1 硬件持续输出 10 kHz PWM，经 PF6(AF3) 驱动 L7
  ******************************************************************************
  */

#include "app.h"

/* ---------- CubeMX 生成的定时器句柄 ---------- */
extern TIM_HandleTypeDef htim6;    /* 1 ms 应用节拍 */
extern TIM_HandleTypeDef htim10;   /* 10 kHz PWM, CH1 -> PF6 */

/* ---------- 按键引脚（K1 -> PE0，上拉，按下为低） ---------- */
#define KEY_PORT            GPIOE
#define KEY_PIN             GPIO_PIN_0

/* ---------- PWM 满量程 ---------- */
#define PWM_FULL            800    /* = ARR + 1 = 799 + 1，CCR1 取值 0..800 */
#define LED_FULL            PWM_FULL
#define LED_DARK            0

#if APP_BREATH_GAMMA
/* ==========================================================================
 * 呼吸用 gamma 2.2 查表：ccr[i] = round(800 * (i/200)^2.2)
 * 索引 0..200 对应"亮度阶段的 0%..100%"，与线性版本的步数一一对应，
 * 所以周期完全不变（200 步上升 + 200 步下降，各 5 ms -> 2 s）。
 * 存 flash 占 402 字节，不占 RAM。
 * ========================================================================== */
#define BREATH_IDX_MAX      200
static const uint16_t s_gamma[BREATH_IDX_MAX + 1] = {
       0,    0,    0,    0,    0,    0,    0,    1,    1,    1,
       1,    1,    2,    2,    2,    3,    3,    4,    4,    5,
       5,    6,    6,    7,    8,    8,    9,   10,   11,   11,
      12,   13,   14,   15,   16,   17,   18,   20,   21,   22,
      23,   24,   26,   27,   29,   30,   32,   33,   35,   36,
      38,   40,   41,   43,   45,   47,   49,   51,   53,   55,
      57,   59,   61,   63,   65,   67,   70,   72,   75,   77,
      79,   82,   85,   87,   90,   92,   95,   98,  101,  104,
     107,  110,  113,  116,  119,  122,  125,  128,  131,  135,
     138,  141,  145,  148,  152,  156,  159,  163,  167,  170,
     174,  178,  182,  186,  190,  194,  198,  202,  206,  210,
     215,  219,  223,  228,  232,  237,  241,  246,  251,  255,
     260,  265,  270,  275,  279,  284,  289,  295,  300,  305,
     310,  315,  321,  326,  331,  337,  342,  348,  354,  359,
     365,  371,  377,  382,  388,  394,  400,  406,  412,  419,
     425,  431,  437,  444,  450,  457,  463,  470,  476,  483,
     490,  496,  503,  510,  517,  524,  531,  538,  545,  552,
     560,  567,  574,  581,  589,  596,  604,  611,  619,  627,
     634,  642,  650,  658,  666,  674,  682,  690,  698,  706,
     715,  723,  731,  740,  748,  757,  765,  774,  783,  791,
     800
};
#endif

/* ==========================================================================
 * 中断与主循环共享的变量
 * ========================================================================== */
static volatile uint32_t s_app_ms   = 0u;  /* TIM6 每进一次更新中断 +1 */
static volatile uint8_t  s_key_edge = 0u;  /* EXTI 记录"出现过候选下降沿" */

/* ==========================================================================
 * 仅主循环访问的变量
 * ========================================================================== */
typedef enum {
    KEY_IDLE = 0,        /* 空闲：等候选边沿 */
    KEY_PRESS_CHECK,     /* 确认按下：连续采样低电平 */
    KEY_RELEASE_CHECK    /* 确认释放：连续采样高电平 */
} key_state_t;

static key_state_t s_key_state = KEY_IDLE;
static uint16_t    s_key_cnt   = 0u;
static uint32_t    s_key_tick  = 0u;   /* 上次采样时刻 */
static uint32_t    s_key_start = 0u;   /* 本次候选事件起始时刻（超时用） */

static uint8_t     s_mode      = 0u;   /* 0 常亮 / 1 闪烁 / 2 呼吸 */
static int16_t     s_ccr       = LED_FULL;
static uint8_t     s_dir       = 0u;   /* 0 渐亮 / 1 渐暗 */
static uint32_t    s_led_ms    = 0u;   /* 灯效计时基准 */
#if APP_BREATH_GAMMA
static int16_t     s_idx       = 0;    /* 呼吸阶段索引 0..200（gamma 表下标） */
#endif

/* ==========================================================================
 * 中断侧：只做最小记录
 * ========================================================================== */
void App_KeyEdgeFromISR(void)
{
    s_key_edge = 1u;                   /* 多个抖动边沿会被合并成一个候选事件 */
}

void App_TickFromISR(void)
{
    s_app_ms++;                        /* 1 ms 应用计数 */
}

/* ==========================================================================
 * 短临界区取走事件：读 + 清零不可被中断打断
 * ========================================================================== */
static uint8_t Key_TakeEdge(void)
{
    uint32_t primask = __get_PRIMASK();
    uint8_t  e;

    __disable_irq();
    e = s_key_edge;
    s_key_edge = 0u;
    __set_PRIMASK(primask);            /* 恢复原来的屏蔽状态，不要直接 __enable_irq */

    return e;
}

/* ==========================================================================
 * 模式切换：统一在这里重置亮度、方向、计时基准
 * ========================================================================== */
static void Mode_Apply(uint8_t m)
{
    s_mode   = m;
    s_dir    = 0u;
    s_led_ms = s_app_ms;               /* 重新记录计时起点 */

    switch (m) {
        case 0u:                       /* 常亮：直接满亮度，不继承上一模式残留状态 */
            s_ccr = LED_FULL;
            break;
        case 1u:                       /* 闪烁：先点亮，约 500 ms 后熄灭 */
            s_ccr = LED_FULL;
            break;
        case 2u:                       /* 呼吸：从最暗、渐亮方向开始 */
        default:
            s_ccr = LED_DARK;
#if APP_BREATH_GAMMA
            s_idx = 0;
#endif
            break;
    }
    __HAL_TIM_SET_COMPARE(&htim10, TIM_CHANNEL_1, (uint32_t)s_ccr);
}

/* ==========================================================================
 * 按键服务：1 ms 采样一次，20 次连续低电平确认按下
 * ========================================================================== */
static void Key_Service(void)
{
    uint32_t now = s_app_ms;

    if (s_key_state == KEY_IDLE) {
        if (Key_TakeEdge()) {          /* 有候选边沿才开始确认流程 */
            s_key_state = KEY_PRESS_CHECK;
            s_key_cnt   = 0u;
            s_key_start = now;
            s_key_tick  = now;
        }
        return;
    }

    if ((now - s_key_tick) < 1u) {     /* 1 ms 采样节拍 */
        return;
    }
    s_key_tick = now;

    if (s_key_state == KEY_PRESS_CHECK) {
        if (HAL_GPIO_ReadPin(KEY_PORT, KEY_PIN) == GPIO_PIN_RESET) {
            s_key_cnt++;
            if (s_key_cnt >= APP_KEY_DEBOUNCE_CNT) {   /* 连续 20 次低 -> 确认按下 */
                Mode_Apply((uint8_t)((s_mode + 1u) % 3u));
                s_key_state = KEY_RELEASE_CHECK;       /* 立刻锁定，按住不重复切换 */
                s_key_cnt   = 0u;
            }
        } else {
            s_key_cnt = 0u;                            /* 出现高电平，计数器重来 */
            if ((now - s_key_start) > APP_KEY_TIMEOUT_MS) {
                s_key_state = KEY_IDLE;                /* 超时：多半是干扰边沿 */
            }
        }
    } else { /* KEY_RELEASE_CHECK */
        if (HAL_GPIO_ReadPin(KEY_PORT, KEY_PIN) == GPIO_PIN_SET) {
            s_key_cnt++;
            if (s_key_cnt >= APP_KEY_DEBOUNCE_CNT) {   /* 连续 20 次高 -> 确认释放 */
                s_key_state = KEY_IDLE;
                s_key_cnt   = 0u;
            }
        } else {
            s_key_cnt = 0u;                            /* 仍被按住：一直停在释放确认 */
        }
    }
}

/* ==========================================================================
 * 灯效服务：只按 app_ms 的时间差刷新 CCR1，绝不阻塞
 * ========================================================================== */
static void Led_Service(void)
{
    uint32_t now = s_app_ms;

    switch (s_mode) {
        case 0u:                                   /* 常亮：CCR1 已固定，无需刷新 */
            break;

        case 1u:                                   /* 闪烁：每 500 ms 翻转一次 */
            if ((now - s_led_ms) >= APP_BLINK_INTERVAL_MS) {
                s_led_ms += APP_BLINK_INTERVAL_MS;
                s_ccr = (s_ccr > 0) ? LED_DARK : LED_FULL;
                __HAL_TIM_SET_COMPARE(&htim10, TIM_CHANNEL_1, (uint32_t)s_ccr);
            }
            break;

        case 2u:                                   /* 呼吸：每 5 ms 走一步 */
            if ((now - s_led_ms) >= APP_BREATH_INTERVAL_MS) {
                s_led_ms += APP_BREATH_INTERVAL_MS;

#if APP_BREATH_GAMMA
                /* 走"阶段索引"，再查表换成 CCR1：感知亮度均匀变化 */
                if (s_dir == 0u) {                 /* 渐亮：索引递增 */
                    s_idx++;
                    if (s_idx >= BREATH_IDX_MAX) {
                        s_idx = BREATH_IDX_MAX;
                        s_dir = 1u;
                    }
                } else {                           /* 渐暗：索引递减 */
                    s_idx--;
                    if (s_idx <= 0) {
                        s_idx = 0;
                        s_dir = 0u;
                    }
                }
                s_ccr = (int16_t)s_gamma[s_idx];
#else
                if (s_dir == 0u) {                 /* 渐亮：线性 +STEP */
                    s_ccr += APP_BREATH_STEP;
                    if (s_ccr >= LED_FULL) {
                        s_ccr = LED_FULL;
                        s_dir = 1u;
                    }
                } else {                           /* 渐暗：线性 -STEP */
                    s_ccr -= APP_BREATH_STEP;
                    if (s_ccr <= LED_DARK) {
                        s_ccr = LED_DARK;
                        s_dir = 0u;
                    }
                }
#endif
                __HAL_TIM_SET_COMPARE(&htim10, TIM_CHANNEL_1, (uint32_t)s_ccr);
            }
            break;

        default:
            break;
    }
}

/* ==========================================================================
 * 初始化与主循环
 * ========================================================================== */
void App_Init(void)
{
    s_app_ms   = 0u;
    s_key_edge = 0u;
    s_key_state = KEY_IDLE;
    s_key_cnt   = 0u;

    s_mode   = 0u;
    s_dir    = 0u;
    s_led_ms = 0u;
    s_ccr    = LED_FULL;

#if (APP_FIXED_CCR_TEST >= 0)
    /* 任务1：固定占空比测试，直接写死比较值 */
    __HAL_TIM_SET_COMPARE(&htim10, TIM_CHANNEL_1, (uint32_t)APP_FIXED_CCR_TEST);
#else
    __HAL_TIM_SET_COMPARE(&htim10, TIM_CHANNEL_1, (uint32_t)LED_FULL);
#endif

#if APP_IRQ_FALLBACK
    /* 后备方案：CubeMX 里勾不上中断时，用代码使能 */
    HAL_NVIC_SetPriority(EXTI0_IRQn,    1u, 0u);
    HAL_NVIC_EnableIRQ(EXTI0_IRQn);
    HAL_NVIC_SetPriority(TIM6_DAC_IRQn, 1u, 0u);
    HAL_NVIC_EnableIRQ(TIM6_DAC_IRQn);
#endif

    /* 启动 PWM 输出，并检查结果：失败说明 TIM10 通道没配成 PWM 模式 */
    if (HAL_TIM_PWM_Start(&htim10, TIM_CHANNEL_1) != HAL_OK) {
        Error_Handler();
    }

    /* 启动 1 ms 节拍，并检查结果：失败说明 TIM6 中断没配好 */
    if (HAL_TIM_Base_Start_IT(&htim6) != HAL_OK) {
        Error_Handler();
    }

#if (APP_FIXED_CCR_TEST < 0)
    /* 按宏选择上电模式：调试时可把 APP_BOOT_MODE 临时改成 2，跳过按键直接进呼吸 */
    Mode_Apply(APP_BOOT_MODE);
#endif
}

void App_Loop(void)
{
#if (APP_FIXED_CCR_TEST >= 0)
    /* 固定占空比测试模式：不处理按键、不跑灯效，避免数值被覆盖 */
#else
    Key_Service();     /* 取走事件 -> 消抖 -> 切模式 */
    Led_Service();     /* 按时间条件更新 CCR1 */
#endif
}

/* ==========================================================================
 * HAL 弱回调：全工程只保留这一份同名定义
 * ========================================================================== */
void HAL_GPIO_EXTI_Callback(uint16_t GPIO_Pin)
{
    if (GPIO_Pin == KEY_PIN) {
        App_KeyEdgeFromISR();
    }
}

void HAL_TIM_PeriodElapsedCallback(TIM_HandleTypeDef *htim)
{
    if (htim->Instance == TIM6) {      /* 判断来源，避免与其他定时器共用回调时混淆 */
        App_TickFromISR();
    }
}

#if APP_IRQ_FALLBACK
/* ==========================================================================
 * 后备中断服务函数：仅当 stm32f4xx_it.c 里没有生成对应函数时才编译
 * ========================================================================== */
void EXTI0_IRQHandler(void)
{
    HAL_GPIO_EXTI_IRQHandler(GPIO_PIN_0);
}

void TIM6_DAC_IRQHandler(void)
{
    HAL_TIM_IRQHandler(&htim6);
}
#endif
