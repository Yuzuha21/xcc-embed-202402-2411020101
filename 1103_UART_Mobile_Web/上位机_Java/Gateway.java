import com.fazecast.jSerialComm.SerialPort;
import com.sun.net.httpserver.HttpExchange;
import com.sun.net.httpserver.HttpServer;

import java.io.ByteArrayOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.InetSocketAddress;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.nio.file.Paths;
import java.time.LocalDateTime;
import java.time.format.DateTimeFormatter;
import java.util.ArrayDeque;
import java.util.ArrayList;
import java.util.Deque;
import java.util.List;
import java.util.concurrent.BlockingQueue;
import java.util.concurrent.Executors;
import java.util.concurrent.LinkedBlockingQueue;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.locks.ReentrantLock;
import java.util.regex.Matcher;
import java.util.regex.Pattern;

/**
 * UartDhtWeb 上位机 —— 串口到网页的网关（Java 版）
 *
 * 与 Python 版 server.py 功能等价：
 *   GET  /            手机/电脑页面
 *   GET  /api/data    最新数据快照（JSON）
 *   POST /api/sync    用电脑本地时间校时，202 只表示排队
 *
 * 依赖：lib/jSerialComm.jar（唯一的第三方库）
 * 编译：javac -encoding UTF-8 -cp lib/jSerialComm.jar -d out Gateway.java
 * 运行：java -cp "out;lib/jSerialComm.jar" Gateway --port COM5 --http-port 8765
 */
public class Gateway {

    static final int    BAUD          = 115200;
    static final double STALE_SECONDS = 7.0;
    static final double SYNC_TIMEOUT  = 3.0;
    static final int    HISTORY_MAX   = 180;

    static final Pattern ENV_RE =
            Pattern.compile("^ENV,(\\d+),(-?\\d+(?:\\.\\d+)?),(-?\\d+(?:\\.\\d+)?),(OK|ERR)");
    static final Pattern ERR_RE = Pattern.compile("^ERR,DHT11,(\\d+)");

    static final DateTimeFormatter HMS = DateTimeFormatter.ofPattern("HH:mm:ss");
    static final DateTimeFormatter YMD = DateTimeFormatter.ofPattern("yyyy-MM-dd HH:mm:ss");

    // ---------------------------------------------------------------- 数据模型

    static class Sample {
        final String t;
        final double temp;
        final double humi;

        Sample(String t, double temp, double humi) {
            this.t = t;
            this.temp = temp;
            this.humi = humi;
        }
    }

    static class Store {
        volatile boolean connected = false;
        volatile String  portName  = "";
        volatile String  sensorStatus = "unknown";
        volatile int     sensorCode = 0;
        volatile int     seq = 0;

        volatile Double  temp, humi;
        volatile Double  tempMin, tempMax, humiMin, humiMax;
        volatile long    lastValid = 0L;

        final Deque<Sample> history = new ArrayDeque<>();

        volatile String syncState = "idle";
        volatile String syncDetail = "尚未校时";
        volatile String syncWhen = "";
        volatile String syncConfirmed = "";
        volatile int    jobId = 0;

        void onEnv(int s, double t, double h) {
            String stamp = LocalDateTime.now().format(HMS);
            synchronized (this) {
                seq = s;
                temp = t;
                humi = h;
                sensorStatus = "ok";
                sensorCode = 0;
                lastValid = System.currentTimeMillis();

                history.addLast(new Sample(stamp, t, h));
                while (history.size() > HISTORY_MAX) {
                    history.removeFirst();
                }

                tempMin = (tempMin == null) ? t : Math.min(tempMin, t);
                tempMax = (tempMax == null) ? t : Math.max(tempMax, t);
                humiMin = (humiMin == null) ? h : Math.min(humiMin, h);
                humiMax = (humiMax == null) ? h : Math.max(humiMax, h);
            }
        }

        void onErr(int code) {
            synchronized (this) {
                sensorStatus = "err";
                sensorCode = code;
                // 保留上次有效读数与时间，不覆盖
            }
        }

        void setSync(String state, String detail, String confirmed) {
            synchronized (this) {
                syncState = state;
                syncDetail = detail;
                syncWhen = LocalDateTime.now().format(HMS);
                if (confirmed != null) {
                    syncConfirmed = confirmed;
                }
            }
        }

        String snapshotJson() {
            double age;
            boolean stale;
            String recvText;
            synchronized (this) {
                if (temp == null) {
                    age = -1;
                    stale = true;
                    recvText = "--:--:--";
                } else {
                    age = (System.currentTimeMillis() - lastValid) / 1000.0;
                    stale = age > STALE_SECONDS;
                    recvText = LocalDateTime.now().format(HMS);
                    // 接收时间应取最后有效样本的时刻
                    recvText = new java.text.SimpleDateFormat("HH:mm:ss")
                            .format(new java.util.Date(lastValid));
                }

                StringBuilder sb = new StringBuilder(4096);
                sb.append('{');
                sb.append("\"connected\":").append(connected).append(',');
                sb.append("\"port\":").append(q(portName)).append(',');
                sb.append("\"baud\":").append(BAUD).append(',');
                sb.append("\"stale\":").append(stale).append(',');
                sb.append("\"age_sec\":").append(age < 0 ? "null" : String.format("%.1f", age)).append(',');
                sb.append("\"sensor_status\":").append(q(sensorStatus)).append(',');
                sb.append("\"sensor_code\":").append(sensorCode).append(',');
                sb.append("\"seq\":").append(seq).append(',');
                sb.append("\"temp\":").append(num(temp)).append(',');
                sb.append("\"humi\":").append(num(humi)).append(',');
                sb.append("\"temp_min\":").append(num(tempMin)).append(',');
                sb.append("\"temp_max\":").append(num(tempMax)).append(',');
                sb.append("\"humi_min\":").append(num(humiMin)).append(',');
                sb.append("\"humi_max\":").append(num(humiMax)).append(',');
                sb.append("\"recv_time\":").append(q(recvText)).append(',');

                sb.append("\"history\":[");
                boolean first = true;
                for (Sample s : history) {
                    if (!first) sb.append(',');
                    first = false;
                    sb.append("{\"t\":").append(q(s.t))
                      .append(",\"temp\":").append(num(s.temp))
                      .append(",\"humi\":").append(num(s.humi)).append('}');
                }
                sb.append("],");

                sb.append("\"sync\":{");
                sb.append("\"state\":").append(q(syncState)).append(',');
                sb.append("\"detail\":").append(q(syncDetail)).append(',');
                sb.append("\"when\":").append(q(syncWhen)).append(',');
                sb.append("\"confirmed\":").append(q(syncConfirmed));
                sb.append('}');
                sb.append('}');
                return sb.toString();
            }
        }

        static String num(Double d) {
            if (d == null) return "null";
            // 保留一位小数，与传感器精度一致；避免 25.0 输出成 25
            return String.format("%.1f", d);
        }

        static String q(String s) {
            if (s == null) return "null";
            StringBuilder sb = new StringBuilder(s.length() + 8);
            sb.append('"');
            for (int i = 0; i < s.length(); i++) {
                char c = s.charAt(i);
                switch (c) {
                    case '"':  sb.append("\\\""); break;
                    case '\\': sb.append("\\\\"); break;
                    case '\n': sb.append("\\n");  break;
                    case '\r': sb.append("\\r");  break;
                    case '\t': sb.append("\\t");  break;
                    default:
                        if (c < 0x20) sb.append(String.format("\\u%04x", (int) c));
                        else sb.append(c);
                }
            }
            sb.append('"');
            return sb.toString();
        }
    }

    // ---------------------------------------------------------------- 串口链路

    static class Link {
        final Store store;
        final String requestedPort;
        final BlockingQueue<String> respQ = new LinkedBlockingQueue<>();
        final ReentrantLock writeLock = new ReentrantLock();
        volatile SerialPort port;
        volatile boolean running = true;

        Link(Store store, String requestedPort) {
            this.store = store;
            this.requestedPort = requestedPort;
        }

        static String pickPort() {
            SerialPort[] all = SerialPort.getCommPorts();
            for (SerialPort p : all) {
                String d = (p.getDescriptivePortName() == null ? "" : p.getDescriptivePortName())
                        .toLowerCase();
                if (d.contains("usb") || d.contains("serial") || d.contains("cdc")) {
                    return p.getSystemPortName();
                }
            }
            return all.length > 0 ? all[0].getSystemPortName() : null;
        }

        void start() {
            Thread t = new Thread(this::reader, "serial-reader");
            t.setDaemon(true);
            t.start();
        }

        boolean open() {
            String name = (requestedPort != null && !requestedPort.isEmpty())
                    ? requestedPort : pickPort();
            if (name == null) {
                System.out.println("[串口] 没有发现任何串口，检查 USB 线与板子供电");
                store.connected = false;
                return false;
            }
            try {
                SerialPort p = SerialPort.getCommPort(name);
                p.setComPortParameters(BAUD, 8, SerialPort.ONE_STOP_BIT, SerialPort.NO_PARITY);
                p.setFlowControl(SerialPort.FLOW_CONTROL_DISABLED);
                p.setComPortTimeouts(SerialPort.TIMEOUT_READ_SEMI_BLOCKING, 200, 0);
                if (!p.openPort()) {
                    store.connected = false;
                    store.portName = name;
                    return false;
                }
                port = p;
                store.portName = name;
                store.connected = true;
                System.out.println("[串口] " + name + " 已打开，" + BAUD + " 8N1");
                return true;
            } catch (Exception e) {
                store.connected = false;
                store.portName = name;
                return false;
            }
        }

        void close() {
            SerialPort p = port;
            if (p != null) {
                try { p.closePort(); } catch (Exception ignore) { }
            }
            port = null;
            store.connected = false;
        }

        boolean write(byte[] data) {
            writeLock.lock();
            try {
                SerialPort p = port;
                if (p == null || !p.isOpen()) return false;
                int n = p.writeBytes(data, data.length);
                return n == data.length;
            } catch (Exception e) {
                return false;
            } finally {
                writeLock.unlock();
            }
        }

        void reader() {
            ByteArrayOutputStream buf = new ByteArrayOutputStream();
            byte[] tmp = new byte[256];
            boolean failLogged = false;

            while (running) {
                if (port == null || !port.isOpen()) {
                    if (!open()) {
                        if (!failLogged) {
                            // 只提示一次，避免每秒刷屏；插好板子或关掉占用串口的程序后会自动连上
                            String want = (requestedPort != null && !requestedPort.isEmpty())
                                    ? requestedPort : "(自动)";
                            System.out.println("[串口] 暂时打不开 " + want
                                    + "，每 2 秒重试。插好板子/关掉串口助手后会自动连上。");
                            failLogged = true;
                        }
                        sleepQuiet(2000);
                        continue;
                    }
                    failLogged = false;
                    buf.reset();
                }

                int n;
                try {
                    n = port.readBytes(tmp, tmp.length);
                } catch (Exception e) {
                    System.out.println("[串口] 读异常，准备重连：" + e.getMessage());
                    close();
                    respQ.clear();
                    sleepQuiet(500);
                    continue;
                }

                if (n <= 0) continue;

                buf.write(tmp, 0, n);
                byte[] all = buf.toByteArray();

                int start = 0;
                for (int i = 0; i < all.length; i++) {
                    if (all[i] == '\n') {
                        String text = new String(all, start, i - start, StandardCharsets.US_ASCII).trim();
                        if (!text.isEmpty()) handleLine(text);
                        start = i + 1;
                    }
                }
                buf.reset();
                if (start < all.length) buf.write(all, start, all.length - start);

                if (buf.size() > 512) buf.reset();   // 长时间无换行，防止无限增长
            }
        }

        void handleLine(String text) {
            Matcher m = ENV_RE.matcher(text);
            if (m.find()) {
                try {
                    int seq = Integer.parseInt(m.group(1));
                    double t = Double.parseDouble(m.group(2));
                    double h = Double.parseDouble(m.group(3));
                    store.onEnv(seq, t, h);
                } catch (NumberFormatException ignore) { }
                return;
            }

            m = ERR_RE.matcher(text);
            if (m.find()) {
                try {
                    store.onErr(Integer.parseInt(m.group(1)));
                } catch (NumberFormatException ignore) { }
                return;
            }

            if (text.startsWith("ACK") || text.startsWith("INVALID") || text.startsWith("TIME")) {
                respQ.offer(text);
            }
            // 其余（含空行、调试输出）忽略
        }

        String waitResp(long deadlineMillis) {
            long left = deadlineMillis - System.currentTimeMillis();
            if (left <= 0) return null;
            try {
                return respQ.poll(left, TimeUnit.MILLISECONDS);
            } catch (InterruptedException e) {
                Thread.currentThread().interrupt();
                return null;
            }
        }

        // ------------------------------------------------------------ 校时事务

        void doSync() {
            respQ.clear();
            store.setSync("queued", "已下发，等待开发板确认", null);

            long deadline = System.currentTimeMillis() + (long) (SYNC_TIMEOUT * 1000);

            // 1) 0xFF 探测：用必然非法的字节把分组位置推到 7，强制回到边界
            boolean cleared = false;
            for (int i = 0; i < 7; i++) {
                if (!write(new byte[]{(byte) 0xFF})) {
                    store.setSync("fail", "串口不可写，校时未下发", null);
                    return;
                }
                String line = waitResp(deadline);
                if (line == null) {
                    store.setSync("timeout", "探测阶段无应答（超时 " + (int) SYNC_TIMEOUT + "s）", null);
                    return;
                }
                if (line.startsWith("INVALID")) {
                    cleared = true;
                    break;
                }
                // 是 ACK，说明还差几个字节，继续探测
            }

            if (!cleared) {
                store.setSync("timeout", "探测 7 次仍未对齐组包边界", null);
                return;
            }

            // 2) 发送 7 字节电脑时间
            LocalDateTime now = LocalDateTime.now();
            byte[] pkt = new byte[]{
                    (byte) (now.getYear() % 100),
                    (byte) now.getMonthValue(),
                    (byte) now.getDayOfMonth(),
                    (byte) now.getDayOfWeek().getValue(),   // 周一=1 … 周日=7，与协议一致
                    (byte) now.getHour(),
                    (byte) now.getMinute(),
                    (byte) now.getSecond()
            };
            if (!write(pkt)) {
                store.setSync("fail", "日期包发送失败", null);
                return;
            }

            // 探测阶段已用掉部分时间，这里重新计时
            deadline = System.currentTimeMillis() + (long) (SYNC_TIMEOUT * 1000);

            // 3) 7 个字节会回 6 条 ACK + 1 条结果，必须跳过 ACK 只认 TIME/INVALID
            String result = null;
            while (true) {
                String r = waitResp(deadline);
                if (r == null) {
                    store.setSync("timeout", "日期包无应答（超时 " + (int) SYNC_TIMEOUT + "s）", null);
                    return;
                }
                if (r.startsWith("TIME") || r.startsWith("INVALID")) {
                    result = r;
                    break;
                }
            }

            if (result.startsWith("TIME")) {
                store.setSync("ok", result, now.format(YMD));
            } else {
                store.setSync("fail", "开发板拒绝：" + result + "（字段超范围，原时钟未改动）", null);
            }
        }

        void startSyncJob() {
            store.jobId++;
            Thread t = new Thread(this::doSync, "sync-job");
            t.setDaemon(true);
            t.start();
        }
    }

    static void sleepQuiet(long ms) {
        try { Thread.sleep(ms); } catch (InterruptedException e) { Thread.currentThread().interrupt(); }
    }

    // ---------------------------------------------------------------- HTTP

    static void send(HttpExchange ex, int code, String body, String contentType) throws IOException {
        byte[] bytes = body.getBytes(StandardCharsets.UTF_8);
        ex.getResponseHeaders().set("Content-Type", contentType);
        ex.getResponseHeaders().set("Cache-Control", "no-store");
        ex.sendResponseHeaders(code, bytes.length);
        try (OutputStream os = ex.getResponseBody()) {
            os.write(bytes);
        }
    }

    static List<String> localIpv4() {
        List<String> out = new ArrayList<>();
        try {
            for (java.net.NetworkInterface ni : java.util.Collections.list(
                    java.net.NetworkInterface.getNetworkInterfaces())) {
                if (!ni.isUp() || ni.isLoopback()) continue;
                for (java.net.InterfaceAddress ia : ni.getInterfaceAddresses()) {
                    java.net.InetAddress a = ia.getAddress();
                    if (a instanceof java.net.Inet4Address) {
                        String ip = a.getHostAddress();
                        if (!ip.startsWith("169.254.") && !out.contains(ip)) out.add(ip);
                    }
                }
            }
        } catch (Exception ignore) { }
        return out;
    }

    // ---------------------------------------------------------------- main

    public static void main(String[] args) throws Exception {
        String portArg = null;
        int httpPort = 8765;
        boolean listOnly = false;
        String pagePath = "index.html";

        for (int i = 0; i < args.length; i++) {
            String a = args[i];
            switch (a) {
                case "--port":      portArg = args[++i]; break;
                case "--http-port": httpPort = Integer.parseInt(args[++i]); break;
                case "--page":      pagePath = args[++i]; break;
                case "--list":      listOnly = true; break;
                case "-h":
                case "--help":
                    System.out.println("用法: java Gateway [--port COM5] [--http-port 8765] [--page index.html] [--list]");
                    return;
                default:
                    System.out.println("未知参数: " + a);
                    return;
            }
        }

        if (listOnly) {
            SerialPort[] ports = SerialPort.getCommPorts();
            if (ports.length == 0) {
                System.out.println("没有发现串口。检查 USB 线、板子供电。");
            }
            for (SerialPort p : ports) {
                System.out.printf("%-8s %s%n", p.getSystemPortName(), p.getDescriptivePortName());
            }
            return;
        }

        // 页面文件
        String page;
        Path pp = Paths.get(pagePath);
        if (!Files.exists(pp)) {
            System.out.println("找不到页面文件: " + pp.toAbsolutePath());
            System.out.println("请把 index.html 放在程序同一目录，或用 --page 指定。");
            return;
        }
        page = new String(Files.readAllBytes(pp), StandardCharsets.UTF_8);

        Store store = new Store();
        Link link = new Link(store, portArg);
        link.start();

        HttpServer server;
        try {
            server = HttpServer.create(new InetSocketAddress("0.0.0.0", httpPort), 0);
        } catch (Exception e) {
            System.out.println("HTTP 端口 " + httpPort + " 无法监听：" + e.getMessage());
            System.out.println("可能已被占用（另一个网关实例？），换 --http-port 8766 试试。");
            return;
        }

        final String pageFinal = page;

        server.createContext("/", ex -> {
            try {
                String path = ex.getRequestURI().getPath();
                if ("/".equals(path) || "/index.html".equals(path)) {
                    send(ex, 200, pageFinal, "text/html; charset=utf-8");
                } else if ("/api/data".equals(path)) {
                    send(ex, 200, store.snapshotJson(), "application/json; charset=utf-8");
                } else if ("/api/sync".equals(path)) {
                    if (!"POST".equalsIgnoreCase(ex.getRequestMethod())) {
                        send(ex, 405, "{\"error\":\"use POST\"}", "application/json; charset=utf-8");
                        return;
                    }
                    int job = store.jobId + 1;
                    link.startSyncJob();
                    send(ex, 202,
                         "{\"accepted\":true,\"job\":" + job
                         + ",\"note\":\"202 仅表示已排队，结果见 /api/data 的 sync.state\"}",
                         "application/json; charset=utf-8");
                } else {
                    send(ex, 404, "{\"error\":\"not found\"}", "application/json; charset=utf-8");
                }
            } catch (IOException e) {
                // 客户端断开，忽略
            } finally {
                ex.close();
            }
        });

        server.setExecutor(Executors.newFixedThreadPool(8));
        server.start();

        String line = "========================================================";
        System.out.println(line);
        System.out.println(" 串口 : " + (portArg != null ? portArg : "(自动选择)") + " @ " + BAUD + " 8N1");
        System.out.println(" 本机 : http://127.0.0.1:" + httpPort + "/");
        for (String ip : localIpv4()) {
            System.out.println(" 手机 : http://" + ip + ":" + httpPort + "/");
        }
        System.out.println(" 提示 : 手机请连与电脑相同的 Wi-Fi/热点，不要填 127.0.0.1");
        System.out.println(" 退出 : Ctrl+C");
        System.out.println(line);

        // 主线程常驻
        Thread.currentThread().join();
    }
}
