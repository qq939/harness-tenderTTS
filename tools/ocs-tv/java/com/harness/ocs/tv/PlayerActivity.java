package com.harness.ocs.tv;

import android.app.Activity;
import android.media.MediaPlayer;
import android.net.Uri;
import android.os.Build;
import android.os.Bundle;
import android.view.KeyEvent;
import android.view.View;
import android.widget.MediaController;
import android.widget.Toast;
import android.widget.VideoView;

/**
 * 原生播放器：电视上的视频一律走这里，不经过 WebView，避免渲染进程被解码搞崩。
 * 遥控器：OK / 播放暂停键 = 播放暂停（会带出进度条），返回 = 退出。
 */
public class PlayerActivity extends Activity {

    private VideoView vv;
    private String name;
    private String origUrl;
    private String curUrl;
    private String base;
    private final java.util.List<String> seqNames = new java.util.ArrayList<>();
    private int seqIndex = -1;
    private long seq;
    private boolean triedAlt;
    private android.widget.FrameLayout root;
    private android.widget.TextView subView;
    private final java.util.List<long[]> cueTimes = new java.util.ArrayList<>();
    private final java.util.List<String> cueTexts = new java.util.ArrayList<>();
    private final android.os.Handler uiTick = new android.os.Handler(android.os.Looper.getMainLooper());
    /** 是否已经拿到第一帧（用于「12 秒还没播就换协议」的兜底）。 */
    private boolean prepared;
    /** 播放器是否已 prepared：这之前的 ctl 只缓存、不 seek，避免 prepare 阶段反复缓冲。 */
    private volatile boolean playerReady;
    /** 待应用的同步指令：只保留最后一条，覆盖不排队。 */
    private volatile boolean hasPending;
    private volatile double pendingPos = -1;
    private volatile boolean pendingPaused;
    private volatile float pendingRate;
    /** 已应用 seek 的次数：/state 用来证明切换期间没有反复 seek。 */
    private volatile int seekCount;
    /** ctl 统计：收到 / ready 前暂存 / 旧 seq-epoch 丢弃，/state 直接可查。 */
    private volatile int ctlCount;
    private volatile int ctlBufferedCount;
    private volatile int ctlIgnoredCount;
    private volatile double lastCtlPos = -1;
    /** ready 后只回一次 ack：服务端收到它才 flush 切换中暂存的 ctl。 */
    private volatile boolean acked;
    /** 本播放器对应的服务端启动 epoch；旧 epoch 的 ctl 一律忽略。 */
    private String playerEpoch = "";
    /** 已经在电视上生效的倍速（VideoView 没有 getter，自己记）。 */
    private float appliedRate = 1f;

    /** 正在播的播放器实例：服务器的 /stop 指令要能一把关掉全部（可能叠了几个）。 */
    private static final java.util.Set<PlayerActivity> LIVE =
            java.util.Collections.newSetFromMap(new java.util.WeakHashMap<PlayerActivity, Boolean>());

    /** 当前的播放器（投屏是「手机当遥控器」，同步指令发给它）。 */
    private static volatile PlayerActivity CURRENT;

    /**
     * 跟随手机：位置、播放/暂停、倍速。
     * 位置差得不多就不 seek（避免每 500ms 抖一下），倍速不支持就保持原样。
     */
    /** 让画面保持原始宽高比：按视频比例算一个居中的显示区域，其余留黑。 */
    private void fitVideo(MediaPlayer mp) {
        try {
            int vw = mp.getVideoWidth();
            int vh = mp.getVideoHeight();
            if (vw <= 0 || vh <= 0) return;
            android.util.DisplayMetrics dm = getResources().getDisplayMetrics();
            int sw = dm.widthPixels;
            int sh = dm.heightPixels;
            float videoRatio = (float) vw / (float) vh;
            float screenRatio = (float) sw / (float) sh;
            int w = sw, h = sh;
            if (videoRatio > screenRatio) {
                h = Math.round(sw / videoRatio);
            } else {
                w = Math.round(sh * videoRatio);
            }
            android.widget.FrameLayout.LayoutParams lp =
                    (android.widget.FrameLayout.LayoutParams) vv.getLayoutParams();
            lp.width = w;
            lp.height = h;
            lp.gravity = android.view.Gravity.CENTER;
            vv.setLayoutParams(lp);
        } catch (Exception ignored) {
        }
    }

    static void remote(final double posSec, final boolean paused, final float rate) {
        remote(posSec, paused, rate, 0, "");
    }

    /** 带 seq/epoch 的同步指令：旧视频、旧 epoch 的 ctl 直接丢弃，不能回跳。 */
    static void remote(final double posSec, final boolean paused, final float rate,
                       final long ctlSeq, final String ctlEpoch) {
        final PlayerActivity a = CURRENT;
        if (a == null) {
            return;
        }
        a.runOnUiThread(new Runnable() {
            @Override
            public void run() {
                a.onRemote(posSec, paused, rate, ctlSeq, ctlEpoch);
            }
        });
    }

    /**
     * ctl 的唯一入口。playerReady 之前只记最后一条 pending：
     * prepare/首帧前 seek 会让 VideoView 反复缓冲，而且这个 seek 也会被起播覆盖。
     */
    private void onRemote(double posSec, boolean paused, float rate, long ctlSeq, String ctlEpoch) {
        if (isFinishing() || isDestroyed()) {
            return;
        }
        ctlCount++;
        lastCtlPos = posSec;
        String e = ctlEpoch == null ? "" : ctlEpoch.trim();
        if (!e.isEmpty() && playerEpoch != null && !playerEpoch.isEmpty() && !e.equals(playerEpoch)) {
            ctlIgnoredCount++;
            android.util.Log.i("ocs-tv", "忽略旧 epoch 的 ctl=" + e + "（本播放器 " + playerEpoch + "）");
            return;
        }
        if (ctlSeq > 0 && seq > 0 && ctlSeq < seq) {
            ctlIgnoredCount++;
            android.util.Log.i("ocs-tv", "忽略旧 seq 的 ctl=" + ctlSeq + "（本播放器 seq=" + seq + "）");
            return;
        }
        if (!playerReady) {
            ctlBufferedCount++;
            // 只保留最后一条：切换过程中的中间位置没有意义，排队只会补做一串 seek
            hasPending = true;
            pendingPos = posSec;
            pendingPaused = paused;
            pendingRate = rate;
            android.util.Log.i("ocs-tv", "ctl before ready: 暂存 pos=" + posSec
                    + " paused=" + paused + " rate=" + rate + "（不 seek）");
            return;
        }
        applyRemote(posSec, paused, rate);
    }

    private void applyRemote(double posSec, boolean paused, float rate) {
        if (vv == null) {
            return;
        }
        try {
            if (posSec >= 0 && Math.abs(vv.getCurrentPosition() - posSec * 1000.0) > 1500) {
                vv.seekTo((int) (posSec * 1000.0));
                seekCount++;
                android.util.Log.i("ocs-tv", "seek #" + seekCount + " → " + posSec + "s");
            }
            if (rate > 0) {
                applyRate(rate);
            }
            if (paused && vv.isPlaying()) {
                vv.pause();
            } else if (!paused && !vv.isPlaying()) {
                vv.start();
            }
        } catch (Exception ignored) {
            // 设备不支持倍速 / 还没准备好：下一次同步再试，不打断播放
        }
    }

    /**
     * 倍速：VideoView 自己没提供 setSpeed，只能拿它内部的 MediaPlayer 调 setPlaybackParams。
     * 拿不到（系统把私有字段藏了）就不改倍速——位置和暂停仍然会同步。
     */
    private void applyRate(float rate) {
        if (Math.abs(appliedRate - rate) < 0.05f || Build.VERSION.SDK_INT < 23) {
            return;
        }
        try {
            java.lang.reflect.Field f = VideoView.class.getDeclaredField("mMediaPlayer");
            f.setAccessible(true);
            MediaPlayer mp = (MediaPlayer) f.get(vv);
            if (mp == null) {
                return;
            }
            android.media.PlaybackParams params = new android.media.PlaybackParams();
            params.setSpeed(rate);
            mp.setPlaybackParams(params);
            appliedRate = rate;
        } catch (Throwable t) {
            android.util.Log.w("ocs-tv", "这台设备不支持倍速投屏: " + t);
        }
    }

    /**
     * ready 后只应用一次最后一条 pending，然后回 ack。
     * 顺序不能反：服务端收到 ack 才 flush 切换中暂存的最后位置，
     * 先 apply 再 ack 才能保证 flush 下来的位置是最终位置、不会被旧 pending 覆盖。
     */
    private void applyPendingThenAck() {
        if (hasPending) {
            double p = pendingPos;
            boolean pa = pendingPaused;
            float r = pendingRate;
            hasPending = false;
            pendingPos = -1;
            pendingPaused = false;
            pendingRate = 0;
            android.util.Log.i("ocs-tv", "ready: 应用最后一条 pending pos=" + p
                    + " paused=" + pa + " rate=" + r + "（只应用一次）");
            applyRemote(p, pa, r);
        }
        if (!acked) {
            acked = true;
            android.util.Log.i("ocs-tv", "ready: ack seq=" + seq);
            ackCast(base, seq);
        }
    }

    /** 调试端点 /state 用：这台电视现在播到哪、是不是暂停、倍速多少。 */
    static String stateJson() {
        PlayerActivity a = CURRENT;
        if (a == null || a.vv == null) {
            return "{\"playing\":false}";
        }
        int pos = 0;
        boolean paused = true;
        float rate = a.appliedRate;
        try {
            pos = a.vv.getCurrentPosition();
            paused = !a.vv.isPlaying();
        } catch (Exception ignored) {
            // 播放器还没准备好：按默认值返回
        }
        return "{\"playing\":true,\"pos\":" + (pos / 1000.0) + ",\"paused\":" + paused
                + ",\"rate\":" + rate + ",\"name\":\"" + (a.name == null ? "" : a.name.replace("\"", "'")) + "\""
                + ",\"ready\":" + a.playerReady + ",\"pending\":" + a.hasPending
                + ",\"pendingPos\":" + a.pendingPos + ",\"seeks\":" + a.seekCount
                + ",\"ctls\":" + a.ctlCount + ",\"buffered\":" + a.ctlBufferedCount
                + ",\"ignored\":" + a.ctlIgnoredCount + ",\"lastCtlPos\":" + a.lastCtlPos
                + ",\"acked\":" + a.acked + "}";
    }

    /** 停止投屏：把当前所有播放器关掉；没在播就是空操作。 */
    static void finishAll() {        for (PlayerActivity a : new java.util.ArrayList<>(LIVE)) {
            try {
                a.finish();
            } catch (Exception ignored) {
                // 实例已经销毁，忽略
            }
        }
    }

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        LIVE.add(this);
        CURRENT = this;
        getWindow().getDecorView().setSystemUiVisibility(
                View.SYSTEM_UI_FLAG_FULLSCREEN | View.SYSTEM_UI_FLAG_HIDE_NAVIGATION
                        | View.SYSTEM_UI_FLAG_IMMERSIVE_STICKY | View.SYSTEM_UI_FLAG_LAYOUT_STABLE);

        String url = getIntent().getStringExtra("url");
        name = getIntent().getStringExtra("name");
        base = getIntent().getStringExtra("base");
        seq = getIntent().getLongExtra("seq", 0);
        String epochExtra = getIntent().getStringExtra("epoch");
        playerEpoch = epochExtra == null ? "" : epochExtra.trim();
        if (url == null) {
            finish();
            return;
        }
        origUrl = url;
        curUrl = normalize(url);
        if (base == null || base.isEmpty()) {
            int cut = curUrl.indexOf("/obs/");
            if (cut > 0) base = curUrl.substring(0, cut);
        }
        loadSeq();

        // 字幕层：VideoView 上面盖一个 TextView，自己按 WebVTT 时间轴刷。
        // 不用 MediaPlayer 的 timed text，是因为它要绑 SubtitleController，电视上样式也调不动。
        root = new android.widget.FrameLayout(this);
        root.setBackgroundColor(android.graphics.Color.BLACK);
        vv = new VideoView(this);
        root.addView(vv, new android.widget.FrameLayout.LayoutParams(
                android.view.ViewGroup.LayoutParams.MATCH_PARENT,
                android.view.ViewGroup.LayoutParams.MATCH_PARENT));
        subView = new android.widget.TextView(this);
        subView.setTextColor(android.graphics.Color.WHITE);
        subView.setTextSize(android.util.TypedValue.COMPLEX_UNIT_SP, 26);
        subView.setGravity(android.view.Gravity.CENTER);
        subView.setShadowLayer(4f, 0f, 2f, android.graphics.Color.BLACK);
        subView.setPadding(24, 8, 24, 8);
        android.widget.FrameLayout.LayoutParams subLp = new android.widget.FrameLayout.LayoutParams(
                android.view.ViewGroup.LayoutParams.MATCH_PARENT,
                android.view.ViewGroup.LayoutParams.WRAP_CONTENT);
        subLp.gravity = android.view.Gravity.BOTTOM;
        subLp.bottomMargin = 90;      // 别压住进度条
        root.addView(subView, subLp);
        setContentView(root);

        MediaController mc = new MediaController(this);
        mc.setAnchorView(vv);
        vv.setMediaController(mc);

        vv.setOnPreparedListener((MediaPlayer mp) -> {
            // 切换过程中旧播放器可能刚 prepared 就被 finish：它不能再回 ack / seek
            if (isFinishing()) {
                return;
            }
            prepared = true;
            playerReady = true;
            mp.setLooping(false);
            fitVideo(mp);              // 按视频实际比例留黑边，别把 4:3 拉成 16:9
            vv.start();
            toast("正在播放：" + (name == null ? "" : name));
            // 真正拿到第一帧才开始回执：先应用一次最后位置，再 ack；
            // 网页据此显示「已投屏」，播不起来的不会误报成功
            applyPendingThenAck();
            loadSubtitles();          // 准备好了再去拉字幕（同一台服务器，/api/subs?name=）
        });
        vv.setOnErrorListener((mp, what, extra) -> {
            // 域名站点常把 http 301 到 https；MediaPlayer 不一定跟随，这里换一次协议再试
            if (!triedAlt) {
                triedAlt = true;
                String alt = switchScheme(curUrl);
                if (!alt.equals(curUrl)) {
                    toast("换个协议重试…");
                    curUrl = alt;
                    vv.setVideoURI(Uri.parse(alt));
                    return true;
                }
            }
            toast("这台设备播不了这个格式（" + what + "/" + extra + "）");
            finish();
            return true;
        });
        vv.setOnCompletionListener(mp -> toast("播放结束"));
        vv.setVideoURI(Uri.parse(curUrl));
        vv.requestFocus();
        // 卡死兜底：https 打到只讲 http 的端口时不会报错，只会一直连不上。
        // 12 秒还没拿到第一帧就换一次协议，别让电视停在黑屏 0:00。
        new android.os.Handler(android.os.Looper.getMainLooper()).postDelayed(() -> {
            if (prepared || triedAlt) {
                return;
            }
            String alt = switchScheme(curUrl);
            if (!alt.equals(curUrl)) {
                triedAlt = true;
                toast("还没播起来，换个协议重试…");
                curUrl = alt;
                vv.setVideoURI(Uri.parse(alt));
            }
        }, 12000);
    }

    // ---------------------------------------------------------------- 字幕
    /** 拉字幕：先问 /api/subs?name= 有没有，有就拿 WebVTT 解析成 cue，起一个 300ms 的刷新器。 */
    private void loadSubtitles() {
        if (name == null || name.isEmpty() || base == null || base.isEmpty()) {
            return;
        }
        final String baseUrl = trimSlash(base);
        final String fileName = name;
        new Thread(() -> {
            try {
                java.net.URL u = new java.net.URL(baseUrl + "/api/subs?name=" + java.net.URLEncoder.encode(fileName, "UTF-8"));
                java.net.HttpURLConnection c = (java.net.HttpURLConnection) u.openConnection();
                c.setConnectTimeout(5000);
                c.setReadTimeout(20000);   // 内嵌字幕轨要现场抽，慢一点也要等
                String json = readAll(c);
                c.disconnect();
                if (json == null || !json.contains("\"ok\":true")) return;
                int i = json.indexOf("\"url\":\"");
                if (i < 0) return;
                int j = json.indexOf('"', i + 7);
                if (j < 0) return;
                String vttPath = json.substring(i + 7, j);
                java.net.HttpURLConnection c2 = (java.net.HttpURLConnection) new java.net.URL(baseUrl + vttPath).openConnection();
                c2.setConnectTimeout(5000);
                c2.setReadTimeout(20000);
                String vtt = readAll(c2);
                c2.disconnect();
                if (vtt == null || vtt.isEmpty()) return;
                parseVtt(vtt);
                uiTick.post(new Runnable() {
                    @Override
                    public void run() {
                        android.util.Log.i("ocs-tv", "字幕已加载，共 " + cueTimes.size() + " 条");
                        tickSubtitle();
                    }
                });
            } catch (Exception e) {
                android.util.Log.w("ocs-tv", "拉字幕失败：" + e);
            }
        }).start();
    }

    private static String readAll(java.net.HttpURLConnection c) {
        try {
            java.io.InputStream in = c.getInputStream();
            java.io.ByteArrayOutputStream bos = new java.io.ByteArrayOutputStream();
            byte[] buf = new byte[8192];
            int n;
            while ((n = in.read(buf)) > 0) bos.write(buf, 0, n);
            in.close();
            return new String(bos.toByteArray(), "UTF-8");
        } catch (Exception e) {
            return null;
        }
    }

    /** 极简 WebVTT 解析：只认 "时间 --> 时间" 加后面的文本行。 */
    private void parseVtt(String vtt) {
        String[] lines = vtt.replace("\r", "").split("\n");
        long start = -1, end = -1;
        StringBuilder text = new StringBuilder();
        for (String raw : lines) {
            String line = raw.trim();
            if (line.contains("-->")) {
                if (start >= 0 && text.length() > 0) {
                    cueTimes.add(new long[]{start, end});
                    cueTexts.add(text.toString().trim());
                }
                String[] parts = line.split("-->");
                start = parseTs(parts[0].trim());
                String right = parts[1].trim().split(" ")[0];
                end = parseTs(right);
                text.setLength(0);
            } else if (!line.isEmpty() && start >= 0) {
                if (text.length() > 0) text.append('\n');
                text.append(line.replaceAll("<[^>]+>", ""));   // 去掉 <i> 这类标签
            }
        }
        if (start >= 0 && text.length() > 0) {
            cueTimes.add(new long[]{start, end});
            cueTexts.add(text.toString().trim());
        }
    }

    private static long parseTs(String ts) {
        try {
            String[] hms = ts.split(":");
            double sec;
            if (hms.length == 3) {
                sec = Integer.parseInt(hms[0]) * 3600 + Integer.parseInt(hms[1]) * 60 + Double.parseDouble(hms[2].replace(",", "."));
            } else if (hms.length == 2) {
                sec = Integer.parseInt(hms[0]) * 60 + Double.parseDouble(hms[1].replace(",", "."));
            } else {
                sec = Double.parseDouble(ts.replace(",", "."));
            }
            return (long) (sec * 1000);
        } catch (Exception e) {
            return 0;
        }
    }

    private void tickSubtitle() {
        if (subView == null || isFinishing()) return;
        try {
            long pos = vv == null ? 0 : vv.getCurrentPosition();
            String show = "";
            for (int i = 0; i < cueTimes.size(); i++) {
                long[] r = cueTimes.get(i);
                if (pos >= r[0] && pos <= r[1]) { show = cueTexts.get(i); break; }
            }
            if (!show.equals(subView.getText().toString())) {
                subView.setText(show);
            }
        } catch (Exception ignored) {
            // 播放器销毁过程中取位置会抛，忽略这一拍
        }
        uiTick.postDelayed(this::tickSubtitle, 300);
    }

    private static String trimSlash(String s) {
        return s != null && s.endsWith("/") ? s.substring(0, s.length() - 1) : s;
    }

    /** 通知 OCS「投屏指令已经真的播起来了」，网页看到回执才显示「已投屏」。
     *  先回 source_base（202/201 本机状态），失败再回退公网 OCS：
     *  201 没有公网、TV 也不一定路由到 0 段，只发 source_base 会一直“等待电视”。 */
    private void ackCast(final String baseUrl, final long castSeq) {
        if (baseUrl == null || baseUrl.isEmpty() || castSeq <= 0) {
            return;
        }
        final String primary = trimSlash(baseUrl) + "/api/cast/ack";
        final String fallback = trimSlash(Announcer.PUBLIC_OCS_BASE) + "/api/cast/ack";
        final String body = "{\"seq\":" + castSeq + "}";
        TvHttpServer.sendAck(castSeq);
        new Thread(new Runnable() {
            @Override
            public void run() {
                if (postAck(primary, body)) {
                    return;
                }
                if (!primary.equals(fallback)) {
                    postAck(fallback, body);
                }
            }
        }).start();
    }

    private boolean postAck(final String endpoint, final String body) {
        java.net.HttpURLConnection conn = null;
        try {
            conn = (java.net.HttpURLConnection) new java.net.URL(endpoint).openConnection();
            conn.setRequestMethod("POST");
            conn.setConnectTimeout(3000);
            conn.setReadTimeout(3000);
            conn.setDoOutput(true);
            conn.setRequestProperty("Content-Type", "application/json");
            conn.getOutputStream().write(body.getBytes("UTF-8"));
            int code = conn.getResponseCode();
            return code >= 200 && code < 300;
        } catch (Exception ignored) {
            return false;
        } finally {
            if (conn != null) {
                conn.disconnect();
            }
        }
    }

    /** 非 IP/localhost 的 http 地址升级成 https（这些站点都会 301 到 https）；
     *  但显式写了非 80 端口的（比如 dimond.top:19086）说明它是直接讲 http 的，别乱升级。 */
    private String normalize(String u) {
        try {
            java.net.URL p = new java.net.URL(u);
            String host = p.getHost();
            int port = p.getPort();
            boolean nonStandardPort = port != -1 && port != 80;
            if ("http".equals(p.getProtocol()) && host != null && !nonStandardPort
                    && !host.matches("\\d{1,3}(\\.\\d{1,3}){3}") && !"localhost".equals(host)) {
                return "https://" + u.substring("http://".length());
            }
        } catch (Exception ignored) {
        }
        return u;
    }

    /** 拉一次首页，按网页上的文件顺序建序列，用来支持「上下切换上一个/下一个」。 */
    private void loadSeq() {
        if (base == null) return;
        new Thread(() -> {
            final java.util.List<String> got = new java.util.ArrayList<>();
            java.net.HttpURLConnection c = null;
            try {
                c = (java.net.HttpURLConnection) new java.net.URL(base.replaceAll("/+$", "") + "/").openConnection();
                c.setConnectTimeout(10000);
                c.setReadTimeout(20000);
                c.setInstanceFollowRedirects(true);
                StringBuilder sb = new StringBuilder();
                try (java.io.InputStream in = c.getInputStream();
                     java.io.BufferedReader r = new java.io.BufferedReader(new java.io.InputStreamReader(in, "UTF-8"))) {
                    String line;
                    while ((line = r.readLine()) != null) sb.append(line);
                }
                java.util.regex.Matcher m = java.util.regex.Pattern
                        .compile("/preview/([^\"'<>\\s]+)").matcher(sb.toString());
                while (m.find()) {
                    String n = java.net.URLDecoder.decode(m.group(1), "UTF-8");
                    if (!n.isEmpty() && !got.contains(n)) got.add(n);
                }
            } catch (Exception ignored) {
            } finally {
                if (c != null) c.disconnect();
            }
            runOnUiThread(() -> {
                seqNames.clear();
                seqNames.addAll(got);
                seqIndex = name == null ? -1 : seqNames.indexOf(name);
            });
        }).start();
    }

    /** 上一个/下一个文件：重新起一个播放器，当前这个关掉。 */
    private void stepFile(int delta) {
        if (seqNames.isEmpty() || seqIndex < 0 || base == null) {
            toast("没有可切换的文件");
            return;
        }
        seqIndex = (seqIndex + delta + seqNames.size()) % seqNames.size();
        String next = seqNames.get(seqIndex);
        String enc = android.net.Uri.encode(next);
        android.content.Intent it = new android.content.Intent(this, PlayerActivity.class);
        it.putExtra("url", base.replaceAll("/+$", "") + "/obs/" + enc);
        it.putExtra("name", next);
        it.putExtra("base", base);
        startActivity(it);
        finish();
    }

    private String switchScheme(String u) {
        if (u.startsWith("https://")) return "http://" + u.substring(8);
        if (u.startsWith("http://")) return "https://" + u.substring(7);
        return u;
    }

    @Override
    public boolean onKeyDown(int keyCode, KeyEvent event) {
        switch (keyCode) {
            case KeyEvent.KEYCODE_DPAD_CENTER:
            case KeyEvent.KEYCODE_ENTER:
            case KeyEvent.KEYCODE_MEDIA_PLAY_PAUSE:
                toggle();
                return true;
            case KeyEvent.KEYCODE_BACK:
                finish();
                return true;
            case KeyEvent.KEYCODE_DPAD_LEFT:
                if (vv != null) vv.seekTo(Math.max(0, vv.getCurrentPosition() - 10000));
                return true;
            case KeyEvent.KEYCODE_DPAD_RIGHT:
                if (vv != null) vv.seekTo(vv.getCurrentPosition() + 10000);
                return true;
            case KeyEvent.KEYCODE_DPAD_UP:
                stepFile(-1);
                return true;
            case KeyEvent.KEYCODE_DPAD_DOWN:
                stepFile(1);
                return true;
            default:
                return super.onKeyDown(keyCode, event);
        }
    }

    /**
     * 左右/上下在这里最先拦截：VideoView + MediaController 会在 onKeyDown 之前
     * 把方向键吃掉（表现为"左右键没反应"），必须在 dispatch 阶段处理。
     */
    @Override
    public boolean dispatchKeyEvent(KeyEvent e) {
        if (e.getAction() == KeyEvent.ACTION_DOWN) {
            switch (e.getKeyCode()) {
                case KeyEvent.KEYCODE_DPAD_LEFT:
                    seekBy(-10000);
                    return true;
                case KeyEvent.KEYCODE_DPAD_RIGHT:
                    seekBy(10000);
                    return true;
                case KeyEvent.KEYCODE_DPAD_UP:
                    stepFile(-1);
                    return true;
                case KeyEvent.KEYCODE_DPAD_DOWN:
                    stepFile(1);
                    return true;
                default:
                    break;
            }
        }
        return super.dispatchKeyEvent(e);
    }

    private void seekBy(int deltaMs) {
        if (vv == null) return;
        int dur = vv.getDuration();
        int target = vv.getCurrentPosition() + deltaMs;
        if (target < 0) target = 0;
        if (dur > 0 && target > dur - 500) target = Math.max(0, dur - 500);
        vv.seekTo(target);
        toast(formatTime(target) + " / " + (dur > 0 ? formatTime(dur) : "--:--"));
    }

    private String formatTime(int ms) {
        int s = Math.max(0, ms / 1000);
        return String.format("%d:%02d", s / 60, s % 60);
    }

    private void toggle() {
        if (vv == null) return;
        if (vv.isPlaying()) {
            vv.pause();
            toast("暂停");
        } else {
            vv.start();
        }
    }

    private void toast(String s) {
        Toast.makeText(this, s, Toast.LENGTH_SHORT).show();
    }

    @Override
    protected void onDestroy() {
        // 切视频/停止：这个播放器的待应用指令全部作废，旧 seq/epoch 的 ctl 不再生效
        playerReady = false;
        hasPending = false;
        pendingPos = -1;
        pendingPaused = false;
        pendingRate = 0;
        LIVE.remove(this);
        if (CURRENT == this) {
            CURRENT = null;
        }
        if (vv != null) {
            try {
                vv.stopPlayback();
            } catch (Exception ignored) {
            }
        }
        super.onDestroy();
    }
}
