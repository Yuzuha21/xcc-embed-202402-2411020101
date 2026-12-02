#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
server.py -- 串口到网页的网关（本实验上位机）

职责：
  1. 独占串口，后台读取开发板上传的 ASCII 行：ENV / ERR / ACK / TIME / INVALID
  2. 缓存最新有效样本与接收时间，保留最近 180 个样本
  3. 提供 HTTP 服务：GET / 页面、GET /api/data 数据、POST /api/sync 校时
  4. 串口断开后自动尝试重连（端口名变化需重启并指定新端口）

用法：
  python server.py --list
  python server.py --port COM5
  python server.py --port COM5 --http-port 8765 --host 0.0.0.0

注意：
  * 运行本程序时请关闭串口助手，一个串口只能被一个程序打开。
  * POST /api/sync 返回 202 只表示"已排队"，真正的结果要看 /api/data 里的 sync.state。
"""

import argparse
import json
import re
import threading
import time
from collections import deque
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

try:
    import serial
    from serial.tools import list_ports
except ImportError:
    raise SystemExit("缺少 pyserial，请先执行： python -m pip install pyserial")

# ----------------------------------------------------------------------------
# 参数
# ----------------------------------------------------------------------------
STALE_SECONDS = 7.0        # 超过这么久没有有效样本就标记过期
HISTORY_MAX = 180          # 历史样本上限（重启不保留）
SYNC_TIMEOUT = 3.0         # 校时事务总截止时间
BAUD = 115200

ENV_RE = re.compile(r"^ENV,(\d+),(-?\d+(?:\.\d+)?),(-?\d+(?:\.\d+)?),(OK|ERR)")
ERR_RE = re.compile(r"^ERR,DHT11,(\d+)")


# ----------------------------------------------------------------------------
# 串口链路
# ----------------------------------------------------------------------------
class Link(object):
    def __init__(self, port):
        self.port = port
        self.lock = threading.Lock()          # 保护写
        self.ser = None
        self.connected = False
        self.running = True

        self.data_lock = threading.Lock()     # 保护缓存
        self.temp = None
        self.humi = None
        self.seq = 0
        self.sensor_status = "unknown"        # ok / err / unknown
        self.sensor_code = 0
        self.last_valid = None                # time.time()
        self.history = deque(maxlen=HISTORY_MAX)
        self.temp_min = self.temp_max = None
        self.humi_min = self.humi_max = None

        self.resp_q = deque()                 # 应答行（ACK / INVALID / TIME）
        self.resp_evt = threading.Condition()

        self.sync_state = "idle"              # idle / queued / ok / fail / timeout
        self.sync_detail = ""
        self.sync_when = ""
        self.sync_confirmed = ""
        self.job_id = 0

    # ---------------- 串口 ----------------
    def open(self):
        try:
            self.ser = serial.Serial(self.port, BAUD, timeout=0.2)
            self.connected = True
            print("[串口] %s 已打开，%d 8N1" % (self.port, BAUD))
            return True
        except Exception as exc:
            self.connected = False
            self.ser = None
            print("[串口] 打开 %s 失败：%s" % (self.port, exc))
            return False

    def close(self):
        try:
            if self.ser:
                self.ser.close()
        except Exception:
            pass
        self.ser = None
        self.connected = False

    def write(self, data):
        with self.lock:
            if not self.connected or self.ser is None:
                return False
            try:
                self.ser.write(data)
                self.ser.flush()
                return True
            except Exception as exc:
                print("[串口] 写失败：%s" % exc)
                self.connected = False
                return False

    def reader(self):
        """持续读串口并按行解析；断开后自动重连"""
        buf = b""
        while self.running:
            if not self.connected:
                if not self.open():
                    time.sleep(1.0)
                    continue
                buf = b""

            try:
                chunk = self.ser.read(256)
            except Exception as exc:
                print("[串口] 读异常，准备重连：%s" % exc)
                self.close()
                # 通知等待者，避免校时线程空等到超时
                with self.resp_evt:
                    self.resp_evt.notify_all()
                time.sleep(0.5)
                continue

            if not chunk:
                continue

            buf += chunk
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                text = line.decode("ascii", "replace").strip()
                if text:
                    self.handle_line(text)

            if len(buf) > 512:                # 防止无换行时无限增长
                buf = b""

    def handle_line(self, text):
        m = ENV_RE.match(text)
        if m:
            seq = int(m.group(1))
            temp = float(m.group(2))
            humi = float(m.group(3))
            now = time.time()
            stamp = datetime.now().strftime("%H:%M:%S")
            with self.data_lock:
                self.seq = seq
                self.temp = temp
                self.humi = humi
                self.sensor_status = "ok"
                self.sensor_code = 0
                self.last_valid = now
                self.history.append({"t": stamp, "temp": temp, "humi": humi})
                self.temp_min = min(self.temp_min, temp) if self.temp_min is not None else temp
                self.temp_max = max(self.temp_max, temp) if self.temp_max is not None else temp
                self.humi_min = min(self.humi_min, humi) if self.humi_min is not None else humi
                self.humi_max = max(self.humi_max, humi) if self.humi_max is not None else humi
            return

        m = ERR_RE.match(text)
        if m:
            code = int(m.group(1))
            with self.data_lock:
                self.sensor_status = "err"
                self.sensor_code = code
                # 保留上次有效读数与时间，不覆盖
            return

        if text.startswith("ACK") or text.startswith("INVALID") or text.startswith("TIME"):
            with self.resp_evt:
                self.resp_q.append(text)
                self.resp_evt.notify_all()
            return

    # ---------------- 应答等待 ----------------
    def wait_resp(self, deadline):
        with self.resp_evt:
            while not self.resp_q:
                left = deadline - time.time()
                if left <= 0:
                    return None
                self.resp_evt.wait(left)
            return self.resp_q.popleft()

    def clear_resp(self):
        with self.resp_evt:
            self.resp_q.clear()

    # ---------------- 校时事务 ----------------
    def do_sync(self):
        """0xFF 探测补齐组包边界 -> 发 7 字节电脑时间 -> 等 TIME 结果"""
        self.clear_resp()
        deadline = time.time() + SYNC_TIMEOUT
        self.set_sync("queued", "已下发，等待开发板确认")

        cleared = False
        for _ in range(7):
            if not self.write(b"\xff"):
                self.set_sync("fail", "串口不可写，校时未下发")
                return
            line = self.wait_resp(deadline)
            if line is None:
                self.set_sync("timeout", "探测阶段无应答（超时 %.0fs）" % SYNC_TIMEOUT)
                return
            if line.startswith("INVALID"):
                cleared = True
                break
            # ACK 表示还有一个残留字节，继续探测

        if not cleared:
            self.set_sync("timeout", "探测 7 次仍未对齐组包边界")
            return

        now = datetime.now()
        pkt = bytes([now.year % 100, now.month, now.day,
                     now.isoweekday(), now.hour, now.minute, now.second])
        if not self.write(pkt):
            self.set_sync("fail", "日期包发送失败")
            return

        # 探测阶段已用掉一部分时间，这里重新计时，避免挤占正式包的等待窗口
        deadline = time.time() + SYNC_TIMEOUT

        # 关键：7 个字节会产生 6 条 ACK（前 6 字节各一条）+ 1 条结果（第 7 字节）。
        # 之前只读一条，读到的是第 1 个字节的 "ACK,36"，于是被误判成"开发板拒绝"。
        # 正确做法是跳过 ACK，只认 TIME / INVALID。
        line = None
        while True:
            r = self.wait_resp(deadline)
            if r is None:
                self.set_sync("timeout", "日期包无应答（超时 %.0fs）" % SYNC_TIMEOUT)
                return
            if r.startswith("TIME") or r.startswith("INVALID"):
                line = r
                break
            # 其余是 ACK，继续读下一条

        if line.startswith("TIME"):
            self.set_sync("ok", line, confirmed=now.strftime("%Y-%m-%d %H:%M:%S"))
        else:
            self.set_sync("fail", "开发板拒绝：%s（字段超范围，原时钟未改动）" % line)

    def set_sync(self, state, detail, confirmed=None):
        with self.data_lock:
            self.sync_state = state
            self.sync_detail = detail
            self.sync_when = datetime.now().strftime("%H:%M:%S")
            if confirmed:
                self.sync_confirmed = confirmed

    def start_sync_job(self):
        self.job_id += 1
        t = threading.Thread(target=self.do_sync, daemon=True)
        t.start()
        return self.job_id

    # ---------------- 快照 ----------------
    def snapshot(self):
        now = time.time()
        with self.data_lock:
            age = None if self.last_valid is None else (now - self.last_valid)
            stale = (age is None) or (age > STALE_SECONDS)

            if self.temp is not None:
                recv_text = datetime.fromtimestamp(self.last_valid).strftime("%H:%M:%S")
            else:
                recv_text = "--:--:--"

            return {
                "connected": self.connected,
                "port": self.port,
                "baud": BAUD,
                "stale": stale,
                "age_sec": None if age is None else round(age, 1),
                "sensor_status": self.sensor_status,
                "sensor_code": self.sensor_code,
                "seq": self.seq,
                "temp": self.temp,
                "humi": self.humi,
                "temp_min": self.temp_min,
                "temp_max": self.temp_max,
                "humi_min": self.humi_min,
                "humi_max": self.humi_max,
                "recv_time": recv_text,
                "history": list(self.history),
                "sync": {
                    "state": self.sync_state,
                    "detail": self.sync_detail,
                    "when": self.sync_when,
                    "confirmed": self.sync_confirmed,
                },
            }


# ----------------------------------------------------------------------------
# 页面
# ----------------------------------------------------------------------------
PAGE = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="theme-color" content="#070b10">
<title>ENV Monitor</title>
<style>
  :root{
    --bg:#070b10; --card:#0b1119; --line:#16202c;
    --fg:#e8eef6; --dim:#6d7f93; --dim2:#4a5a6b;
    --temp:#3ddc97; --humi:#4f9cf9; --warn:#ffb454; --bad:#ff6b6b;
  }
  *{box-sizing:border-box;-webkit-tap-highlight-color:transparent}
  body{margin:0;background:var(--bg);color:var(--fg);
       font-family:-apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif;
       padding:20px 18px 34px;max-width:560px;margin:0 auto}
  .head{display:flex;justify-content:space-between;align-items:baseline;
        font-size:12px;letter-spacing:.14em;color:var(--dim2);text-transform:uppercase;
        padding-bottom:14px;border-bottom:1px solid var(--line)}
  .head b{color:var(--fg);font-weight:600;letter-spacing:.06em;font-size:13px;text-transform:none}

  .metric{padding:20px 0 16px;border-bottom:1px solid var(--line)}
  .mrow{display:flex;justify-content:space-between;align-items:baseline}
  .label{font-size:15px;color:var(--fg)}
  .label small{display:block;margin-top:4px;font-size:11px;color:var(--dim2);letter-spacing:.14em}
  .tag{font-size:11px;color:var(--dim2);letter-spacing:.16em}
  .big{display:flex;align-items:flex-end;gap:8px;margin-top:6px}
  .big .num{font-size:76px;line-height:.92;font-weight:200;letter-spacing:-.03em;
            font-variant-numeric:tabular-nums;transition:color .3s}
  .big .unit{font-size:17px;color:var(--dim);padding-bottom:10px}
  .spark{width:100%;height:56px;margin-top:6px;display:block}
  .mm{font-size:11px;color:var(--dim2);letter-spacing:.08em;margin-top:6px}
  .metric.temp .num{color:var(--temp)}
  .metric.humi .num{color:var(--humi)}

  .chartbox{padding:20px 0 8px;border-bottom:1px solid var(--line)}
  .chartbox canvas{width:100%;height:170px;display:block;margin-top:12px}
  .legend{display:flex;gap:18px;font-size:12px;color:var(--dim);margin-top:8px}
  .legend i{display:inline-block;width:14px;height:2px;vertical-align:middle;margin-right:6px}
  .axhint{display:flex;justify-content:space-between;font-size:11px;color:var(--dim2);margin-top:6px}

  .grid{display:grid;grid-template-columns:1fr 1fr;gap:18px 12px;padding:20px 0;
        border-bottom:1px solid var(--line)}
  .grid div span{display:block;font-size:11px;color:var(--dim2);letter-spacing:.1em;margin-bottom:6px}
  .grid div b{font-size:15px;font-weight:500}
  .ok{color:var(--temp)} .warn{color:var(--warn)} .bad{color:var(--bad)} .dim{color:var(--dim)}

  button{width:100%;margin-top:20px;padding:16px;border-radius:10px;
         background:rgba(61,220,151,.07);border:1px solid #1d5c44;color:var(--temp);
         font-size:15px;letter-spacing:.02em;font-family:inherit}
  button:active{background:rgba(61,220,151,.16)}
  button[disabled]{opacity:.55}
  .note{text-align:center;font-size:12px;color:var(--dim);margin-top:12px;min-height:18px}
  .foot{text-align:center;font-size:10px;color:var(--dim2);letter-spacing:.24em;margin-top:26px}
</style>
</head>
<body>
  <div class="head"><b>ENV MONITOR</b><span id="conn">连接中</span></div>

  <section class="metric temp">
    <div class="mrow">
      <div class="label">环境温度<small>TEMPERATURE</small></div>
      <div class="tag">°C</div>
    </div>
    <div class="big"><div class="num" id="tnum">--.-</div><div class="unit">°C</div></div>
    <div class="mm" id="tmm">MIN -- / MAX --</div>
    <canvas class="spark" id="tspark"></canvas>
  </section>

  <section class="metric humi">
    <div class="mrow">
      <div class="label">相对湿度<small>HUMIDITY</small></div>
      <div class="tag">%RH</div>
    </div>
    <div class="big"><div class="num" id="hnum">--.-</div><div class="unit">%RH</div></div>
    <div class="mm" id="hmm">MIN -- / MAX --</div>
    <canvas class="spark" id="hspark"></canvas>
  </section>

  <section class="chartbox">
    <div class="mrow"><div class="label" style="font-size:14px">环境趋势</div>
      <div class="tag" id="samples">0 SAMPLES</div></div>
    <div class="legend">
      <span><i style="background:var(--temp)"></i>温度 °C</span>
      <span><i style="background:var(--humi)"></i>湿度 %RH</span>
    </div>
    <canvas id="trend"></canvas>
    <div class="axhint"><span id="t0">--:--:--</span><span>各曲线独立量程</span><span id="t1">--:--:--</span></div>
  </section>

  <div class="grid">
    <div><span>电脑收到数据的时间</span><b id="recv">--:--:--</b></div>
    <div><span>采集序号</span><b id="seq">0</b></div>
    <div><span>传感器状态</span><b id="sstat">--</b></div>
    <div><span>数据时效</span><b id="age">--</b></div>
  </div>

  <button id="sync">使用上位机时间校准开发板</button>
  <div class="note" id="syncnote"></div>
  <div class="foot">SERIAL TO WEB · LOCAL NETWORK · 115200 BPS</div>

<script>
const $ = id => document.getElementById(id);
let busy = false;

function fmt(v,d=1){ return (v===null||v===undefined) ? "--.-" : Number(v).toFixed(d); }

function drawLine(cv, ys, color, fillTop){
  const dpr = window.devicePixelRatio || 1;
  const w = cv.clientWidth, h = cv.clientHeight;
  if (cv.width !== w*dpr || cv.height !== h*dpr){ cv.width = w*dpr; cv.height = h*dpr; }
  const g = cv.getContext('2d');
  g.setTransform(dpr,0,0,dpr,0,0);
  g.clearRect(0,0,w,h);
  if (!ys || ys.length < 2) return;

  let mn = Math.min(...ys), mx = Math.max(...ys);
  if (mx - mn < 0.6){ const mid=(mx+mn)/2; mn=mid-0.3; mx=mid+0.3; }
  const pad = 3;
  const X = i => pad + i*(w-2*pad)/(ys.length-1);
  const Y = v => h - pad - (v-mn)*(h-2*pad)/(mx-mn);

  g.beginPath();
  ys.forEach((v,i)=> i? g.lineTo(X(i),Y(v)) : g.moveTo(X(i),Y(v)));
  g.strokeStyle = color; g.lineWidth = 1.8; g.lineJoin='round'; g.stroke();

  if (fillTop){
    g.lineTo(X(ys.length-1), h); g.lineTo(X(0), h); g.closePath();
    const grad = g.createLinearGradient(0,0,0,h);
    grad.addColorStop(0, color+'33'); grad.addColorStop(1, color+'00');
    g.fillStyle = grad; g.fill();
  }
}

async function tick(){
  try{
    const r = await fetch('/api/data', {cache:'no-store'});
    const d = await r.json();
    render(d);
    $('conn').textContent = d.connected ? ('在线 · ' + d.port) : '串口断开';
    $('conn').className = d.connected ? 'ok' : 'bad';
  }catch(e){
    $('conn').textContent = '服务不可用';
    $('conn').className = 'bad';
  }
}

function render(d){
  const stale = d.stale || d.temp === null;
  $('tnum').textContent = fmt(d.temp);
  $('hnum').textContent = fmt(d.humi);
  $('tnum').className = 'num' + (stale ? ' dim' : '');
  $('hnum').className = 'num' + (stale ? ' dim' : '');

  $('tmm').textContent = 'MIN ' + fmt(d.temp_min) + ' / MAX ' + fmt(d.temp_max);
  $('hmm').textContent = 'MIN ' + fmt(d.humi_min) + ' / MAX ' + fmt(d.humi_max);

  const h = d.history || [];
  drawLine($('tspark'), h.map(x=>x.temp), getComputedStyle(document.body).getPropertyValue('--temp').trim(), true);
  drawLine($('hspark'), h.map(x=>x.humi), getComputedStyle(document.body).getPropertyValue('--humi').trim(), true);
  drawTrend(h);

  $('samples').textContent = h.length + ' SAMPLES';
  if (h.length){ $('t0').textContent = h[0].t; $('t1').textContent = h[h.length-1].t; }

  $('recv').textContent = d.recv_time;
  $('seq').textContent = d.seq;

  const s = $('sstat');
  if (d.sensor_status === 'ok'){ s.textContent = '采集正常'; s.className='ok'; }
  else if (d.sensor_status === 'err'){ s.textContent = '传感器错误 ' + d.sensor_code; s.className='bad'; }
  else { s.textContent = '等待数据'; s.className='dim'; }

  const a = $('age');
  if (d.age_sec === null){ a.textContent='无数据'; a.className='dim'; }
  else if (d.stale){ a.textContent = d.age_sec.toFixed(0) + ' 秒前（已过期）'; a.className='warn'; }
  else { a.textContent = d.age_sec.toFixed(0) + ' 秒前'; a.className='ok'; }

  const sy = d.sync;
  if (sy.state === 'queued') $('syncnote').textContent = '已排队：' + sy.detail;
  else if (sy.state === 'ok') $('syncnote').innerHTML = '<span class="ok">开发板已确认校时成功：' + sy.confirmed + '</span>';
  else if (sy.state === 'timeout' || sy.state === 'fail') $('syncnote').innerHTML = '<span class="bad">校时未完成：' + sy.detail + '</span>';
}

function drawTrend(h){
  const cv = $('trend');
  const dpr = window.devicePixelRatio || 1;
  const w = cv.clientWidth, hh = cv.clientHeight;
  if (cv.width !== w*dpr || cv.height !== hh*dpr){ cv.width=w*dpr; cv.height=hh*dpr; }
  const g = cv.getContext('2d');
  g.setTransform(dpr,0,0,dpr,0,0);
  g.clearRect(0,0,w,hh);
  g.strokeStyle = '#141d27'; g.lineWidth = 1;
  for (let i=0;i<=4;i++){ const y=4+i*(hh-8)/4; g.beginPath(); g.moveTo(0,y); g.lineTo(w,y); g.stroke(); }
  if (!h || h.length < 2) return;

  const axis = (key, color) => {
    let mn = Math.min(...h.map(x=>x[key])), mx = Math.max(...h.map(x=>x[key]));
    if (mx-mn < 0.6){ const m=(mx+mn)/2; mn=m-0.3; mx=m+0.3; }
    const X = i => 4 + i*(w-8)/(h.length-1);
    const Y = v => hh - 4 - (v-mn)*(hh-8)/(mx-mn);
    g.beginPath();
    h.forEach((x,i)=> i? g.lineTo(X(i),Y(x[key])) : g.moveTo(X(i),Y(x[key])));
    g.strokeStyle = color; g.lineWidth = 1.8; g.lineJoin='round'; g.stroke();
  };
  axis('humi', '#4f9cf9');
  axis('temp', '#3ddc97');
}

$('sync').addEventListener('click', async () => {
  if (busy) return;
  busy = true;
  $('sync').disabled = true;
  $('syncnote').textContent = '已下发，等待开发板确认…';
  try{
    const r = await fetch('/api/sync', {method:'POST'});
    if (r.status !== 202) $('syncnote').textContent = '请求未被接受（HTTP ' + r.status + '）';
  }catch(e){
    $('syncnote').textContent = '服务不可用，校时未下发';
  }
  setTimeout(()=>{ busy=false; $('sync').disabled=false; }, 3200);
});

tick();
setInterval(tick, 1000);
window.addEventListener('resize', ()=>tick());
</script>
</body>
</html>
"""


# ----------------------------------------------------------------------------
# HTTP
# ----------------------------------------------------------------------------
class Handler(BaseHTTPRequestHandler):
    link = None

    def log_message(self, fmt, *args):
        pass                                  # 安静一点，控制台只留关键信息

    def _send(self, code, body, ctype):
        data = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path in ("/", "/index.html"):
            self._send(200, PAGE, "text/html; charset=utf-8")
        elif self.path.startswith("/api/data"):
            snap = self.link.snapshot()
            self._send(200, json.dumps(snap, ensure_ascii=False), "application/json; charset=utf-8")
        else:
            self._send(404, "not found", "text/plain; charset=utf-8")

    def do_POST(self):
        if self.path.startswith("/api/sync"):
            job = self.link.start_sync_job()
            body = json.dumps({"accepted": True, "job": job,
                               "note": "202 仅表示已排队，结果见 /api/data 的 sync.state"},
                              ensure_ascii=False)
            self._send(202, body, "application/json; charset=utf-8")
        else:
            self._send(404, "not found", "text/plain; charset=utf-8")


def pick_port():
    ports = list(list_ports.comports())
    for p in ports:
        desc = (p.description or "").lower()
        if "usb" in desc or "serial" in desc or "cdc" in desc:
            return p.device
    return ports[0].device if ports else None


def local_ipv4_list():
    """返回本机的局域网 IPv4 地址列表（排除回环与 169.254 自动地址）。

    手机必须用其中一个地址访问。不能填 127.0.0.1，因为那是"本机自己"，
    在手机上指的是手机自己，永远连不到电脑。
    """
    import socket as _socket
    addrs = []
    try:
        # 主地址：连一个不存在的外部地址，只为让系统选出默认出口网卡，不发包
        s = _socket.socket(_socket.AF_INET, _socket.SOCK_DGRAM)
        try:
            s.connect(("8.8.8.8", 80))
            addrs.append(s.getsockname()[0])
        finally:
            s.close()
    except Exception:
        pass

    # 枚举所有网卡（Windows 可用，失败则忽略）
    try:
        for info in _socket.getaddrinfo(_socket.gethostname(), None, _socket.AF_INET):
            ip = info[4][0]
            if ip not in addrs:
                addrs.append(ip)
    except Exception:
        pass

    out = []
    for ip in addrs:
        if ip.startswith("127.") or ip.startswith("169.254."):
            continue
        out.append(ip)
    return out


def main():
    ap = argparse.ArgumentParser(description="串口到网页网关")
    ap.add_argument("--list", action="store_true", help="列出串口后退出")
    ap.add_argument("--port", default=None, help="串口名，如 COM5")
    ap.add_argument("--http-port", type=int, default=8765, help="HTTP 端口，默认 8765")
    ap.add_argument("--host", default="0.0.0.0", help="监听地址，默认 0.0.0.0（手机可访问）")
    args = ap.parse_args()

    if args.list:
        ports = list(list_ports.comports())
        if not ports:
            print("没有发现串口。检查 USB 线、板子供电。")
        for p in ports:
            print("%-8s %s" % (p.device, p.description))
        return

    port = args.port or pick_port()
    if not port:
        raise SystemExit("没有可用串口，请用 --port COMx 指定，或先 --list 查看。")

    link = Link(port)
    Handler.link = link

    t = threading.Thread(target=link.reader, daemon=True)
    t.start()

    srv = ThreadingHTTPServer((args.host, args.http_port), Handler)
    print("=" * 56)
    print(" 串口 : %s @ %d 8N1" % (port, BAUD))
    print(" 本机 : http://127.0.0.1:%d/" % args.http_port)

    # 手机不能填 127.0.0.1：那指向手机自己。这里列出本机所有局域网地址，
    # 手机与电脑在同一网络时，逐个试其中一个即可。
    for ip in local_ipv4_list():
        print(" 手机 : http://%s:%d/" % (ip, args.http_port))

    print(" 提示 : 手机请连与电脑相同的 Wi-Fi/热点，不要填 127.0.0.1")
    print(" 退出 : Ctrl+C")
    print("=" * 56)

    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n[退出] 停止服务")
    finally:
        link.running = False
        link.close()
        srv.server_close()


if __name__ == "__main__":
    main()
