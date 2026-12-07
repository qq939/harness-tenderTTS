package com.harness.ocs.tv;

import android.content.Context;
import android.os.Build;
import android.util.Log;

import java.io.OutputStream;
import java.net.HttpURLConnection;
import java.net.URL;

/**
 * 电视主动向 OCS 公网固定地址报到：启动立即一次，之后每 5 分钟一次。
 *
 * 不读 TV 保存的 base，也不回退旧地址：公网失败只记一条日志，等下一拍重试。
 * 全部在后台线程里做，不阻塞 UI。
 */
final class Announcer {

    private static final String TAG = "ocs-tv";
    /** 所有 OCS 服务端都从这里拉电视地址，电视只管往这里报。 */
    static final String PUBLIC_OCS_BASE = "https://ocs.dimond.top";
    static final String PUBLIC_ANNOUNCE_URL = PUBLIC_OCS_BASE + "/api/tv/announce";
    private static final long INTERVAL_MS = 5 * 60 * 1000L;
    /** 失败重试间隔：电视刚开机时 Wi-Fi 往往还没连上，5 分钟后再报就太晚了。 */
    private static final long RETRY_MS = 15 * 1000L;
    private static volatile boolean started = false;
    private static volatile long lastOkAt = 0;

    private Announcer() {
    }

    static synchronized void start(Context ctx) {
        if (started) {
            return;
        }
        started = true;
        Thread t = new Thread(new Runnable() {
            @Override
            public void run() {
                while (true) {
                    boolean ok = report();
                    try {
                        Thread.sleep(ok ? INTERVAL_MS : RETRY_MS);
                    } catch (InterruptedException e) {
                        return;
                    }
                }
            }
        }, "ocs-tv-announce");
        t.setDaemon(true);
        t.start();
    }

    static boolean isStarted() {
        return started;
    }

    /** 上一次成功报到的时间戳（0 = 从未成功）。 */
    static long lastOkAt() {
        return lastOkAt;
    }

    /** 立即补报一次（网络恢复/看门狗用），不阻塞调用方。 */
    static void reportNow() {
        new Thread(new Runnable() {
            @Override
            public void run() {
                report();
            }
        }, "ocs-tv-announce-now").start();
    }

    private static boolean report() {
        final String ip = TvHttpServer.localIpv4();
        if (ip == null || ip.isEmpty()) {
            Log.w(TAG, "上报跳过：没有局域网 IPv4");
            return false;
        }
        final String body = "{\"ip\":\"" + ip + "\",\"port\":" + TvHttpServer.PORT
                + ",\"name\":\"" + escapeJson(Build.MODEL) + "\""
                + ",\"ver\":\"" + escapeJson(TvHttpServer.VER) + "\"}";
        Log.i(TAG, "上报电视地址 " + ip + ":" + TvHttpServer.PORT + " → " + PUBLIC_ANNOUNCE_URL);
        boolean ok = post(PUBLIC_ANNOUNCE_URL, body);
        if (ok) {
            lastOkAt = System.currentTimeMillis();
        }
        return ok;
    }

    private static boolean post(String endpoint, String body) {
        HttpURLConnection conn = null;
        try {
            conn = (HttpURLConnection) new URL(endpoint).openConnection();
            conn.setRequestMethod("POST");
            conn.setConnectTimeout(5000);
            conn.setReadTimeout(5000);
            conn.setDoOutput(true);
            conn.setRequestProperty("Content-Type", "application/json");
            OutputStream out = conn.getOutputStream();
            out.write(body.getBytes("UTF-8"));
            out.close();
            int code = conn.getResponseCode();
            if (code < 200 || code >= 300) {
                Log.w(TAG, "上报被拒绝 " + endpoint + " -> HTTP " + code);
                return false;
            }
            return true;
        } catch (Exception e) {
            Log.d(TAG, "上报失败（15 秒后重试） " + endpoint + ": " + e);
            return false;
        } finally {
            if (conn != null) {
                conn.disconnect();
            }
        }
    }

    private static String escapeJson(String s) {
        return s == null ? "" : s.replace("\\", "\\\\").replace("\"", "\\\"");
    }
}
