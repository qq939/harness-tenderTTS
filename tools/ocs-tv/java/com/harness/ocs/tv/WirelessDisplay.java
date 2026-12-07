package com.harness.ocs.tv;

import android.content.ComponentName;
import android.content.Context;
import android.content.Intent;
import android.content.pm.PackageInfo;
import android.content.pm.PackageManager;
import android.os.Handler;
import android.os.Looper;
import android.util.Log;

import java.util.ArrayList;
import java.util.List;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.TimeUnit;

/**
 * 「无线显示」（Miracast / Wi-Fi Display 接收端）入口。
 *
 * Miracast 走 Wi-Fi Direct（P2P），不经过 IP：手机和电视必须在同一房间直连，
 * 跨网段、跨路由器一概不可能。AOSP 也没有公开的 sink（接收端）API，
 * 所以 OCS 能做的只有一件事——把电视上厂商自带的那个「投屏接收」界面打开，
 * 让用户在手机上用系统「无线显示 / 投屏」搜到这台电视。真正的连接由系统完成。
 *
 * 电视型号不同，投屏接收端的包名/Activity 也不同，而且我们拿不到电视的已安装包列表，
 * 所以这里不写死一个组件：先按包名解析「启动 Activity」（getLaunchIntentForPackage，
 * 不用猜类名），再试几个显式组件，最后试系统投屏设置页；哪一个先成功就报哪一个，
 * 全部失败就把每一次尝试的原因原样返回，方便在网页上排查。
 */
final class WirelessDisplay {

    private static final String TAG = "ocs-tv";
    private static final Handler MAIN = new Handler(Looper.getMainLooper());

    /**
     * 投屏接收端候选包名，按可能性排序。
     * com.xgimi.starmirror：XGIMI 固件里的镜像接收端（第三方固件分析项目 cleanyourtv 的 xgimi-mogo-4 清单）。
     * com.nbcast.wirelessscreen：MagiCast，老一批极米设备上的同类应用。
     * 其余为按厂商命名习惯补的候选，未在真机验证。
     */
    private static final String[] PKG_CANDIDATES = {
            "com.xgimi.starmirror",
            "com.nbcast.wirelessscreen",
            "com.xgimi.easyscreen",
            "com.xgimi.miracast",
            "com.xgimi.wirelesscast",
            "com.xgimi.screenmirror",
            "com.xgimi.cast",
            "com.hpplay.happyplay.aw",
    };

    /** 显式组件兜底：有些接收端没有 LAUNCHER 入口（只由系统/遥控器拉起）。 */
    private static final String[][] COMPONENT_CANDIDATES = {
            {"com.xgimi.starmirror", "com.xgimi.starmirror.MainActivity"},
            {"com.xgimi.starmirror", "com.xgimi.starmirror.ui.MainActivity"},
            {"com.nbcast.wirelessscreen", "com.nbcast.wirelessscreen.MainActivity"},
    };

    /** 系统投屏设置页：厂商把入口并进设置时，这里能直接落到「无线显示」列表。 */
    private static final String[] ACTION_CANDIDATES = {
            "android.settings.CAST_SETTINGS",
            "android.settings.WIFI_DISPLAY_SETTINGS",
    };

    private WirelessDisplay() {
    }

    /** 打开电视的投屏接收界面，返回给 HTTP 层的 JSON（永远 200，成败都在 ok 字段里）。 */
    static String open(Context ctx) {
        PackageManager pm = ctx.getPackageManager();
        StringBuilder attempts = new StringBuilder();
        int count = 0;

        for (String pkg : PKG_CANDIDATES) {
            Intent launch = null;
            try {
                launch = pm.getLaunchIntentForPackage(pkg);
            } catch (Exception e) {
                Log.w(TAG, "解析 " + pkg + " 启动入口失败: " + e);
            }
            if (launch == null || launch.getComponent() == null) {
                count = addAttempt(attempts, count, pkg, false, "no launch activity");
                continue;
            }
            String target = launch.getComponent().flattenToShortString();
            String err = start(ctx, launch);
            count = addAttempt(attempts, count, target, err == null, err);
            if (err == null) {
                return ok(target, "launch-intent", attempts, count);
            }
        }

        for (String[] entry : COMPONENT_CANDIDATES) {
            ComponentName cn = new ComponentName(entry[0], entry[1]);
            try {
                pm.getActivityInfo(cn, 0);
            } catch (Exception e) {
                count = addAttempt(attempts, count, cn.flattenToShortString(), false, "component not found");
                continue;
            }
            Intent intent = new Intent();
            intent.setComponent(cn);
            String err = start(ctx, intent);
            count = addAttempt(attempts, count, cn.flattenToShortString(), err == null, err);
            if (err == null) {
                return ok(cn.flattenToShortString(), "component", attempts, count);
            }
        }

        for (String action : ACTION_CANDIDATES) {
            Intent intent = new Intent(action);
            if (pm.resolveActivity(intent, 0) == null) {
                count = addAttempt(attempts, count, action, false, "no activity for action");
                continue;
            }
            String err = start(ctx, intent);
            count = addAttempt(attempts, count, action, err == null, err);
            if (err == null) {
                return ok(action, "action", attempts, count);
            }
        }

        return "{\"ok\":false,\"error\":\"no wireless-display activity found\""
                + ",\"hint\":\"电视上没有找到投屏接收端的启动入口；确认 com.xgimi.starmirror 是否存在（GET /packages 可查）\""
                + ",\"attempts\":[" + attempts + "]}";
    }

    /**
     * 调试用：列出设备上可见的包和各自的启动 Activity。
     * 默认只回投屏相关的（包名/应用名命中 xgimi|mirror|cast|nbcast|hpplay），
     * ?q=xxx 自定义过滤（按 | 分隔多个关键词，写 * 表示全部）。
     */
    static String packages(Context ctx, String q) {
        PackageManager pm = ctx.getPackageManager();
        String raw = (q == null || q.trim().isEmpty()) ? "xgimi|mirror|cast|nbcast|hpplay" : q.trim();
        boolean all = "*".equals(raw);
        String[] needles = raw.toLowerCase().split("\\|");

        StringBuilder items = new StringBuilder();
        int count = 0;
        int total = 0;
        List<PackageInfo> installed;
        try {
            installed = pm.getInstalledPackages(0);
        } catch (Exception e) {
            return "{\"ok\":false,\"error\":\"getInstalledPackages failed: " + esc(String.valueOf(e)) + "\"}";
        }
        for (PackageInfo info : installed) {
            String name = info.packageName;
            String label;
            try {
                label = String.valueOf(info.applicationInfo == null ? name : pm.getApplicationLabel(info.applicationInfo));
            } catch (Exception e) {
                label = name;
            }
            if (!all) {
                String hay = (name + " " + label).toLowerCase();
                boolean hit = false;
                for (String needle : needles) {
                    if (!needle.isEmpty() && hay.contains(needle)) {
                        hit = true;
                        break;
                    }
                }
                if (!hit) {
                    continue;
                }
            }
            total++;
            if (count >= 200) {
                continue;
            }
            String launch = "";
            try {
                Intent li = pm.getLaunchIntentForPackage(name);
                if (li != null && li.getComponent() != null) {
                    launch = li.getComponent().flattenToShortString();
                }
            } catch (Exception e) {
                launch = "";
            }
            if (count > 0) {
                items.append(',');
            }
            items.append("{\"pkg\":\"").append(esc(name)).append("\",\"label\":\"").append(esc(label))
                    .append("\",\"launch\":\"").append(esc(launch)).append("\"}");
            count++;
        }
        return "{\"ok\":true,\"filter\":\"" + esc(raw) + "\",\"visible\":" + installed.size()
                + ",\"matched\":" + total + ",\"packages\":[" + items + "]}";
    }

    /** 在主线程调 startActivity；返回 null 表示已发出，否则是失败原因。 */
    private static String start(Context ctx, Intent intent) {
        final Context app = ctx.getApplicationContext();
        final Intent call = new Intent(intent);
        call.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK);
        final String[] error = new String[1];
        final CountDownLatch latch = new CountDownLatch(1);
        MAIN.post(new Runnable() {
            @Override
            public void run() {
                try {
                    app.startActivity(call);
                } catch (Throwable t) {
                    error[0] = t.getClass().getSimpleName() + ": " + (t.getMessage() == null ? "" : t.getMessage());
                } finally {
                    latch.countDown();
                }
            }
        });
        try {
            if (!latch.await(3, TimeUnit.SECONDS)) {
                return "timeout waiting for main thread";
            }
        } catch (InterruptedException ie) {
            Thread.currentThread().interrupt();
            return "interrupted";
        }
        return error[0];
    }

    private static String ok(String target, String how, StringBuilder attempts, int count) {
        return "{\"ok\":true,\"launched\":\"" + esc(target) + "\",\"how\":\"" + esc(how) + "\""
                + ",\"hint\":\"电视已打开投屏接收界面；手机请在同一房间用系统「无线显示 / 投屏」搜索这台电视\""
                + ",\"attempts\":[" + attempts + "]}";
    }

    private static int addAttempt(StringBuilder sb, int count, String target, boolean ok, String error) {
        if (count > 0) {
            sb.append(',');
        }
        sb.append("{\"target\":\"").append(esc(target)).append("\",\"ok\":").append(ok)
                .append(",\"error\":\"").append(esc(error == null ? "" : error)).append("\"}");
        return count + 1;
    }

    private static String esc(String s) {
        if (s == null) {
            return "";
        }
        StringBuilder sb = new StringBuilder(s.length() + 8);
        for (int i = 0; i < s.length(); i++) {
            char c = s.charAt(i);
            switch (c) {
                case '"':
                    sb.append("\\\"");
                    break;
                case '\\':
                    sb.append("\\\\");
                    break;
                case '\n':
                    sb.append("\\n");
                    break;
                case '\r':
                    sb.append("\\r");
                    break;
                case '\t':
                    sb.append("\\t");
                    break;
                default:
                    if (c < 0x20) {
                        sb.append(String.format("\\u%04x", (int) c));
                    } else {
                        sb.append(c);
                    }
            }
        }
        return sb.toString();
    }
}
