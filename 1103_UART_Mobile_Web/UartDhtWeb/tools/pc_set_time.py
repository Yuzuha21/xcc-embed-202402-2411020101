#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
实验六：串口校时小工具（等价于课程"支持代码"里的 pc_set_time.py）

用法:
    python pc_set_time.py                 # 用本机时间发送一次
    python pc_set_time.py --port COM5     # 指定串口
    python pc_set_time.py --repeat 40     # 连续发 40 组，用于 T8 应答计数测试
    python pc_set_time.py --dry-run       # 只打印要发送的字节

协议: 7 字节 = 年(后两位) 月 日 星期 时 分 秒，星期 1..7 对应周一..周日。
应答: 每处理一个字节返回一个累计计数字节（0..255 回绕），与"原样回显"不同。
"""

import argparse
import sys
import time
from datetime import datetime

try:
    import serial
    from serial.tools import list_ports
except ImportError:
    print("缺少 pyserial，请先执行: python -m pip install pyserial")
    raise SystemExit(1)


def build_packet(now: datetime) -> bytes:
    return bytes([
        now.year % 100,
        now.month,
        now.day,
        now.isoweekday(),      # 1=周一 .. 7=周日
        now.hour,
        now.minute,
        now.second,
    ])


def hexs(data: bytes) -> str:
    return " ".join("%02X" % b for b in data)


def pick_port(explicit: str) -> str:
    if explicit:
        return explicit
    ports = [p.device for p in list_ports.comports()]
    if not ports:
        print("没找到串口，请用 --port 指定，例如 --port COM5")
        raise SystemExit(1)
    if len(ports) > 1:
        print("可用串口: " + ", ".join(ports))
    return ports[0]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", default="")
    ap.add_argument("--baud", type=int, default=115200)
    ap.add_argument("--repeat", type=int, default=1, help="连续发送的组数，间隔 0.2s")
    ap.add_argument("--timeout", type=float, default=1.0)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    packet = build_packet(datetime.now())
    print("TX: %s   (%s)" % (hexs(packet), datetime.now().strftime("%Y-%m-%d %H:%M:%S")))

    if args.dry_run:
        return 0

    port = pick_port(args.port)
    with serial.Serial(port, args.baud, bytesize=8, parity="N", stopbits=1,
                       timeout=args.timeout, write_timeout=1) as ser:
        print("打开 %s @ %d 8N1" % (port, args.baud))
        ack_bytes = []
        for i in range(args.repeat):
            pkt = build_packet(datetime.now())
            ser.write(pkt)
            ser.flush()
            got = ser.read(len(pkt))
            ack_bytes.extend(got)
            if i == 0 or args.repeat <= 5:
                print("  第 %2d 组 TX=%s  ACK=%s" % (i + 1, hexs(pkt), hexs(got)))
            if args.repeat > 1:
                time.sleep(0.2)

        total = len(ack_bytes)
        print("共收到应答 %d 字节" % total)
        if args.repeat > 1:
            expect = 7 * args.repeat
            print("期望 %d 字节 -> %s" % (expect, "数量一致" if total == expect else "数量不符，检查是否丢了字节"))
            # 检查是否连续递增（模 256）
            if total >= 2:
                gaps = [(ack_bytes[i + 1] - ack_bytes[i]) & 0xFF for i in range(total - 1)]
                bad = [g for g in gaps if g != 1]
                print("连续递增检查: %s" % ("通过" if not bad else "发现 %d 处跳变 %s" % (len(bad), bad[:8])))
    return 0


if __name__ == "__main__":
    sys.exit(main())
