/**
  ******************************************************************************
  * @file    app_uart.c
  * @brief   串口协议层：7 字节下行 + 文本上行（ENV / ERR / ACK / TIME / INVALID）
  *
  *  下行（电脑 -> 板）：7 字节，依次为 年(后两位) 月 日 星期 时 分 秒
  *  上行（板 -> 电脑）：全部是以 \n 结尾的 ASCII 文本
  *
  *    ENV,<序号>,<温度>,<湿度>,OK    每次采样成功一条
  *    ERR,DHT11,<状态码>             采样失败，保留上次有效值
  *    ACK,<累计计数>                 每处理一个收到的字节
  *    TIME,OK                        7 字节包合法且已写入时钟
  *    INVALID                        7 字节包凑满但不合法
  *
  *  与旧版区别：旧版每字节回 1 个二进制字节，新版回变长文本，
  *  上位机必须先按 \n 切行再按前缀识别，不能把首字节当计数。
  *
  *  0xFF 探测原理：探测字节会像普通字节一样推进分组位置，凑满 7 个后
  *  必然因字段超范围返回 INVALID，从而把 pos 归零，恢复分组边界。
  ******************************************************************************
  */
#include "main.h"
#include "app_uart.h"
#include "app_time.h"
#include "dht11.h"

#include <stdio.h>
#include <string.h>

extern UART_HandleTypeDef huart1;

#define PACK_LEN 7u

static volatile uint8_t  s_q[APP_UART_QUEUE_SIZE];
static volatile uint16_t s_head;          /* 中断写位置 */
static volatile uint16_t s_tail;          /* 主循环读位置 */

static volatile uint32_t s_bytes;
static volatile uint32_t s_frames;
static volatile uint32_t s_rejects;
static volatile uint32_t s_errors;
static volatile uint32_t s_overflows;
static volatile uint8_t  s_ack;

static uint8_t s_pack[PACK_LEN];
static uint8_t s_pos;

static uint8_t s_rx_tmp;                  /* HAL 单字节接收缓冲 */

static uint32_t s_env_seq;                /* 已发出的 ENV 条数 */
static uint8_t  s_last_updated;           /* 上一次看到的 DHT11 更新标记 */

static uint8_t days_in_month(uint8_t month, uint16_t year)
{
    static const uint8_t dim[12] = {31, 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31};

    if (month < 1u || month > 12u) return 0;
    if (month == 2u && ((year % 4u == 0u && year % 100u != 0u) || (year % 400u == 0u))) return 29;
    return dim[month - 1u];
}

/* 完整包合法性：非法日期、越界时分秒、星期不在 1..7 都不写入状态 */
static uint8_t pack_is_valid(const uint8_t *p)
{
    uint16_t year = (uint16_t)(2000u + p[0]);

    if (p[0] > 99u)              return 0u;
    if (p[1] < 1u || p[1] > 12u) return 0u;
    if (p[2] < 1u)               return 0u;
    if (p[2] > days_in_month(p[1], year)) return 0u;
    if (p[3] < 1u || p[3] > 7u)  return 0u;   /* 先查范围再索引星期数组 */
    if (p[4] > 23u)              return 0u;
    if (p[5] > 59u)              return 0u;
    if (p[6] > 59u)              return 0u;
    return 1u;
}

static uint8_t queue_pop(uint8_t *out)
{
    if (s_tail == s_head) return 0u;
    *out  = s_q[s_tail];
    s_tail = (uint16_t)((s_tail + 1u) % APP_UART_QUEUE_SIZE);
    return 1u;
}

/* 发一行文本。上一帧还在移位时必须等，否则 HAL 直接返回 BUSY，这行应答就静默丢了 */
static void tx_line(const char *s)
{
    uint16_t len = (uint16_t)strlen(s);
    uint32_t t0  = HAL_GetTick();

    while (huart1.gState != HAL_UART_STATE_READY)
    {
        if ((uint32_t)(HAL_GetTick() - t0) > 30u) return;
    }
    (void)HAL_UART_Transmit(&huart1, (uint8_t *)s, len, 30u);
}

/* 采样结束就上传一条：成功 ENV，失败 ERR（保留上次有效读数，不伪装成 0） */
static void report_sample(void)
{
    char line[48];
    uint8_t u = g_dht11.updated;

    if (u == s_last_updated) return;
    s_last_updated = u;

    if (g_dht11.status == DHT11_OK)
    {
        s_env_seq++;

        if (g_dht11.temp_neg)
        {
            (void)snprintf(line, sizeof line, "ENV,%lu,-%u.%u,%u.%u,OK\n",
                           (unsigned long)s_env_seq,
                           (unsigned)g_dht11.temp_int, (unsigned)g_dht11.temp_dec,
                           (unsigned)g_dht11.humi_int, (unsigned)g_dht11.humi_dec);
        }
        else
        {
            (void)snprintf(line, sizeof line, "ENV,%lu,%u.%u,%u.%u,OK\n",
                           (unsigned long)s_env_seq,
                           (unsigned)g_dht11.temp_int, (unsigned)g_dht11.temp_dec,
                           (unsigned)g_dht11.humi_int, (unsigned)g_dht11.humi_dec);
        }
    }
    else
    {
        (void)snprintf(line, sizeof line, "ERR,DHT11,%u\n", (unsigned)g_dht11.status);
    }

    tx_line(line);
}

void AppUart_Init(void)
{
    s_head = s_tail = 0u;
    s_pos  = 0u;
    s_ack  = 0u;
    s_bytes = s_frames = s_rejects = s_errors = s_overflows = 0u;

    s_env_seq      = 0u;
    s_last_updated = g_dht11.updated;

    __HAL_UART_CLEAR_OREFLAG(&huart1);
    (void)HAL_UART_Receive_IT(&huart1, &s_rx_tmp, 1);
}

void AppUart_RxByteISR(uint8_t byte)
{
    uint16_t next = (uint16_t)((s_head + 1u) % APP_UART_QUEUE_SIZE);

    s_bytes++;
    if (next == s_tail)
    {
        s_overflows++;                 /* 队列满，明确记一次溢出，不静默丢字节 */
    }
    else
    {
        s_q[s_head] = byte;
        s_head = next;
    }

    /* 回调完成一次接收后必须重新挂接收，否则只会收到首字节 */
    (void)HAL_UART_Receive_IT(&huart1, &s_rx_tmp, 1);
}

void AppUart_ErrorISR(void)
{
    s_errors++;
    __HAL_UART_CLEAR_OREFLAG(&huart1);
    (void)HAL_UART_Receive_IT(&huart1, &s_rx_tmp, 1);
}

void AppUart_Task(void)
{
    uint8_t b;
    char line[16];

    if (queue_pop(&b))
    {
        s_ack++;                       /* 累计处理字节数，uint8 自然在 256 回绕 */
        s_pack[s_pos++] = b;

        if (s_pos >= PACK_LEN)
        {
            s_pos = 0u;                /* 先归零分组位置，再判断这一包 */

            if (pack_is_valid(s_pack))
            {
                AppTime_SetDateTime((uint16_t)(2000u + s_pack[0]), s_pack[1], s_pack[2],
                                    s_pack[3], s_pack[4], s_pack[5], s_pack[6]);
                s_frames++;
                tx_line("TIME,OK\n");
            }
            else
            {
                s_rejects++;           /* 整组拒绝，原日期时间继续走 */
                tx_line("INVALID\n");
            }
        }
        else
        {
            (void)snprintf(line, sizeof line, "ACK,%u\n", (unsigned)s_ack);
            tx_line(line);
        }
    }

    report_sample();                   /* 采样结束就上传 ENV / ERR */
}

uint32_t AppUart_Bytes(void)     { return s_bytes; }
uint32_t AppUart_Frames(void)    { return s_frames; }
uint32_t AppUart_Rejects(void)   { return s_rejects; }
uint32_t AppUart_Errors(void)    { return s_errors; }
uint32_t AppUart_Overflows(void) { return s_overflows; }
uint8_t  AppUart_AckCount(void)  { return s_ack; }
uint32_t AppUart_EnvCount(void)  { return s_env_seq; }

/* -------------------------------------------------------------------------- */
/* HAL 回调：只做入队与续订，不在中断里组包或写 LCD                            */
/* -------------------------------------------------------------------------- */
void HAL_UART_RxCpltCallback(UART_HandleTypeDef *huart)
{
    if (huart->Instance == USART1)
    {
        AppUart_RxByteISR(s_rx_tmp);
    }
}

void HAL_UART_ErrorCallback(UART_HandleTypeDef *huart)
{
    if (huart->Instance == USART1)
    {
        AppUart_ErrorISR();
    }
}
