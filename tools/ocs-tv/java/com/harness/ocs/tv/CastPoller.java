package com.harness.ocs.tv;

import android.content.Context;
import android.content.Intent;
import android.os.Handler;
import android.os.Looper;

import org.json.JSONObject;

import java.io.BufferedReader;
import java.io.InputStreamReader;
import java.net.HttpURLConnection;
import java.net.URL;

/**
 * 长轮询 OCS 的 /api/cast/wait：电视只挂一个请求，服务器有投屏指令/进度更新时立刻返回，
 * 没有就等 25 秒超时再挂下一次。等价于「一次握手 + 推送」，比每 3 秒问一次省一个数量级。
 *
 * 为什么不用 WebSocket：8.x 在 NAT 后面，服务器主动连不进去；长轮询由电视发起、连接一直挂着，
 * 服务器写数据时连接已建立，既能穿透 NAT 又不用自己实现 WS 协议。
 */
final class CastPoller {

    private static final long WAIT_SECONDS = 25;
    private static final Handler MAIN = new Handler(Looper.getMainLooper());

    private static volatile boolean running;
    private static long lastSeq = -1;
    private static String lastEpoch = "";
    private static String baseUrl;
    private static Context appCtx;

    private CastPoller() {
    }

    /** 开始长轮询；baseUrl 是 OCS 站点根地址（例如 http://192.168.0.201）。 */
    static void start(Context ctx, String url) {
        // 投屏通道固定公网 OCS；忽略调用方传入的本地/电视保存的旧 base
        baseUrl = Announcer.PUBLIC_OCS_BASE;
        if (running || TvWsClient.connected()) {
            // WS 已经连上时绝不再开长轮询：两条通道并行会让 wait 立即返回、
            // 每秒空转，并让同一条 ctl 被处理两次。
            return;
        }
        running = true;
        final Context app = ctx.getApplicationContext();
        appCtx = app;
        new Thread(new Runnable() {
            @Override
            public void run() {
                while (running) {
                    long t0 = System.currentTimeMillis();
                    try {
                        waitOnce(app);
                    } catch (Exception ignored) {
                        // 网络抖动下一轮重连
                    }
                    // 服务器正常会挂满 25 秒；异常立刻返回时限速，避免打爆服务端
                    long spent = System.currentTimeMillis() - t0;
                    if (running && spent < 1000) {
                        try { Thread.sleep(1200); } catch (InterruptedException ignored) { }
                    }
                }
            }
        }, "cast-wait").start();
    }

    static void stop() {
        running = false;
    }

    static boolean running() {
        return running;
    }

    /** WebSocket 断开后恢复长轮询（复用之前的 Context）。 */
    static void resume(String url) {
        baseUrl = Announcer.PUBLIC_OCS_BASE;
        if (running || appCtx == null) {
            return;
        }
        start(appCtx, url);
    }

    /** WebSocket 通道收到投屏指令时调用：逻辑与长轮询一致，复用同一套 lastSeq 去重。 */
    static void applyCast(String file, long seq, double pos, boolean paused, float rate, String sourceBase, String epoch) {
        String e = epoch == null ? "" : epoch.trim();
        if (!e.isEmpty() && !e.equals(lastEpoch)) {
            // 服务端重启后 seq 会归零；新 epoch 必须重置去重窗口。
            lastEpoch = e;
            lastSeq = -1;
        }
        if (file == null || file.isEmpty()) {
            // 停止：记录停止序号，之后迟到的旧 play（seq <= lastSeq）必须被忽略
            lastSeq = Math.max(lastSeq, seq);
            MAIN.post(new Runnable() {
                @Override
                public void run() {
                    PlayerActivity.finishAll();
                }
            });
            return;
        }
        // 单调序号：旧事件不能覆盖停止，也不能让已停止的播放重新起播
        if (seq > 0 && seq <= lastSeq) {
            if (seq == lastSeq && pos >= 0) {
                PlayerActivity.remote(pos, paused, rate, seq, e);
            }
            return;
        }
        if (seq > lastSeq) {
            lastSeq = seq;
        }
        String playBase = (sourceBase != null && !sourceBase.isEmpty()) ? sourceBase : baseUrl;
        if (appCtx != null && playBase != null && (seq <= 0 || TvHttpServer.notePlaySeq(seq, e))) {
            startPlayer(appCtx, playBase, file, seq, e);
        }
    }

    private static void waitOnce(Context app) {
        final String base = baseUrl;
        if (base == null) {
            return;
        }
        HttpURLConnection conn = null;
        try {
            URL u = new URL(trimSlash(base) + "/api/cast/wait?timeout=" + WAIT_SECONDS
                    + "&since=" + lastSeq);
            conn = (HttpURLConnection) u.openConnection();
            conn.setConnectTimeout(5000);
            conn.setReadTimeout((int) (WAIT_SECONDS * 1000 + 10000));
            conn.setRequestProperty("Cache-Control", "no-store");
            StringBuilder sb = new StringBuilder();
            BufferedReader reader = new BufferedReader(new InputStreamReader(conn.getInputStream(), "UTF-8"));
            try {
                String line;
                while ((line = reader.readLine()) != null) {
                    sb.append(line);
                }
            } finally {
                reader.close();
            }
            JSONObject obj = new JSONObject(sb.toString());
            String type = obj.optString("type", "");
            final long seq = obj.optLong("seq", 0);
            final String file = obj.isNull("file") ? "" : obj.optString("file", "");
            final String sourceBase = obj.isNull("source_base") ? "" : obj.optString("source_base", "");
            final String epoch = obj.isNull("epoch") ? "" : obj.optString("epoch", "");
            final double pos = obj.optDouble("pos", -1);
            final boolean paused = obj.optBoolean("paused", false);
            final float rate = (float) obj.optDouble("rate", 0);

            if ("cast".equals(type)) {
                if (!epoch.isEmpty() && !epoch.equals(lastEpoch)) {
                    lastEpoch = epoch;
                    lastSeq = -1;
                }
                if (file == null || file.isEmpty()) {
                    lastSeq = Math.max(lastSeq, seq);
                    MAIN.post(new Runnable() {
                        @Override
                        public void run() {
                            PlayerActivity.finishAll();
                        }
                    });
                    return;
                }
                if (seq > 0 && seq <= lastSeq) {
                    if (seq == lastSeq && pos >= 0) {
                        PlayerActivity.remote(pos, paused, rate, seq, epoch);
                    }
                    return;
                }
                if (seq > lastSeq) {
                    lastSeq = seq;
                }
                if (seq <= 0 || TvHttpServer.notePlaySeq(seq, epoch)) {
                    startPlayer(app, sourceBase.isEmpty() ? base : sourceBase, file, seq, epoch);
                }
                return;
            }
            if ("ctl".equals(type)) {
                PlayerActivity.remote(pos, paused, rate, seq, epoch);
            }
        } catch (Exception ignored) {
            // 网络抖动 / 服务器没起来时静默跳过，下一轮再连
        } finally {
            if (conn != null) {
                conn.disconnect();
            }
        }
    }

    private static void startPlayer(Context app, final String base, final String file, final long seq,
                                    final String epoch) {
        final String url = trimSlash(base) + "/obs/" + TvHttpServer.encodePath(file);
        final String name = file;
        MAIN.post(new Runnable() {
            @Override
            public void run() {
                // 推送通道和长轮询可能同时到；先关掉上一集，避免播放器叠在一起
                PlayerActivity.finishAll();
                Intent i = new Intent(app, PlayerActivity.class);
                i.putExtra("url", url);
                i.putExtra("name", name);
                i.putExtra("base", base);
                i.putExtra("seq", seq);
                i.putExtra("epoch", epoch == null ? "" : epoch);
                i.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK);
                app.startActivity(i);
            }
        });
    }

    private static String trimSlash(String s) {
        return s.endsWith("/") ? s.substring(0, s.length() - 1) : s;
    }
}
