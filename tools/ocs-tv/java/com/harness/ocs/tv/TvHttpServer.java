package com.harness.ocs.tv;

import android.content.Context;
import android.content.Intent;
import android.os.Build;
import android.os.Handler;
import android.os.Looper;
import android.util.Log;

import java.io.BufferedInputStream;
import java.io.ByteArrayOutputStream;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.InetSocketAddress;
import java.net.ServerSocket;
import java.net.Socket;
import java.net.URLDecoder;
import java.net.URLEncoder;
import java.security.MessageDigest;
import java.util.HashMap;
import java.util.Map;
import java.util.concurrent.atomic.AtomicReference;

/**
 * ç”µè§†ä¾§çš„æŽ¥æ”¶ç«¯ï¼šåœ¨å±€åŸŸç½‘å›ºå®šç«¯å£ä¸Šç­‰ç€ï¼ŒOCS æœåŠ¡å™¨æŠŠæ’­æ”¾æŒ‡ä»¤ç›´æŽ¥ POST è¿‡æ¥ã€‚
 *
 * æœ‰äº†è¿™ä¸ªç«¯å£ï¼ŒæŠ•å±å°±ä¸å†ä¾èµ–ã€Œç”µè§†å½“å‰è¿žçš„æ˜¯å“ªå° OCSã€â€”â€”åªè¦æœåŠ¡å™¨èƒ½è®¿é—®åˆ°ç”µè§†çš„
 * å±€åŸŸç½‘åœ°å€ï¼Œå°±èƒ½æŒ‡æŒ¥å®ƒï¼›æ¢åŸŸåã€æ¢å®žä¾‹ã€å¤šå°æœåŠ¡å™¨å…±ç”¨åŒä¸€å°ç”µè§†éƒ½ä¸ç”¨å†åŽ»ç”µè§†ä¸Šæ”¹è®¾ç½®ã€‚
 *
 * åè®®æ˜¯æœ€å°çš„ HTTP/1.1ï¼š
 *   GET  /ping                          â†’ æŠ¥èº«ä»½ï¼ˆæœåŠ¡å™¨ç”¨æ¥ç¡®è®¤ã€Œè¿™å°ç”µè§†çœŸçš„åœ¨å¬ã€ï¼‰
 *   POST /play?file=&base=&seq=         â†’ ç«‹åˆ»æ’­æ”¾ base/obs/file
 *   POST /stop                          â†’ é€€å‡ºæ’­æ”¾
 */
final class TvHttpServer {

    static final int PORT = 18099;
    static final String VER = "1.23";
    private static final String TAG = "ocs-tv";

    private static final Handler MAIN = new Handler(Looper.getMainLooper());

    private static ServerSocket server;
    private static volatile boolean running;
    private static Context appCtx;
    /** 最后一次已接受的播放序号；停止后迟到的旧 /play 必须被丢弃。 */
    private static long lastPlaySeq;
    /** 服务端启动 epoch；服务端重启 seq 归零时，新 epoch 必须重置 seq 闸门。 */
    private static String lastPlayEpoch = "";
    /** 服务端反向 WS 连进来后，TV 用这条连接回 ack；cast 仍复用同一套 seq/epoch 闸门。 */
    private static final AtomicReference<OutputStream> reverseWsOut = new AtomicReference<>();

    private TvHttpServer() {
    }

    /** å¼€å§‹ç›‘å¬ï¼›é‡å¤è°ƒç”¨æ— å‰¯ä½œç”¨ï¼ˆåœ°å€å˜äº†ä¸ç”¨é‡å¯ï¼‰ã€‚ */
    static synchronized void start(Context ctx) {
        if (running) {
            return;
        }
        appCtx = ctx.getApplicationContext();
        running = true;
        Thread t = new Thread(new Runnable() {
            @Override
            public void run() {
                loop();
            }
        }, "ocs-tv-http");
        t.setDaemon(true);
        t.start();
    }

    static synchronized void stop() {
        running = false;
        if (server != null) {
            try {
                server.close();
            } catch (Exception ignored) {
                // å…³æŽ‰ç›‘å¬å¤±è´¥æ— æ‰€è°“ï¼Œè¿›ç¨‹é€€å‡ºæ—¶å†…æ ¸ä¼šå›žæ”¶
            }
            server = null;
        }
    }

    /** 看门狗用：监听线程是否还活着（不判断端口是否 bind 成功）。 */
    static boolean isRunning() {
        return running;
    }

    /**
     * 播放序号闸门：只接受比“最后一次播放”更大的序号。
     * 停止时保留 lastPlaySeq，因此停止后迟到的旧 /play 或旧 cast 事件不会再起播；
     * 下一次新投屏的 seq 必须更大。
     */
    static synchronized boolean acceptPlaySeq(long seq) {
        return acceptPlaySeq(seq, "");
    }

    static synchronized boolean acceptPlaySeq(long seq, String epoch) {
        String e = epoch == null ? "" : epoch.trim();
        if (!e.isEmpty() && !e.equals(lastPlayEpoch)) {
            // 服务端进程重启会生成新 epoch，seq 可能从 1 重新开始；
            // 不清闸门的话，TV 会一直忽略新投屏。
            Log.i(TAG, "新播放 epoch=" + e + "，重置 seq 闸门（旧 epoch=" + lastPlayEpoch + "）");
            lastPlayEpoch = e;
            lastPlaySeq = 0;
        }
        if (seq > 0 && seq <= lastPlaySeq) {
            Log.i(TAG, "忽略过期播放 seq=" + seq + " last=" + lastPlaySeq + " epoch=" + lastPlayEpoch);
            return false;
        }
        if (seq > lastPlaySeq) {
            lastPlaySeq = seq;
        }
        return true;
    }

    /** 供 CastPoller / TvWsClient 在启动播放器前调用，和 HTTP /play 共用同一闸门。 */
    static boolean notePlaySeq(long seq, String epoch) {
        return acceptPlaySeq(seq, epoch);
    }

    private static void loop() {
        while (running) {
            try {
                if (server == null) {
                    ServerSocket s = new ServerSocket();
                    s.setReuseAddress(true);
                    s.bind(new InetSocketAddress(PORT));
                    server = s;
                    Log.i(TAG, "HTTP æŽ¥æ”¶ç«¯å·²ç›‘å¬ :" + PORT);
                }
                final Socket sock = server.accept();
                Thread worker = new Thread(new Runnable() {
                    @Override
                    public void run() {
                        handle(sock);
                    }
                }, "ocs-tv-http-req");
                worker.setDaemon(true);
                worker.start();
            } catch (Exception e) {
                if (!running) {
                    return;
                }
                // ç«¯å£è¢«å ç”¨ / ç½‘å¡æŠ–åŠ¨ï¼šæ­‡ä¸€ä¸‹å†é‡è¯•ï¼Œåˆ«æŠŠå°é”™è¯¯åˆ·æˆæ­»å¾ªçŽ¯
                try {
                    Thread.sleep(1000);
                } catch (InterruptedException ie) {
                    return;
                }
            }
        }
    }

    private static void handle(Socket sock) {
        try {
            sock.setSoTimeout(4000);
            InputStream in = new BufferedInputStream(sock.getInputStream());
            String requestLine = readLine(in);
            if (requestLine == null || requestLine.isEmpty()) {
                return;
            }
            int contentLength = 0;
            Map<String, String> headers = new HashMap<>();
            String line;
            while ((line = readLine(in)) != null && !line.isEmpty()) {
                int colon = line.indexOf(':');
                if (colon > 0) {
                    String hk = line.substring(0, colon).trim().toLowerCase();
                    String hv = line.substring(colon + 1).trim();
                    headers.put(hk, hv);
                    if ("content-length".equals(hk)) {
                        try {
                            contentLength = Integer.parseInt(hv);
                        } catch (NumberFormatException ignored) {
                            contentLength = 0;
                        }
                    }
                }
            }
            if (contentLength > 0) {
                byte[] body = new byte[Math.min(contentLength, 8192)];
                int read = 0;
                while (read < body.length) {
                    int n = in.read(body, read, body.length - read);
                    if (n < 0) {
                        break;
                    }
                    read += n;
                }
            }

            String[] parts = requestLine.split(" ");
            String method = parts.length > 0 ? parts[0] : "GET";
            String target = parts.length > 1 ? parts[1] : "/";
            String path = target;
            String query = "";
            int q = target.indexOf('?');
            if (q >= 0) {
                path = target.substring(0, q);
                query = target.substring(q + 1);
            }
            Map<String, String> params = parseQuery(query);

            // 服务端反向 WebSocket：服务端主动连 TV:18099/ws。
            // 这是 TV 主动连 OCS 失败时的第二条控制通道；HTTP /play 仍保留，不互相替代。
            if ("/ws".equals(path) && "websocket".equalsIgnoreCase(headers.get("upgrade"))) {
                handleReverseWebSocket(sock, in, headers);
                return;
            }

            if ("/registry".equals(path)) {
                // 只读 TV 内存里的最近一次 registry 解析/探测结果；不发任何新请求。
                // 测试用它断言固定顺序、每台解析地址、201 未探测且不在 probe targets 里。
                respond(sock, 200, ServerRegistry.snapshotJson());
                return;
            }
            if ("/ping".equals(path)) {
                // base 是电视当前实际加载的服务器（动态探测结果），方便服务器/测试确认选服结果。
                String base = appCtx == null ? ServerDialogActivity.DEFAULT_URL
                        : appCtx.getSharedPreferences(ServerDialogActivity.PREFS, Context.MODE_PRIVATE)
                        .getString(ServerDialogActivity.KEY_URL, ServerDialogActivity.DEFAULT_URL);
                respond(sock, 200, "{\"app\":\"ocs-tv\",\"ver\":\"" + VER + "\",\"name\":\"" + escapeJson(Build.MODEL) + "\""
                        + ",\"ip\":\"" + localIpv4() + "\",\"port\":" + PORT
                        + ",\"base\":\"" + escapeJson(base) + "\"}");
                return;
            }
            if ("/open-wireless-display".equals(path)) {
                // 只能「打开电视自带的投屏接收界面」：Miracast 走 Wi-Fi Direct，
                // 真正的连接由手机与电视的系统完成，OCS 无法代劳（AOSP 也没有 sink API）。
                respond(sock, 200, WirelessDisplay.open(appCtx));
                return;
            }
            if ("/packages".equals(path)) {
                // 调试用：电视装在用户手里，服务器看不到包列表；
                // 需要确认投屏组件包名时，让电视自己报出来。
                respond(sock, 200, WirelessDisplay.packages(appCtx, params.get("q")));
                return;
            }
            if ("/play".equals(path) && "POST".equalsIgnoreCase(method)) {
                long seq = parseLong(params.get("seq"));
                String file = params.get("file");
                String base = params.get("base");
                String epoch = params.get("epoch");
                if (file == null || file.isEmpty()) {
                    respond(sock, 400, "{\"ok\":false,\"error\":\"no file\"}");
                    return;
                }
                if (!acceptPlaySeq(seq, epoch)) {
                    respond(sock, 200, "{\"ok\":true,\"ignored\":true,\"seq\":" + seq + "}");
                    return;
                }
                play(file, base, seq, epoch);
                respond(sock, 200, "{\"ok\":true,\"seq\":" + seq + "}");
                return;
            }
            if ("/state".equals(path)) {
                // è°ƒè¯•ç”¨ï¼šå½“å‰æ’­åˆ°å“ªã€æ˜¯å¦æš‚åœã€å€é€Ÿå¤šå°‘ï¼ˆåŒæ­¥æœ‰æ²¡æœ‰ç”Ÿæ•ˆä¸€çœ¼å¯è§ï¼‰
                respond(sock, 200, PlayerActivity.stateJson());
                return;
            }
            if ("/ctl".equals(path)) {
                // 手机是遥控器：进度、播放/暂停、倍速都跟着手机走。
                // 带 seq/epoch 时交给播放器过滤：旧视频/旧 epoch 的 ctl 不能把新视频拉回去。
                double pos = parseDouble(params.get("pos"), -1);
                boolean paused = "1".equals(params.get("paused")) || "true".equals(params.get("paused"));
                float rate = (float) parseDouble(params.get("rate"), 0);
                PlayerActivity.remote(pos, paused, rate, parseLong(params.get("seq")), params.get("epoch"));
                respond(sock, 200, "{\"ok\":true}");
                return;
            }
            if ("/stop".equals(path)) {
                MAIN.post(new Runnable() {
                    @Override
                    public void run() {
                        // å…³æŽ‰æ­£åœ¨æ’­çš„æ’­æ”¾å™¨å°±æ˜¯ã€Œåœæ­¢æŠ•å±ã€ï¼›æ²¡åœ¨æ’­å°±æ˜¯ç©ºæ“ä½œ
                        PlayerActivity.finishAll();
                    }
                });
                respond(sock, 200, "{\"ok\":true}");
                return;
            }
            respond(sock, 404, "{\"ok\":false}");
        } catch (Exception e) {
            Log.w(TAG, "è¯·æ±‚å¤„ç†å¤±è´¥: " + e);
        } finally {
            try {
                sock.close();
            } catch (Exception ignored) {
                // å¯¹ç«¯å·²æ–­å¼€ï¼Œå¿½ç•¥
            }
        }
    }

    /** èµ·æ’­æ”¾å™¨ï¼›ack ä¼šåœ¨æ’­æ”¾å™¨æ‹¿åˆ°ç¬¬ä¸€å¸§åŽè‡ªå·±å‘å›žåŽ»ï¼Œæ‰€ä»¥è¿™é‡Œåªç®¡æŠŠæŒ‡ä»¤å˜æˆ Intentã€‚ */
    private static void play(final String file, final String base, final long seq, final String epoch) {
        final String playBase = (base == null || base.isEmpty()) ? ServerDialogActivity.DEFAULT_URL : base;
        MAIN.post(new Runnable() {
            @Override
            public void run() {
                try {
                    // å…ˆå…³æŽ‰ä¸Šä¸€é›†ï¼šæŠ•å±æ˜¯ã€Œè·Ÿç€æ‰‹æœºæ¢å°ã€ï¼Œå ç€å¼€ä¼šåœ¨å±å¹•ä¸Šç•™ä¸‹ä¸¤ä¸ªæ’­æ”¾å™¨ï¼Œ
                    // åŽèµ·çš„é‚£ä¸ªæ‹¿ä¸åˆ°ç„¦ç‚¹ã€ä¸ä¼šèµ° onPreparedï¼Œå›žæ‰§å°±æ°¸è¿œç­‰ä¸åˆ°ã€‚
                    PlayerActivity.finishAll();
                    Intent i = new Intent(appCtx, PlayerActivity.class);
                    i.putExtra("url", trimSlash(playBase) + "/obs/" + encodePath(file));
                    i.putExtra("name", file);
                    i.putExtra("base", playBase);
                    i.putExtra("seq", seq);
                    i.putExtra("epoch", epoch == null ? "" : epoch);
                    i.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK);
                    appCtx.startActivity(i);
                } catch (Exception e) {
                    Log.w(TAG, "èµ·æ’­æ”¾å™¨å¤±è´¥: " + e);
                }
            }
        });
    }

    /** TV 播放器真正起播后调用：反向 WS 在线就回 ack，服务端不必依赖 HTTP 回执。 */
    static void sendAck(long seq) {
        OutputStream out = reverseWsOut.get();
        if (out == null || seq <= 0) {
            return;
        }
        try {
            sendFrame(out, 0x1, ("{\"type\":\"ack\",\"seq\":" + seq + "}").getBytes("UTF-8"));
            Log.i(TAG, "反向 WS ack seq=" + seq);
        } catch (Exception e) {
            Log.w(TAG, "反向 WS ack 失败: " + e);
        }
    }

    private static void handleReverseWebSocket(Socket sock, InputStream in, Map<String, String> headers) throws Exception {
        // HTTP 请求层设置了 4 秒读超时；升级成 WS 后必须取消，否则空闲 4 秒就断开，
        // 播放器 prepare 稍慢时 ack 还没回来连接就没了。
        sock.setSoTimeout(0);
        String key = headers.get("sec-websocket-key");
        if (key == null || key.isEmpty()) {
            respond(sock, 400, "{\"ok\":false,\"error\":\"no websocket key\"}");
            return;
        }
        String accept = android.util.Base64.encodeToString(
                MessageDigest.getInstance("SHA-1").digest((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").getBytes("UTF-8")),
                android.util.Base64.NO_WRAP);
        OutputStream out = sock.getOutputStream();
        out.write(("HTTP/1.1 101 Switching Protocols\r\n"
                + "Upgrade: websocket\r\n"
                + "Connection: Upgrade\r\n"
                + "Sec-WebSocket-Accept: " + accept + "\r\n\r\n").getBytes("UTF-8"));
        out.flush();
        reverseWsOut.set(out);
        Log.i(TAG, "服务端反向 WS 已连接");
        try {
            while (running && !sock.isClosed()) {
                WsFrame f = readFrame(in);
                if (f == null || f.opcode == 0x8) {
                    break;
                }
                if (f.opcode == 0x9) {
                    sendFrame(out, 0xA, f.payload);
                    continue;
                }
                if (f.opcode == 0x1) {
                    handleReverseWsText(new String(f.payload, "UTF-8"));
                }
            }
        } finally {
            reverseWsOut.compareAndSet(out, null);
            Log.i(TAG, "服务端反向 WS 断开");
        }
    }

    private static void handleReverseWsText(String text) {
        try {
            org.json.JSONObject o = new org.json.JSONObject(text);
            String type = o.optString("type", "");
            long seq = o.optLong("seq", 0);
            String file = o.isNull("file") ? "" : o.optString("file", "");
            String sourceBase = o.isNull("source_base") ? "" : o.optString("source_base", "");
            String epoch = o.isNull("epoch") ? "" : o.optString("epoch", "");
            double pos = o.optDouble("pos", -1);
            boolean paused = o.optBoolean("paused", false);
            float rate = (float) o.optDouble("rate", 0);
            if ("cast".equals(type)) {
                CastPoller.applyCast(file, seq, pos, paused, rate, sourceBase, epoch);
                // 不在这里回执：这时播放器还在 prepare，提前 ack 会让服务端过早 flush
                // 最后一条 ctl，播放器拿到第一帧前就被 seek 打乱。ack 统一由
                // PlayerActivity.onPrepared → applyPendingThenAck() 发送。
            } else if ("ctl".equals(type)) {
                PlayerActivity.remote(pos, paused, rate, seq, epoch);
            } else if ("stop".equals(type)) {
                CastPoller.applyCast("", seq, pos, paused, rate, sourceBase, epoch);
            }
        } catch (Exception e) {
            Log.w(TAG, "反向 WS 解析失败: " + text, e);
        }
    }

    private static final class WsFrame {
        final int opcode;
        final byte[] payload;

        WsFrame(int opcode, byte[] payload) {
            this.opcode = opcode;
            this.payload = payload;
        }
    }

    private static WsFrame readFrame(InputStream in) throws Exception {
        int b0 = in.read();
        if (b0 < 0) {
            return null;
        }
        int b1 = in.read();
        if (b1 < 0) {
            return null;
        }
        int opcode = b0 & 0x0F;
        boolean masked = (b1 & 0x80) != 0;
        long len = b1 & 0x7F;
        if (len == 126) {
            len = (in.read() << 8) | in.read();
        } else if (len == 127) {
            len = 0;
            for (int i = 0; i < 8; i++) {
                len = (len << 8) | (in.read() & 0xFF);
            }
        }
        if (len < 0 || len > 1024 * 1024) {
            return null;
        }
        byte[] mask = null;
        if (masked) {
            mask = new byte[4];
            readFully(in, mask);
        }
        byte[] payload = new byte[(int) len];
        readFully(in, payload);
        if (masked) {
            for (int i = 0; i < payload.length; i++) {
                payload[i] ^= mask[i % 4];
            }
        }
        return new WsFrame(opcode, payload);
    }

    private static void readFully(InputStream in, byte[] buf) throws Exception {
        int off = 0;
        while (off < buf.length) {
            int n = in.read(buf, off, buf.length - off);
            if (n < 0) {
                throw new java.io.EOFException();
            }
            off += n;
        }
    }

    private static void sendFrame(OutputStream out, int opcode, byte[] payload) throws Exception {
        synchronized (out) {
            out.write(0x80 | opcode);
            int len = payload.length;
            if (len < 126) {
                out.write(len);
            } else if (len < 65536) {
                out.write(126);
                out.write((len >> 8) & 0xFF);
                out.write(len & 0xFF);
            } else {
                out.write(127);
                for (int i = 7; i >= 0; i--) {
                    out.write((int) ((long) len >> (8 * i)) & 0xFF);
                }
            }
            out.write(payload);
            out.flush();
        }
    }

    private static void respond(Socket sock, int code, String body) {
        try {
            byte[] bytes = body.getBytes("UTF-8");
            String head = "HTTP/1.1 " + code + " " + (code == 200 ? "OK" : "ERR") + "\r\n"
                    + "Content-Type: application/json; charset=utf-8\r\n"
                    + "Content-Length: " + bytes.length + "\r\n"
                    + "Connection: close\r\n\r\n";
            OutputStream out = sock.getOutputStream();
            out.write(head.getBytes("UTF-8"));
            out.write(bytes);
            out.flush();
        } catch (Exception ignored) {
            // å®¢æˆ·ç«¯æå‰æ–­å¼€ï¼šæ²¡æœ‰éœ€è¦æ¸…ç†çš„çŠ¶æ€
        }
    }

    private static String readLine(InputStream in) throws Exception {
        ByteArrayOutputStream buf = new ByteArrayOutputStream();
        int c;
        while ((c = in.read()) != -1) {
            if (c == '\n') {
                break;
            }
            if (c != '\r') {
                buf.write(c);
            }
            if (buf.size() > 8192) {
                break;
            }
        }
        if (c == -1 && buf.size() == 0) {
            return null;
        }
        return new String(buf.toByteArray(), "UTF-8");
    }

    private static Map<String, String> parseQuery(String query) {
        Map<String, String> map = new HashMap<>();
        if (query == null || query.isEmpty()) {
            return map;
        }
        for (String pair : query.split("&")) {
            if (pair.isEmpty()) {
                continue;
            }
            int eq = pair.indexOf('=');
            String k = eq >= 0 ? pair.substring(0, eq) : pair;
            String v = eq >= 0 ? pair.substring(eq + 1) : "";
            try {
                map.put(URLDecoder.decode(k, "UTF-8"), URLDecoder.decode(v, "UTF-8"));
            } catch (Exception ignored) {
                map.put(k, v);
            }
        }
        return map;
    }

    private static long parseLong(String s) {
        try {
            return Long.parseLong(s.trim());
        } catch (Exception e) {
            return 0;
        }
    }

    private static double parseDouble(String s, double dflt) {
        if (s == null) {
            return dflt;
        }
        try {
            return Double.parseDouble(s.trim());
        } catch (Exception e) {
            return dflt;
        }
    }

    private static String trimSlash(String s) {
        return s.endsWith("/") ? s.substring(0, s.length() - 1) : s;
    }

    private static String escapeJson(String s) {
        return s == null ? "" : s.replace("\\", "\\\\").replace("\"", "\\\"");
    }

    /**
     * æœ¬æœºçš„å±€åŸŸç½‘ IPv4ï¼Œéš /ping ä¸€èµ·æŠ¥ç»™æœåŠ¡å™¨ï¼ˆæœåŠ¡å™¨æ®æ­¤æŠŠåœ°å€æ˜¾ç¤º/è®°å½•ä¸‹æ¥ï¼‰ã€‚
     * ä¼˜å…ˆçœŸå®žç½‘å¡ï¼Œé¿å¼€å›žçŽ¯ã€169.254 å’Œ VPN è™šæ‹Ÿç½‘å¡ï¼›å–ä¸åˆ°å°±è¿”å›žç©ºä¸²ã€‚
     */
    static String localIpv4() {
        try {
            String fallback = null;
            java.util.Enumeration<java.net.NetworkInterface> nics =
                    java.net.NetworkInterface.getNetworkInterfaces();
            while (nics != null && nics.hasMoreElements()) {
                java.net.NetworkInterface nic = nics.nextElement();
                if (!nic.isUp() || nic.isLoopback()) {
                    continue;
                }
                String name = nic.getName() == null ? "" : nic.getName().toLowerCase();
                java.util.Enumeration<java.net.InetAddress> addrs = nic.getInetAddresses();
                while (addrs.hasMoreElements()) {
                    java.net.InetAddress a = addrs.nextElement();
                    if (!(a instanceof java.net.Inet4Address) || a.isLoopbackAddress()) {
                        continue;
                    }
                    String ip = a.getHostAddress();
                    if (ip.startsWith("169.254.")) {
                        continue;
                    }
                    if (name.startsWith("wlan") || name.startsWith("eth")) {
                        return ip;
                    }
                    if (fallback == null) {
                        fallback = ip;
                    }
                }
            }
            return fallback == null ? "" : fallback;
        } catch (Exception e) {
            return "";
        }
    }

    static String encodePath(String p) {        String[] parts = p.split("/");
        StringBuilder sb = new StringBuilder();
        for (int i = 0; i < parts.length; i++) {
            if (i > 0) {
                sb.append('/');
            }
            try {
                sb.append(URLEncoder.encode(parts[i], "UTF-8").replace("+", "%20"));
            } catch (Exception e) {
                sb.append(parts[i]);
            }
        }
        return sb.toString();
    }
}
