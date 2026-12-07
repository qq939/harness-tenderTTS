package com.harness.ocs;

import android.app.Activity;
import android.app.AlertDialog;
import android.app.DownloadManager;
import android.content.ContentResolver;
import android.content.Context;
import android.content.Intent;
import android.content.SharedPreferences;
import android.database.Cursor;
import android.graphics.Color;
import android.net.Uri;
import android.os.Bundle;
import android.os.Environment;
import android.os.Handler;
import android.os.Looper;
import android.provider.OpenableColumns;
import android.text.InputType;
import android.util.TypedValue;
import android.view.Gravity;
import android.view.View;
import android.view.ViewGroup;
import android.webkit.ValueCallback;
import android.webkit.WebChromeClient;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;
import android.widget.BaseAdapter;
import android.widget.EditText;
import android.widget.FrameLayout;
import android.widget.LinearLayout;
import android.widget.ListAdapter;
import android.widget.ProgressBar;
import android.widget.TextView;
import android.widget.Toast;

import org.json.JSONObject;

import java.io.BufferedInputStream;
import java.io.BufferedReader;
import java.io.IOException;
import java.io.InputStream;
import java.io.InputStreamReader;
import java.io.OutputStream;
import java.net.HttpURLConnection;
import java.net.Inet4Address;
import java.net.InetAddress;
import java.net.NetworkInterface;
import java.net.URL;
import java.util.ArrayList;
import java.util.Enumeration;
import java.util.List;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.Future;
import java.util.concurrent.TimeUnit;

/**
 * ocs —— 一个只有 OCS 页面的壳：
 *   - 没有地址栏，启动即打开 OCS 页面（WebView，Chrome 内核）
 *   - 接收别的 App「分享」过来的文件（单个/多个），批量 PUT 到 OCS
 *   - 左上角很小的齿轮用来切服务器
 */
public class MainActivity extends Activity {

    private static final String PREFS = "ocs";
    private static final String KEY_URL = "base_url";
    private static final String DEFAULT_URL = "http://ocs.dimond.top";
    /** 启动自动选服：先向公网 /api/net 取当前内网地址，失败再用同网段兜底。 */
    private static final String OCS_PUBLIC = "https://ocs.dimond.top";
    private static final String ODS_PUBLIC = "https://ods.dimond.top";
    private static final String OCS_LAN_FALLBACK = "http://192.168.8.114:19082";
    private static final String ODS_LAN_FALLBACK = "http://192.168.8.114:19086";
    private static final String UPLOAD_TOKEN = "agent";

    /** 服务器切换列表：左列=公网地址，右列=对应内网地址（没有就留空），两列都可点 */
    private static final String[] SERVERS = {
            "https://oas.dimond.top",
            "http://obs.dimond.top",
            OCS_PUBLIC,
            ODS_PUBLIC,
            "",
    };
    private static final String[] LAN = {
            "http://192.168.0.202",
            "",
            OCS_LAN_FALLBACK,
            ODS_LAN_FALLBACK,
            "http://192.168.0.201",
    };

    private static final int REQ_FILE = 1001;

    private WebView web;
    private AlertDialog serverDialog;
    private FrameLayout root;
    private LinearLayout overlay;
    private TextView overlayText;
    private ProgressBar overlayBar;
    private ValueCallback<Uri[]> filePathCallback;

    private final Handler ui = new Handler(Looper.getMainLooper());

    // ---------------------------------------------------------------- lifecycle

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);

        root = new FrameLayout(this);
        root.setBackgroundColor(Color.WHITE);

        web = new WebView(this);
        web.setLayoutParams(new FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT));
        configureWebView(web);
        root.addView(web);

        // 左上角的小齿轮：切服务器（很淡，不挡页面）
        TextView gear = new TextView(this);
        gear.setText("⚙");
        gear.setTextSize(16);
        gear.setGravity(Gravity.CENTER);
        gear.setAlpha(0.35f);
        FrameLayout.LayoutParams gp = new FrameLayout.LayoutParams(dp(34), dp(34));
        gp.gravity = Gravity.TOP | Gravity.START;
        gp.leftMargin = dp(4);
        gp.topMargin = dp(4);
        gear.setLayoutParams(gp);
        gear.setOnClickListener(v -> showServerDialog());
        root.addView(gear);

        overlay = buildOverlay();
        root.addView(overlay);

        setContentView(root);
        autoSelectAndLoad();

        handleIntent(getIntent());
    }

    @Override
    protected void onNewIntent(Intent intent) {
        super.onNewIntent(intent);
        setIntent(intent);
        handleIntent(intent);
    }

    @Override
    public void onBackPressed() {
        if (web != null && web.canGoBack()) {
            web.goBack();
        } else {
            super.onBackPressed();
        }
    }

    @Override
    protected void onDestroy() {
        if (web != null) {
            web.destroy();
            web = null;
        }
        super.onDestroy();
    }

    // ---------------------------------------------------------------- webview

    private void configureWebView(WebView w) {
        WebSettings s = w.getSettings();
        s.setJavaScriptEnabled(true);
        s.setDomStorageEnabled(true);
        s.setDatabaseEnabled(true);
        s.setAllowFileAccess(true);
        s.setAllowContentAccess(true);
        s.setLoadWithOverviewMode(true);
        s.setUseWideViewPort(true);
        s.setBuiltInZoomControls(false);
        s.setMediaPlaybackRequiresUserGesture(false);
        s.setMixedContentMode(WebSettings.MIXED_CONTENT_ALWAYS_ALLOW);
        s.setUserAgentString(s.getUserAgentString() + " ocsApp/1.2");

        w.setWebViewClient(new WebViewClient() {
            @Override
            public boolean shouldOverrideUrlLoading(WebView view, String url) {
                return openExternalIfNeeded(url);
            }

            @Override
            public void onReceivedError(WebView view, android.webkit.WebResourceRequest req,
                                        android.webkit.WebResourceError err) {
                if (req == null || !req.isForMainFrame()) return;
                // 主文档加载失败时把错误码和地址显示出来，方便判断是网络（地址不通）还是服务端问题
                String msg = "加载失败：" + err.getErrorCode() + " " + err.getDescription()
                        + "\n" + req.getUrl();
                android.util.Log.e("OCS", msg);
                if (web != null && web.getUrl() != null) {
                    web.loadData("<html><body style='font-family:sans-serif;padding:24px'>"
                            + "<h3>打不开这个地址</h3><p>" + msg.replace("\n", "<br>") + "</p>"
                            + "<p>点右上 ⚙ 可切换其他服务器</p></body></html>",
                            "text/html; charset=utf-8", "UTF-8");
                }
            }
        });

        w.setWebChromeClient(new WebChromeClient() {
            @Override
            public boolean onShowFileChooser(WebView view, ValueCallback<Uri[]> cb,
                                             FileChooserParams params) {
                if (filePathCallback != null) {
                    filePathCallback.onReceiveValue(null);
                }
                filePathCallback = cb;
                try {
                    Intent i = new Intent(Intent.ACTION_GET_CONTENT);
                    i.addCategory(Intent.CATEGORY_OPENABLE);
                    i.setType("*/*");
                    i.putExtra(Intent.EXTRA_ALLOW_MULTIPLE, true);
                    startActivityForResult(Intent.createChooser(i, "选择文件"), REQ_FILE);
                    return true;
                } catch (Exception e) {
                    filePathCallback = null;
                    return false;
                }
            }
        });

        w.setDownloadListener((url, userAgent, contentDisposition, mimeType, contentLength) -> {
            // .apk（安卓版/TV版）走自更新：下载完直接拉起系统安装器
            if (UpdateInstaller.looksLikeApk(url)) {
                UpdateInstaller.downloadAndInstall(this, url);
                return;
            }
            try {
                DownloadManager.Request req = new DownloadManager.Request(Uri.parse(url));
                req.setNotificationVisibility(
                        DownloadManager.Request.VISIBILITY_VISIBLE_NOTIFY_COMPLETED);
                req.addRequestHeader("User-Agent", userAgent);
                String name = android.webkit.URLUtil.guessFileName(url, contentDisposition, mimeType);
                req.setDestinationInExternalPublicDir(Environment.DIRECTORY_DOWNLOADS, name);
                DownloadManager dm = (DownloadManager) getSystemService(Context.DOWNLOAD_SERVICE);
                if (dm != null) {
                    dm.enqueue(req);
                    toast("开始下载：" + name);
                    return;
                }
            } catch (Exception ignored) {
            }
            openExternalIfNeeded(url);
        });
    }

    /** 非 http(s) 交给系统（tel/mailto/intent 等），http(s) 留在 WebView 里 */
    private boolean openExternalIfNeeded(String url) {
        if (url == null) return false;
        if (url.startsWith("http://") || url.startsWith("https://")) {
            return false;
        }
        try {
            startActivity(new Intent(Intent.ACTION_VIEW, Uri.parse(url)));
        } catch (Exception ignored) {
        }
        return true;
    }

    @Override
    protected void onActivityResult(int requestCode, int resultCode, Intent data) {
        if (requestCode == REQ_FILE && filePathCallback != null) {
            Uri[] result = null;
            if (resultCode == RESULT_OK && data != null) {
                if (data.getClipData() != null) {
                    int n = data.getClipData().getItemCount();
                    result = new Uri[n];
                    for (int i = 0; i < n; i++) {
                        result[i] = data.getClipData().getItemAt(i).getUri();
                    }
                } else if (data.getData() != null) {
                    result = new Uri[]{data.getData()};
                }
            }
            filePathCallback.onReceiveValue(result);
            filePathCallback = null;
            return;
        }
        super.onActivityResult(requestCode, resultCode, data);
    }

    // ---------------------------------------------------------------- share -> upload

    private void handleIntent(Intent it) {
        List<Uri> uris = urisFromIntent(it);
        if (!uris.isEmpty()) {
            uploadAll(uris);
            return;
        }
        // 只分享了文字（链接/纯文本）：落成一个 .txt 再上传
        if (it != null && Intent.ACTION_SEND.equals(it.getAction())) {
            CharSequence text = it.getCharSequenceExtra(Intent.EXTRA_TEXT);
            if (text != null && text.length() > 0) {
                uploadText(text.toString());
            }
        }
    }

    private List<Uri> urisFromIntent(Intent it) {
        ArrayList<Uri> out = new ArrayList<>();
        if (it == null) return out;
        String action = it.getAction();
        if (Intent.ACTION_SEND.equals(action)) {
            Uri u = it.getParcelableExtra(Intent.EXTRA_STREAM);
            if (u != null) out.add(u);
        } else if (Intent.ACTION_SEND_MULTIPLE.equals(action)) {
            ArrayList<Uri> list = it.getParcelableArrayListExtra(Intent.EXTRA_STREAM);
            if (list != null) out.addAll(list);
        }
        return out;
    }

    private void uploadAll(final List<Uri> uris) {
        final String base = baseUrl();
        showOverlay("准备上传 " + uris.size() + " 个文件…", 0);
        new Thread(() -> {
            int ok = 0;
            final ArrayList<String> failed = new ArrayList<>();
            for (int i = 0; i < uris.size(); i++) {
                final int idx = i + 1;
                final int total = uris.size();
                final String name = displayName(uris.get(i));
                ui.post(() -> showOverlay("上传 " + idx + "/" + total + "：" + name, 0));
                try {
                    putFile(uris.get(i), base, idx, total, name);
                    ok++;
                } catch (Exception e) {
                    failed.add(name + "（" + e.getMessage() + "）");
                }
            }
            final int okCount = ok;
            ui.post(() -> {
                hideOverlay();
                String msg = "上传完成：" + okCount + "/" + uris.size();
                if (!failed.isEmpty()) {
                    msg += "，失败：" + android.text.TextUtils.join("；", failed);
                }
                toast(msg);
                if (web != null) web.reload();
            });
        }).start();
    }

    /** PUT 结果（含重定向信息） */
    private static final class PutResult {
        int code;
        String location;
        String body = "";
    }

    private PutResult doPut(Uri uri, String endpoint, long size, String label) throws IOException {
        HttpURLConnection conn = (HttpURLConnection) new URL(endpoint).openConnection();
        PutResult res = new PutResult();
        try {
            conn.setRequestMethod("PUT");
            conn.setDoOutput(true);
            conn.setConnectTimeout(15000);
            conn.setReadTimeout(300000);
            conn.setInstanceFollowRedirects(false);
            conn.setRequestProperty("Content-Type", guessMime(label));
            if (size > 0) {
                conn.setFixedLengthStreamingMode(size);
            } else {
                conn.setChunkedStreamingMode(64 * 1024);
            }
            try (InputStream in = new BufferedInputStream(getContentResolver().openInputStream(uri));
                 OutputStream out = conn.getOutputStream()) {
                byte[] buf = new byte[64 * 1024];
                long sent = 0;
                long nextReport = 0;
                int lastPct = -1;
                int r;
                while ((r = in.read(buf)) > 0) {
                    out.write(buf, 0, r);
                    sent += r;
                    final int pct = size > 0 ? (int) (sent * 100 / size) : -1;
                    boolean due = (pct >= 0) ? (pct != lastPct) : (sent >= nextReport);
                    if (!due) continue;
                    lastPct = pct;
                    if (pct < 0) nextReport = sent + 1024 * 1024;
                    final int shown = pct >= 0 ? pct : 0;
                    final String text = label + (pct >= 0 ? "（" + pct + "%）" : "");
                    ui.post(() -> showOverlay(text, shown));
                }
            }
            res.code = conn.getResponseCode();
            res.location = conn.getHeaderField("Location");
            if (res.code >= 400) {
                try (InputStream es = conn.getErrorStream()) {
                    if (es != null) {
                        byte[] b = new byte[512];
                        int n = es.read(b);
                        if (n > 0) res.body = new String(b, 0, n, "UTF-8");
                    }
                } catch (Exception ignored) {
                }
            }
        } finally {
            conn.disconnect();
        }
        return res;
    }

    private static boolean isRedirect(int code) {
        return code == 301 || code == 302 || code == 303 || code == 307 || code == 308;
    }

    private static String resolve(String base, String location) {
        if (location == null) return base;
        try {
            return new URL(new URL(base), location).toString();
        } catch (Exception e) {
            return location;
        }
    }

    private void putFile(Uri uri, String base, int idx, int total, String name) throws IOException {
        String endpoint = base.replaceAll("/+$", "") + "/" + Uri.encode(name)
                + "?token=" + UPLOAD_TOKEN;
        long size = sizeOf(uri);
        String label = "上传 " + idx + "/" + total + "：" + name;
        PutResult r = doPut(uri, endpoint, size, label);
        // 站点常把 http 301 到 https；PUT 不会被 HttpURLConnection 自动跟随，这里手动跟一次
        if (isRedirect(r.code) && r.location != null) {
            endpoint = resolve(endpoint, r.location);
            r = doPut(uri, endpoint, size, label);
        }
        if (r.code != 201 && r.code != 200) {
            throw new IOException("HTTP " + r.code + (r.body.isEmpty() ? "" : " " + r.body));
        }
    }

    private void uploadText(final String text) {
        final String base = baseUrl();
        showOverlay("上传文本…", 0);
        new Thread(() -> {
            String name = "share-" + System.currentTimeMillis() + ".txt";
            String endpoint = base.replaceAll("/+$", "") + "/" + Uri.encode(name)
                    + "?token=" + UPLOAD_TOKEN;
            try {
                byte[] data = text.getBytes("UTF-8");
                PutResult r = putBytes(data, endpoint, name);
                if (isRedirect(r.code) && r.location != null) {
                    r = putBytes(data, resolve(endpoint, r.location), name);
                }
                final boolean ok = (r.code == 201 || r.code == 200);
                final int code = r.code;
                ui.post(() -> {
                    hideOverlay();
                    toast(ok ? "已上传：" + name : "上传失败 HTTP " + code);
                    if (ok && web != null) web.reload();
                });
            } catch (Exception e) {
                ui.post(() -> {
                    hideOverlay();
                    toast("上传失败：" + e.getMessage());
                });
            }
        }).start();
    }

    private PutResult putBytes(byte[] data, String endpoint, String name) throws IOException {
        HttpURLConnection conn = (HttpURLConnection) new URL(endpoint).openConnection();
        PutResult res = new PutResult();
        try {
            conn.setRequestMethod("PUT");
            conn.setDoOutput(true);
            conn.setConnectTimeout(15000);
            conn.setReadTimeout(120000);
            conn.setInstanceFollowRedirects(false);
            conn.setFixedLengthStreamingMode(data.length);
            conn.setRequestProperty("Content-Type", "text/plain; charset=utf-8");
            try (OutputStream out = conn.getOutputStream()) {
                out.write(data);
            }
            res.code = conn.getResponseCode();
            res.location = conn.getHeaderField("Location");
        } finally {
            conn.disconnect();
        }
        return res;
    }

    private String displayName(Uri uri) {
        try (Cursor c = getContentResolver().query(uri, null, null, null, null)) {
            if (c != null && c.moveToFirst()) {
                int i = c.getColumnIndex(OpenableColumns.DISPLAY_NAME);
                if (i >= 0) {
                    String n = c.getString(i);
                    if (n != null && !n.isEmpty()) return n;
                }
            }
        } catch (Exception ignored) {
        }
        String last = uri.getLastPathSegment();
        return (last != null && !last.isEmpty()) ? last : ("share-" + System.currentTimeMillis());
    }

    private long sizeOf(Uri uri) {
        try (Cursor c = getContentResolver().query(uri, null, null, null, null)) {
            if (c != null && c.moveToFirst()) {
                int i = c.getColumnIndex(OpenableColumns.SIZE);
                if (i >= 0 && !c.isNull(i)) return c.getLong(i);
            }
        } catch (Exception ignored) {
        }
        return -1;
    }

    private static String guessMime(String name) {
        String n = name.toLowerCase();
        if (n.endsWith(".mp4") || n.endsWith(".m4v")) return "video/mp4";
        if (n.endsWith(".mov")) return "video/quicktime";
        if (n.endsWith(".mkv")) return "video/x-matroska";
        if (n.endsWith(".jpg") || n.endsWith(".jpeg")) return "image/jpeg";
        if (n.endsWith(".png")) return "image/png";
        if (n.endsWith(".gif")) return "image/gif";
        if (n.endsWith(".pdf")) return "application/pdf";
        if (n.endsWith(".apk")) return "application/vnd.android.package-archive";
        if (n.endsWith(".zip")) return "application/zip";
        if (n.endsWith(".txt")) return "text/plain";
        return "application/octet-stream";
    }

    // ---------------------------------------------------------------- ui bits

    private LinearLayout buildOverlay() {
        LinearLayout box = new LinearLayout(this);
        box.setOrientation(LinearLayout.VERTICAL);
        box.setBackgroundColor(0xEE222222);
        int p = dp(16);
        box.setPadding(p, p, p, p);

        TextView title = new TextView(this);
        title.setText("ocs 上传");
        title.setTextColor(Color.WHITE);
        title.setTextSize(16);
        box.addView(title);

        overlayText = new TextView(this);
        overlayText.setTextColor(0xFFDDDDDD);
        overlayText.setTextSize(13);
        overlayText.setPadding(0, dp(8), 0, dp(8));
        box.addView(overlayText);

        overlayBar = new ProgressBar(this, null, android.R.attr.progressBarStyleHorizontal);
        overlayBar.setMax(100);
        box.addView(overlayBar);

        FrameLayout.LayoutParams lp = new FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT);
        lp.gravity = Gravity.BOTTOM;
        lp.setMargins(dp(12), 0, dp(12), dp(24));
        box.setLayoutParams(lp);
        box.setVisibility(View.GONE);
        return box;
    }

    private void showOverlay(String text, int pct) {
        overlayText.setText(text);
        overlayBar.setProgress(pct);
        overlay.setVisibility(View.VISIBLE);
    }

    private void hideOverlay() {
        overlay.setVisibility(View.GONE);
    }

    private void toast(String msg) {
        Toast.makeText(this, msg, Toast.LENGTH_LONG).show();
    }

    private int dp(int v) {
        return Math.round(v * getResources().getDisplayMetrics().density);
    }

    // ---------------------------------------------------------------- server url

    /** 每次进入都自动选服：先向公网取 ODS 当前内网地址，连不上再回落公网。 */
    private void autoSelectAndLoad() {
        new Thread(() -> {
            String odsLan = fetchLanBase(ODS_PUBLIC);
            if (!odsLan.isEmpty() && !probe(odsLan + "/health", 800)) odsLan = "";
            if (odsLan.isEmpty()) odsLan = scanLanBase(19086);
            if (!odsLan.isEmpty()) LAN[3] = odsLan;
            String lan = odsLan.isEmpty() ? ODS_LAN_FALLBACK : odsLan;
            String pick = probe(lan + "/health", 1200) ? lan
                    : (probe(ODS_PUBLIC + "/health", 2500) ? ODS_PUBLIC : baseUrl());
            getSharedPreferences(PREFS, MODE_PRIVATE).edit().putString(KEY_URL, pick).apply();
            runOnUiThread(() -> { if (web != null) web.loadUrl(pick); });
        }, "pick-server").start();
    }

    /** 从公网 /api/net 读取当前内网直连地址；失败返回空串。 */
    private String fetchLanBase(String publicBase) {
        HttpURLConnection c = null;
        try {
            c = (HttpURLConnection) new URL(publicBase + "/api/net").openConnection();
            c.setConnectTimeout(2500);
            c.setReadTimeout(2500);
            c.setInstanceFollowRedirects(true);
            if (c.getResponseCode() != 200) return "";
            StringBuilder sb = new StringBuilder();
            try (BufferedReader r = new BufferedReader(
                    new InputStreamReader(c.getInputStream(), "UTF-8"))) {
                String line;
                while ((line = r.readLine()) != null) sb.append(line);
            }
            JSONObject j = new JSONObject(sb.toString());
            String base = j.optString("lan_base", "").trim();
            while (base.endsWith("/")) base = base.substring(0, base.length() - 1);
            if (base.startsWith("http://") || base.startsWith("https://")) return base;
        } catch (Exception e) {
            android.util.Log.i("OCS", "fetchLanBase " + publicBase + " failed: " + e);
        } finally {
            if (c != null) c.disconnect();
        }
        return "";
    }

    /** 当前 Wi-Fi/以太网 IPv4（优先 wlan/eth，避免 VPN/loopback）。 */
    private String localIpv4() {
        try {
            Enumeration<NetworkInterface> ifs = NetworkInterface.getNetworkInterfaces();
            String fallback = "";
            while (ifs != null && ifs.hasMoreElements()) {
                NetworkInterface ni = ifs.nextElement();
                if (!ni.isUp() || ni.isLoopback()) continue;
                String name = ni.getName() == null ? "" : ni.getName().toLowerCase();
                Enumeration<InetAddress> addrs = ni.getInetAddresses();
                while (addrs.hasMoreElements()) {
                    InetAddress a = addrs.nextElement();
                    if (!(a instanceof Inet4Address) || a.isLoopbackAddress()) continue;
                    String ip = a.getHostAddress();
                    if (name.startsWith("wlan") || name.startsWith("eth")) return ip;
                    if (fallback.isEmpty()) fallback = ip;
                }
            }
            return fallback;
        } catch (Exception e) {
            return "";
        }
    }

    /** 公网拿不到/拿到旧地址时，扫当前 /24 网段找对应端口，适配 DHCP 换 IP。 */
    private String scanLanBase(int port) {
        String local = localIpv4();
        if (local == null || local.lastIndexOf('.') < 0) return "";
        String prefix = local.substring(0, local.lastIndexOf('.') + 1);
        ExecutorService pool = Executors.newFixedThreadPool(32);
        List<Future<String>> futures = new ArrayList<>();
        try {
            for (int i = 1; i <= 254; i++) {
                final String base = "http://" + prefix + i + ":" + port;
                futures.add(pool.submit(() -> probe(base + "/health", 180) ? base : ""));
            }
            for (Future<String> f : futures) {
                try {
                    String hit = f.get(2, TimeUnit.SECONDS);
                    if (hit != null && !hit.isEmpty()) return hit;
                } catch (Exception ignored) {
                    // 继续等/看下一个；单个超时不代表全网失败
                }
            }
        } finally {
            pool.shutdownNow();
        }
        return "";
    }

    /** 打开服务列表时后台刷新 OCS/ODS 内网地址，刷新完重画一次。 */
    private void refreshServerList(Runnable done) {
        new Thread(() -> {
            String ocs = fetchLanBase(OCS_PUBLIC);
            if (!ocs.isEmpty() && !probe(ocs + "/health", 800)) ocs = "";
            if (ocs.isEmpty()) ocs = scanLanBase(19082);
            String ods = fetchLanBase(ODS_PUBLIC);
            if (!ods.isEmpty() && !probe(ods + "/health", 800)) ods = "";
            if (ods.isEmpty()) ods = scanLanBase(19086);
            if (!ocs.isEmpty()) LAN[2] = ocs;
            if (!ods.isEmpty()) LAN[3] = ods;
            runOnUiThread(() -> { if (done != null) done.run(); });
        }, "refresh-server-list").start();
    }

    private boolean probe(String url, int timeoutMs) {
        java.net.HttpURLConnection c = null;
        try {
            c = (java.net.HttpURLConnection) new java.net.URL(url).openConnection();
            c.setConnectTimeout(timeoutMs);
            c.setReadTimeout(timeoutMs);
            c.setInstanceFollowRedirects(true);
            return c.getResponseCode() == 200;
        } catch (Exception e) {
            return false;
        } finally {
            if (c != null) c.disconnect();
        }
    }

    private String baseUrl() {
        SharedPreferences sp = getSharedPreferences(PREFS, MODE_PRIVATE);
        return sp.getString(KEY_URL, DEFAULT_URL);
    }

    private void saveBaseUrl(String url) {
        getSharedPreferences(PREFS, MODE_PRIVATE).edit().putString(KEY_URL, url).apply();
        android.util.Log.i("OCS", "switch server -> " + url);
        setTitle("OCS · " + url);
        if (web != null) web.loadUrl(url);
    }

    /** 切换列表：先显示缓存，公网刷新 OCS/ODS 内网地址后重画 */
    private void showServerDialog() {
        showServerDialogNow();
        refreshServerList(() -> {
            if (serverDialog != null && serverDialog.isShowing()) {
                serverDialog.dismiss();
                showServerDialogNow();
            }
        });
    }

    private void showServerDialogNow() {
        ListAdapter adapter = new BaseAdapter() {
            @Override
            public int getCount() {
                return SERVERS.length;
            }

            @Override
            public Object getItem(int i) {
                return SERVERS[i];
            }

            @Override
            public long getItemId(int i) {
                return i;
            }

            @Override
            public View getView(int i, View convertView, ViewGroup parent) {
                LinearLayout row = new LinearLayout(MainActivity.this);
                row.setOrientation(LinearLayout.HORIZONTAL);
                row.addView(cell("公网", SERVERS[i], false));
                row.addView(cell("内网", LAN[i], true));
                return row;
            }
        };
        serverDialog = new AlertDialog.Builder(this)
                .setTitle("切换服务器（点左半边走公网，点右半边走内网）")
                .setAdapter(adapter, null)
                .setNeutralButton("手动输入…", (d, w) -> showManualInput())
                .setNegativeButton("取消", null)
                .show();
    }

    /** 一个可点击的地址块（上标签下地址）；空地址显示「—」且不可点。 */
    private View cell(String label, final String url, boolean alignRight) {
        LinearLayout box = new LinearLayout(this);
        box.setOrientation(LinearLayout.VERTICAL);
        box.setPadding(dp(12), dp(10), dp(12), dp(10));
        TypedValue out = new TypedValue();
        getTheme().resolveAttribute(android.R.attr.selectableItemBackground, out, true);
        box.setBackgroundResource(out.resourceId);

        TextView tag = new TextView(this);
        tag.setText(label);
        tag.setTextSize(11);
        tag.setTextColor(0xFF999999);
        if (alignRight) tag.setGravity(android.view.Gravity.END);

        boolean empty = url == null || url.isEmpty();
        TextView tv = new TextView(this);
        tv.setText(empty ? "—" : url);
        tv.setTextSize(13);
        tv.setTextColor(empty ? 0xFFBBBBBB : (url.equals(baseUrl()) ? 0xFF2F7CF6 : 0xFF222222));
        tv.setSingleLine(true);
        tv.setEllipsize(android.text.TextUtils.TruncateAt.MIDDLE);
        if (alignRight) tv.setGravity(android.view.Gravity.END);

        box.addView(tag);
        box.addView(tv);
        box.setLayoutParams(new LinearLayout.LayoutParams(0,
                LinearLayout.LayoutParams.WRAP_CONTENT, 1f));
        if (!empty) box.setOnClickListener(v -> {
            saveBaseUrl(url);
            if (serverDialog != null) serverDialog.dismiss();
        });
        return box;
    }

    private void showManualInput() {
        EditText et = new EditText(this);
        et.setInputType(InputType.TYPE_TEXT_VARIATION_URI);
        et.setText(baseUrl());
        new AlertDialog.Builder(this)
                .setTitle("服务器地址")
                .setView(et)
                .setPositiveButton("保存", (d, w) -> {
                    String v = et.getText().toString().trim();
                    if (!v.isEmpty()) {
                        if (!v.startsWith("http://") && !v.startsWith("https://")) {
                            v = "http://" + v;
                        }
                        saveBaseUrl(v);
                    }
                })
                .setNegativeButton("取消", null)
                .show();
    }
}
