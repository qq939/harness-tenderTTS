package com.harness.ocs.tv;

import android.util.Base64;
import android.util.Log;

import org.json.JSONObject;

import java.io.DataInputStream;
import java.io.OutputStream;
import java.net.InetSocketAddress;
import java.net.Socket;
import java.net.URI;
import java.util.Random;

/**
 * 电视主动连服务器的 WebSocket 客户端（最小 RFC6455 实现，不引第三方库）。
 *
 * 为什么由电视发起：电视在 8.x 的 NAT 后面，服务器连不进来；但电视向外拨号是通的。
 * 连上后服务器顺着这条已建立的连接推送投屏指令和进度，延迟是毫秒级，也不需要轮询。
 *
 * 兼容：连不上时由 CastPoller（长轮询）兜底，两条通道都可用。
 */
final class TvWsClient {

    private static final String TAG = "ocs-tv-ws";

    private static volatile boolean running;
    private static volatile Socket socket;
    private static volatile OutputStream heartbeatOut;
    private static String baseUrl;

    private TvWsClient() {
    }

    static void start(String url) {
        // 投屏通道固定公网 OCS；忽略调用方传入的本地/电视保存的旧 base
        baseUrl = Announcer.PUBLIC_OCS_BASE;
        if (running) {
            return;
        }
        running = true;
        new Thread(new Runnable() {
            @Override
            public void run() {
                while (running) {
                    try {
                        connectAndPump();
                    } catch (Exception e) {
                        Log.w(TAG, "ws 断开: " + e);
                    }
                    if (!running) {
                        break;
                    }
                    // 断了就恢复长轮询兜底，保证投屏不中断
                    if (!CastPoller.running() && baseUrl != null) {
                        CastPoller.resume(baseUrl);
                    }
                    try {
                        Thread.sleep(2000);
                    } catch (InterruptedException ignored) {
                        break;
                    }
                }
            }
        }, "tv-ws").start();
    }

    static void stop() {
        running = false;
        closeQuietly();
    }

    /** 是否已连上（在线判定用）。 */
    static boolean connected() {
        Socket s = socket;
        return s != null && s.isConnected() && !s.isClosed();
    }

    /** 看门狗用：重连线程是否还在跑。 */
    static boolean isRunning() {
        return running;
    }

    private static void connectAndPump() throws Exception {
        URI u = URI.create(baseUrl.startsWith("http") ? baseUrl : "http://" + baseUrl);
        String host = u.getHost();
        boolean tls = baseUrl.startsWith("https");
        int port = u.getPort() > 0 ? u.getPort() : (tls ? 443 : 80);
        String path = "/ws/tv";

        Socket s = tls
                ? javax.net.ssl.SSLSocketFactory.getDefault().createSocket()
                : new Socket();
        s.connect(new InetSocketAddress(host, port), 5000);
        if (tls) {
            ((javax.net.ssl.SSLSocket) s).startHandshake();
        }
        s.setSoTimeout(0);
        socket = s;

        byte[] keyBytes = new byte[16];
        new Random().nextBytes(keyBytes);
        String key = Base64.encodeToString(keyBytes, Base64.NO_WRAP);

        StringBuilder req = new StringBuilder();
        req.append("GET ").append(path).append(" HTTP/1.1\r\n");
        req.append("Host: ").append(host).append(":").append(port).append("\r\n");
        req.append("Upgrade: websocket\r\n");
        req.append("Connection: Upgrade\r\n");
        req.append("Sec-WebSocket-Key: ").append(key).append("\r\n");
        req.append("Sec-WebSocket-Version: 13\r\n");
        req.append("\r\n");

        OutputStream out = s.getOutputStream();
        out.write(req.toString().getBytes("UTF-8"));
        out.flush();

        DataInputStream in = new DataInputStream(s.getInputStream());
        String status = readLine(in);
        if (status == null || !status.contains("101")) {
            throw new java.io.IOException("握手失败: " + status);
        }
        String line;
        do {
            line = readLine(in);
        } while (line != null && !line.isEmpty());

        Log.i(TAG, "ws 已连接 " + host + ":" + port);
        // 连上后停掉长轮询，避免两条通道重复投屏；断开时再恢复
        CastPoller.stop();
        // 客户端每 4 秒发一次文本心跳。服务器不处理内容，但能穿过
        // nginx/Cloudflare/frp 的空闲连接回收，避免 WS 每几秒重连后退回长轮询。
        heartbeatOut = out;
        Thread hb = new Thread(new Runnable() {
            @Override
            public void run() {
                while (running) {
                    try {
                        Thread.sleep(4000);
                        OutputStream o = heartbeatOut;
                        if (o == null) break;
                        sendFrame(o, 0x1, "{\"type\":\"ping\"}".getBytes("UTF-8"));
                    } catch (Exception e) {
                        break;
                    }
                }
            }
        }, "tv-ws-heartbeat");
        hb.setDaemon(true);
        hb.start();

        while (running && !s.isClosed()) {
            int b0 = in.readUnsignedByte();
            boolean fin = (b0 & 0x80) != 0;
            int opcode = b0 & 0x0F;
            int b1 = in.readUnsignedByte();
            boolean masked = (b1 & 0x80) != 0;
            long len = b1 & 0x7F;
            if (len == 126) {
                len = in.readUnsignedShort();
            } else if (len == 127) {
                len = in.readLong();
            }
            byte[] mask = null;
            if (masked) {
                mask = new byte[4];
                in.readFully(mask);
            }
            byte[] payload = new byte[(int) len];
            in.readFully(payload);
            if (masked) {
                for (int i = 0; i < payload.length; i++) {
                    payload[i] ^= mask[i % 4];
                }
            }
            if (opcode == 0x8) {           // close
                break;
            }
            if (opcode == 0x9) {           // ping → pong
                sendFrame(out, 0xA, payload);
                continue;
            }
            if (opcode == 0x1) {           // text
                handle(new String(payload, "UTF-8"));
            }
            if (opcode == 0x0 && fin) {
                // 不支持分片，忽略
            }
        }
        throw new java.io.IOException("连接关闭");
    }

    private static void handle(String text) {
        try {
            JSONObject o = new JSONObject(text);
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
            } else if ("ctl".equals(type)) {
                PlayerActivity.remote(pos, paused, rate, seq, epoch);
            } else if ("stop".equals(type)) {
                // 复用 applyCast 的停止序号，避免 stop 后旧 cast 事件重播
                CastPoller.applyCast("", seq, pos, paused, rate, sourceBase, epoch);
            }
        } catch (Exception e) {
            Log.w(TAG, "解析失败: " + text, e);
        }
    }

    private static void sendFrame(OutputStream out, int opcode, byte[] payload) throws Exception {
        out.write(0x80 | opcode);
        int len = payload.length;
        if (len < 126) {
            out.write(0x80 | len);
        } else if (len < 65536) {
            out.write(0x80 | 126);
            out.write((len >> 8) & 0xFF);
            out.write(len & 0xFF);
        } else {
            out.write(0x80 | 127);
            for (int i = 7; i >= 0; i--) {
                out.write((int) ((long) len >> (8 * i)) & 0xFF);
            }
        }
        byte[] mask = new byte[4];
        new Random().nextBytes(mask);
        out.write(mask);
        byte[] masked = new byte[len];
        for (int i = 0; i < len; i++) {
            masked[i] = (byte) (payload[i] ^ mask[i % 4]);
        }
        out.write(masked);
        out.flush();
    }

    private static String readLine(DataInputStream in) throws Exception {
        StringBuilder sb = new StringBuilder();
        int c;
        while ((c = in.read()) != -1) {
            if (c == '\n') {
                break;
            }
            if (c != '\r') {
                sb.append((char) c);
            }
        }
        return sb.length() == 0 && c == -1 ? null : sb.toString();
    }

    private static void closeQuietly() {
        heartbeatOut = null;
        Socket s = socket;
        socket = null;
        if (s != null) {
            try {
                s.close();
            } catch (Exception ignored) {
            }
        }
    }
}
