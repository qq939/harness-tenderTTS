package com.harness.ocs.tv;

import android.app.Activity;
import android.graphics.Bitmap;
import android.graphics.BitmapFactory;
import android.graphics.Color;
import android.os.Bundle;
import android.os.Handler;
import android.os.Looper;
import android.view.Gravity;
import android.view.KeyEvent;
import android.view.View;
import android.widget.FrameLayout;
import android.widget.ImageView;
import android.widget.TextView;
import android.widget.Toast;

import java.io.BufferedReader;
import java.io.InputStream;
import java.io.InputStreamReader;
import java.net.HttpURLConnection;
import java.net.URL;
import java.net.URLDecoder;
import java.util.ArrayList;
import java.util.List;
import java.util.regex.Matcher;
import java.util.regex.Pattern;

/**
 * 电视上的图片预览：全屏等比缩放。
 *
 * - 左右/上下键：在同目录的图片之间切换（沿用旧版 WebView 的操作习惯）
 * - 返回键：直接退出回上一级（主画面），不回溯图片历史
 *
 * 图片序列来自服务器首页里的 /preview/&lt;name&gt; 链接，只保留常见图片后缀。
 */
public class ImagePreviewActivity extends Activity {

    private static final Pattern PREVIEW = Pattern.compile("/preview/([^\"'<>\\s]+)");
    private static final String[] IMG_EXT = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".heic"};

    private final Handler ui = new Handler(Looper.getMainLooper());
    private final List<String> names = new ArrayList<>();

    private String base;
    private String name;
    private int index = -1;
    private ImageView iv;
    private TextView tip;
    private TextView counter;

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        getWindow().getDecorView().setSystemUiVisibility(
                View.SYSTEM_UI_FLAG_FULLSCREEN | View.SYSTEM_UI_FLAG_HIDE_NAVIGATION
                        | View.SYSTEM_UI_FLAG_IMMERSIVE_STICKY | View.SYSTEM_UI_FLAG_LAYOUT_STABLE);

        base = getIntent().getStringExtra("base");
        name = getIntent().getStringExtra("name");
        String url = getIntent().getStringExtra("url");
        String fallback = getIntent().getStringExtra("fallback");

        FrameLayout root = new FrameLayout(this);
        root.setBackgroundColor(Color.BLACK);

        iv = new ImageView(this);
        iv.setScaleType(ImageView.ScaleType.FIT_CENTER);
        root.addView(iv, new FrameLayout.LayoutParams(
                FrameLayout.LayoutParams.MATCH_PARENT, FrameLayout.LayoutParams.MATCH_PARENT));

        tip = new TextView(this);
        tip.setTextColor(Color.parseColor("#C8D4E6"));
        tip.setTextSize(18);
        tip.setPadding(40, 24, 40, 24);
        FrameLayout.LayoutParams tipLp = new FrameLayout.LayoutParams(
                FrameLayout.LayoutParams.MATCH_PARENT, FrameLayout.LayoutParams.WRAP_CONTENT);
        tipLp.gravity = Gravity.TOP;
        root.addView(tip, tipLp);

        counter = new TextView(this);
        counter.setTextColor(Color.parseColor("#8CA0BF"));
        counter.setTextSize(16);
        counter.setPadding(40, 24, 40, 24);
        FrameLayout.LayoutParams cLp = new FrameLayout.LayoutParams(
                FrameLayout.LayoutParams.MATCH_PARENT, FrameLayout.LayoutParams.WRAP_CONTENT);
        cLp.gravity = Gravity.BOTTOM;
        root.addView(counter, cLp);

        setContentView(root);

        if (url == null) {
            finish();
            return;
        }
        tip.setText(name == null ? "" : name);
        show(url, fallback);

        if (base != null) {
            loadList(base);
        }
    }

    /** 拉服务器首页，抽出图片序列（异步，失败就退化成单张预览）。 */
    private void loadList(final String baseUrl) {
        new Thread(() -> {
            final List<String> got = new ArrayList<>();
            HttpURLConnection c = null;
            try {
                c = (HttpURLConnection) new URL(baseUrl.replaceAll("/+$", "") + "/") .openConnection();
                c.setConnectTimeout(10000);
                c.setReadTimeout(20000);
                c.setInstanceFollowRedirects(true);
                StringBuilder sb = new StringBuilder();
                try (InputStream in = c.getInputStream();
                     BufferedReader r = new BufferedReader(new InputStreamReader(in, "UTF-8"))) {
                    String line;
                    while ((line = r.readLine()) != null) sb.append(line);
                }
                Matcher m = PREVIEW.matcher(sb.toString());
                while (m.find()) {
                    String n = URLDecoder.decode(m.group(1), "UTF-8");
                    // 不筛类型：序列要和网页上的文件顺序一致，图片/视频都能停住
                    if (!n.isEmpty() && !got.contains(n)) got.add(n);
                }
            } catch (Exception ignored) {
            } finally {
                if (c != null) c.disconnect();
            }
            ui.post(() -> {
                names.clear();
                names.addAll(got);
                index = name == null ? -1 : names.indexOf(name);
                updateCounter();
            });
        }).start();
    }

    private boolean isImage(String n) {
        String s = n.toLowerCase();
        for (String e : IMG_EXT) {
            if (s.endsWith(e)) return true;
        }
        return false;
    }

    private static final String[] VIDEO_EXT = {".mp4", ".mkv", ".webm", ".avi", ".mov", ".m4v",
            ".ts", ".flv", ".wmv", ".mpg", ".mpeg", ".rmvb"};

    private boolean isVideo(String n) {
        String s = n.toLowerCase();
        for (String e : VIDEO_EXT) {
            if (s.endsWith(e)) return true;
        }
        return false;
    }

    private void updateCounter() {
        if (names.isEmpty() || index < 0) {
            counter.setText("左右键切换 · 返回 回主画面");
        } else {
            counter.setText((index + 1) + " / " + names.size() + "　左右键切换 · 返回 回主画面");
        }
    }

    private void show(final String url, final String fallback) {
        new Thread(() -> {
            Bitmap bmp = decode(url);
            if (bmp == null && fallback != null && !fallback.isEmpty()) {
                bmp = decode(fallback);
            }
            final Bitmap b = bmp;
            ui.post(() -> {
                if (b != null) {
                    iv.setImageBitmap(b);
                } else {
                    Toast.makeText(this, "图片加载失败", Toast.LENGTH_SHORT).show();
                }
                updateCounter();
            });
        }).start();
    }

    private Bitmap decode(String url) {
        HttpURLConnection c = null;
        try {
            c = (HttpURLConnection) new URL(url).openConnection();
            c.setConnectTimeout(10000);
            c.setReadTimeout(20000);
            c.setInstanceFollowRedirects(true);
            try (InputStream in = c.getInputStream()) {
                return BitmapFactory.decodeStream(in);
            }
        } catch (Exception e) {
            return null;
        } finally {
            if (c != null) c.disconnect();
        }
    }

    private void step(int delta) {
        if (names.isEmpty() || index < 0) return;
        index = (index + delta + names.size()) % names.size();
        name = names.get(index);
        tip.setText(name);
        String enc = android.net.Uri.encode(name);
        String root = base.replaceAll("/+$", "");
        if (isVideo(name)) {
            // 视频不跳过：直接交给原生播放器，返回后回到列表
            android.content.Intent it = new android.content.Intent(this, PlayerActivity.class);
            it.putExtra("url", root + "/obs/" + enc);
            it.putExtra("name", name);
            startActivity(it);
            finish();
            return;
        }
        updateCounter();
        show(root + "/obs/" + enc, base + "/preview/" + enc);
    }

    private static final android.os.Handler LONG = new android.os.Handler(android.os.Looper.getMainLooper());
    private boolean longFired;
    private final Runnable longAction = () -> {
        longFired = true;
        confirmDelete();
    };

    /** 长按 OK：弹出「移到 deleted」确认。短按 OK 不做事（图片预览本身没有动作）。 */
    @Override
    public boolean dispatchKeyEvent(KeyEvent e) {
        int kc = e.getKeyCode();
        if (kc == KeyEvent.KEYCODE_DPAD_CENTER || kc == KeyEvent.KEYCODE_ENTER) {
            if (e.getAction() == KeyEvent.ACTION_DOWN) {
                if (e.getRepeatCount() == 0) {
                    longFired = false;
                    LONG.postDelayed(longAction, 700);
                } else if (e.getRepeatCount() >= 4 && !longFired) {
                    LONG.removeCallbacks(longAction);
                    longAction.run();
                }
                return true;
            }
            if (e.getAction() == KeyEvent.ACTION_UP) {
                LONG.removeCallbacks(longAction);
                return true;
            }
        }
        return super.dispatchKeyEvent(e);
    }

    private void confirmDelete() {
        if (base == null || base.isEmpty()) {
            Toast.makeText(this, "缺少服务器地址，无法删除", Toast.LENGTH_LONG).show();
            return;
        }
        if (name == null || name.isEmpty()) {
            Toast.makeText(this, "没有选中文件", Toast.LENGTH_SHORT).show();
            return;
        }
        new android.app.AlertDialog.Builder(this)
                .setTitle("删除图片")
                .setMessage(name + "\n\n移到 deleted/ 目录（可恢复），确认？")
                .setPositiveButton("删除", (d, w) -> doTrash())
                .setNegativeButton("取消", null)
                .show();
    }

    private void doTrash() {
        final String target = name;
        final String root = base == null ? "" : base.replaceAll("/+$", "");
        new Thread(() -> {
            String err = null;
            java.net.HttpURLConnection c = null;
            try {
                byte[] body = ("{\"name\":" + org.json.JSONObject.quote(target) + "}").getBytes("UTF-8");
                c = (java.net.HttpURLConnection) new java.net.URL(root + "/api/trash").openConnection();
                c.setRequestMethod("POST");
                c.setDoOutput(true);
                c.setConnectTimeout(8000);
                c.setReadTimeout(15000);
                c.setRequestProperty("Content-Type", "application/json");
                c.getOutputStream().write(body);
                int code = c.getResponseCode();
                if (code != 200) err = "HTTP " + code;
            } catch (Exception ex) {
                err = ex.getMessage();
            } finally {
                if (c != null) c.disconnect();
            }
            final String e = err;
            ui.post(() -> {
                if (e == null) {
                    Toast.makeText(this, "已移到 deleted/" + target, Toast.LENGTH_SHORT).show();
                    if (!names.isEmpty()) {
                        names.remove(target);
                        if (index >= names.size()) index = 0;
                        if (!names.isEmpty()) {
                            name = names.get(index);
                            tip.setText(name);
                            String enc = android.net.Uri.encode(name);
                            show(base.replaceAll("/+$", "") + "/obs/" + enc, base + "/preview/" + enc);
                            return;
                        }
                    }
                    finish();
                } else {
                    Toast.makeText(this, "删除失败：" + e, Toast.LENGTH_LONG).show();
                }
            });
        }).start();
    }

    @Override
    public boolean onKeyDown(int keyCode, KeyEvent event) {
        switch (keyCode) {
            case KeyEvent.KEYCODE_MENU:
            case KeyEvent.KEYCODE_INFO:
                confirmDelete();          // 遥控器菜单键：等同长按 OK
                return true;
            case KeyEvent.KEYCODE_DPAD_LEFT:
            case KeyEvent.KEYCODE_DPAD_UP:
                step(-1);
                return true;
            case KeyEvent.KEYCODE_DPAD_RIGHT:
            case KeyEvent.KEYCODE_DPAD_DOWN:
                step(1);
                return true;
            case KeyEvent.KEYCODE_BACK:
                finish();          // 直接回上一级
                return true;
            default:
                return super.onKeyDown(keyCode, event);
        }
    }
}
