package com.harness.ocs.tv;

import android.util.Log;

import org.json.JSONArray;
import org.json.JSONObject;

import java.io.ByteArrayOutputStream;
import java.io.InputStream;
import java.net.HttpURLConnection;
import java.net.URL;
import java.util.ArrayList;
import java.util.Collections;
import java.util.Comparator;
import java.util.HashSet;
import java.util.List;
import java.util.Locale;
import java.util.Set;
import java.util.concurrent.Callable;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.Future;
import java.util.concurrent.TimeUnit;

/**
 * 服务器地址只从 OCS 公网 registry 读取，不在 TV 里写死任何 0 段/8 段地址。
 *
 * <pre>
 *   GET https://ocs.dimond.top/api/net      -> OCS 自己的 lan_base / public_base
 *   GET https://ocs.dimond.top/api/servers  -> OAS/OBS/OCS/ODS/201... 的 lan_base / public_base
 * </pre>
 *
 * 列表顺序是用户定的固定顺序：oas / obs / ocs / ods / 201 / 202。
 * 不按可达性、名称、字典序、Map 顺序或探测结果重排。
 *
 * 每条 registry 记录都保留，LAN/公网分别探测；LAN 通优先用 LAN，LAN 不通再用公网。
 * 201 是硬边界：绝不发任何 HTTP（不 health、不 ping、不测试），只展示 registry 地址。
 * OCS registry 把 202 合并进 oas（oas.lan_base 指向 192.168.0.202）；为了不丢历史
 * 列表里的 202 项，这里从 oas 的 LAN 地址还原一个独立的 202 列表项并单独探测。
 */
final class ServerRegistry {

    private static final String TAG = "OCS-TV";
    static final String REGISTRY_BASE = "https://ocs.dimond.top";

    /** 用户原话固定的列表顺序（E14 + E44），不允许按其它维度重排。 */
    static final String ORDER_LABEL = "oas/obs/ocs/ods/201/202";
    private static final String[] FIXED_ORDER = {"oas", "obs", "ocs", "ods", "201", "202"};

    private static final int CONNECT_LAN_MS = 1200;
    private static final int READ_LAN_MS = 1500;
    private static final int CONNECT_PUBLIC_MS = 2000;
    private static final int READ_PUBLIC_MS = 2500;

    private static volatile Snapshot lastGood;
    private static volatile Snapshot lastResult;
    private static volatile String lastProbeAudit = "";

    private ServerRegistry() {
    }

    /** 一台实例：动态拿到的两个地址 + 探测结果。 */
    static final class Endpoint {
        final String name;
        final String lan;
        final String pub;
        /** 201 为 false：只保留 registry 信息，任何代码路径都不允许探测它。 */
        final boolean probe;
        volatile boolean lanOk;
        volatile boolean pubOk;
        volatile int lanMs;
        volatile int pubMs;

        Endpoint(String name, String lan, String pub) {
            this.name = name;
            this.lan = clean(lan);
            this.pub = clean(pub);
            this.probe = !"201".equalsIgnoreCase(name);
        }

        Endpoint copy() {
            Endpoint e = new Endpoint(name, lan, pub);
            e.lanOk = lanOk;
            e.pubOk = pubOk;
            e.lanMs = lanMs;
            e.pubMs = pubMs;
            return e;
        }

        boolean reachable() {
            return probe && (lanOk || pubOk);
        }

        boolean selectable() {
            return reachable();
        }

        String selectedUrl() {
            if (lanOk && !lan.isEmpty()) return lan;
            if (pubOk && !pub.isEmpty()) return pub;
            return "";
        }

        String status() {
            if (!probe) return "手动可选";
            if (lanOk && !lan.isEmpty()) return "内网";
            if (pubOk && !pub.isEmpty()) return "公网";
            return "不可达";
        }

        String selectedKind() {
            return status();
        }
    }

    /** 一次完整发现的结果；stale=true 表示 registry 本轮失败，列表是上次的缓存。 */
    static final class Snapshot {
        final List<Endpoint> servers;
        final boolean stale;
        final long at;

        Snapshot(List<Endpoint> servers, boolean stale, long at) {
            this.servers = servers;
            this.stale = stale;
            this.at = at;
        }

        Endpoint find(String url) {
            String u = clean(url);
            for (Endpoint e : servers) {
                if (u.equals(e.lan) || u.equals(e.pub)) return e;
            }
            return null;
        }

        String describe(String url) {
            Endpoint e = find(url);
            if (e == null) return "默认公网 " + url;
            return e.name + " " + e.status() + " " + url;
        }

        /**
         * 启动自动选服：已保存的地址所属实例仍可达就保留该实例（同实例内仍 LAN 优先），
         * 否则按 ODS -> OCS -> 任意可达 的顺序挑；全挂时回退公网 OCS。
         * 201 永远不参与自动选服，避免 TV 启动时对它发页面/探测请求。
         */
        String pick(String saved) {
            String s = clean(saved);
            if (!s.isEmpty()) {
                Endpoint e = find(s);
                // OCS 是 registry/API 入口，不作为默认播放页；旧版启动本来也总是先选 ODS。
                // 其它实例（OAS/OBS/ODS/201…）如果用户选过且仍可达，就保留。
                if (e != null && e.selectable() && !"ocs".equalsIgnoreCase(e.name)) {
                    return e.selectedUrl();
                }
            }
            String[] prefer = {"ods", "ocs"};
            for (String name : prefer) {
                for (Endpoint e : servers) {
                    if (name.equalsIgnoreCase(e.name) && e.selectable()) {
                        return e.selectedUrl();
                    }
                }
            }
            for (Endpoint e : servers) {
                if (e.selectable()) return e.selectedUrl();
            }
            return REGISTRY_BASE;
        }

        int reachableCount() {
            int n = 0;
            for (Endpoint e : servers) {
                if (e.reachable()) n++;
            }
            return n;
        }

        int probedCount() {
            int n = 0;
            for (Endpoint e : servers) {
                if (e.probe) n++;
            }
            return n;
        }

        int unprobedCount() {
            return servers.size() - probedCount();
        }
    }

    /** 允许强制刷新；打开服务器弹窗时 force=true，启动时也 force=true。 */
    static synchronized Snapshot discover(boolean force) {
        Snapshot cached = lastGood;
        if (!force && cached != null && System.currentTimeMillis() - cached.at < 60000L) {
            lastResult = cached;
            return cached;
        }
        Exception last = null;
        // 电视刚开机/刚装完 APK 时 Wi-Fi 可能还没就绪，失败后短等再试一次。
        for (int attempt = 0; attempt < 2; attempt++) {
            try {
                Snapshot fresh = fetchAndProbe(cached);
                lastGood = fresh;
                lastResult = fresh;
                return fresh;
            } catch (Exception e) {
                last = e;
                if (attempt == 0) {
                    try {
                        Thread.sleep(700);
                    } catch (InterruptedException ignored) {
                        Thread.currentThread().interrupt();
                        break;
                    }
                }
            }
        }
        Log.w(TAG, "registry discover failed: " + last);
        if (cached != null) {
            Snapshot stale = new Snapshot(cached.servers, true, cached.at);
            lastResult = stale;
            return stale;
        }
        lastProbeAudit = "registry unavailable; no HTTP probe";
        lastResult = null;
        return null;
    }

    private static Snapshot fetchAndProbe(Snapshot cached) throws Exception {
        List<Endpoint> list = new ArrayList<>();
        String ocsLan = "";
        String ocsPub = REGISTRY_BASE;
        String serversOcsLan = "";
        String serversOcsPub = "";
        boolean serversOk = false;

        try {
            String body = httpGet(REGISTRY_BASE + "/api/net",
                    CONNECT_PUBLIC_MS, READ_PUBLIC_MS);
            JSONObject net = new JSONObject(body);
            ocsLan = clean(net.optString("lan_base", ""));
            String p = clean(net.optString("public_base", ""));
            if (!p.isEmpty()) ocsPub = p;
            Log.i(TAG, "registry /api/net ocs lan=" + ocsLan + " public=" + ocsPub);
        } catch (Exception e) {
            Log.w(TAG, "registry /api/net failed: " + e);
        }

        try {
            String body = httpGet(REGISTRY_BASE + "/api/servers",
                    CONNECT_PUBLIC_MS, READ_PUBLIC_MS);
            JSONObject root = new JSONObject(body);
            if (!root.optBoolean("ok", true)) {
                throw new Exception("servers ok=false");
            }
            JSONArray arr = root.optJSONArray("servers");
            if (arr == null) throw new Exception("servers[] missing");
            for (int i = 0; i < arr.length(); i++) {
                JSONObject o = arr.optJSONObject(i);
                if (o == null) continue;
                String name = o.optString("name", "").trim();
                if (name.isEmpty()) continue;
                String lan = clean(o.optString("lan_base", ""));
                String pub = clean(o.optString("public_base", ""));
                if ("ocs".equalsIgnoreCase(name)) {
                    if (serversOcsLan.isEmpty()) serversOcsLan = lan;
                    if (serversOcsPub.isEmpty()) serversOcsPub = pub;
                } else {
                    list.add(new Endpoint(name, lan, pub));
                }
            }
            if (arr.length() == 0) throw new Exception("servers[] empty");
            serversOk = true;
            Log.i(TAG, "registry /api/servers n=" + arr.length());
        } catch (Exception e) {
            Log.w(TAG, "registry /api/servers failed: " + e);
        }

        // 关键：/api/net 成功而 /api/servers 失败时，绝不能返回一个只有 OCS 的“新快照”
        // 覆盖 lastGood。那正是 1.40 列表突然只剩 OCS 的根因。
        if (!serversOk) {
            throw new Exception("servers registry unavailable; keep last good list");
        }

        if (ocsLan.isEmpty()) ocsLan = serversOcsLan;
        if (ocsPub.isEmpty() || REGISTRY_BASE.equals(ocsPub)) {
            if (!serversOcsPub.isEmpty()) ocsPub = serversOcsPub;
        }
        list.add(new Endpoint("ocs", ocsLan, ocsPub));

        // registry 暂时少返回某一台时，用上次的完整快照补回来，补回来的项会重新探测。
        // 用户要求“所有服务端都保留、不可达只标记不能删除”，不能因一次缺项就删掉。
        Set<String> seen = new HashSet<>();
        for (Endpoint e : list) seen.add(e.name.toLowerCase(Locale.US));
        if (cached != null) {
            for (Endpoint old : cached.servers) {
                if (!seen.contains(old.name.toLowerCase(Locale.US))) {
                    list.add(old.copy());
                    seen.add(old.name.toLowerCase(Locale.US));
                }
            }
        }

        // OCS registry 只登记了 oas（lan_base=http://192.168.0.202:80），历史列表里的
        // 202 被合并掉了。按用户固定列表补回 202：只复用 oas 的 202 LAN，不伪造公网。
        if (!seen.contains("202")) {
            Endpoint oas = findByName(list, "oas");
            if (oas != null && "192.168.0.202".equals(hostOf(oas.lan))) {
                list.add(new Endpoint("202", oas.lan, ""));
                Log.i(TAG, "registry alias 202 <- oas lan=" + oas.lan);
            }
        }

        sortFixedOrder(list);
        probeAll(list);
        return new Snapshot(list, false, System.currentTimeMillis());
    }

    private static Endpoint findByName(List<Endpoint> list, String name) {
        for (Endpoint e : list) {
            if (name.equalsIgnoreCase(e.name)) return e;
        }
        return null;
    }

    /**
     * 固定顺序，不按可达性/字典序/Map 顺序。未知项 rank 相同，Collections.sort 稳定，
     * 因此保持 registry 原始顺序追加在末尾。
     */
    private static void sortFixedOrder(List<Endpoint> list) {
        Collections.sort(list, new Comparator<Endpoint>() {
            @Override
            public int compare(Endpoint a, Endpoint b) {
                return rank(a.name) - rank(b.name);
            }
        });
    }

    private static int rank(String name) {
        String n = name.toLowerCase(Locale.US);
        for (int i = 0; i < FIXED_ORDER.length; i++) {
            if (FIXED_ORDER[i].equals(n)) return i;
        }
        return FIXED_ORDER.length;
    }

    /** LAN / 公网并行探测；201 跳过（零 HTTP）；单个失败只影响那一个格子。 */
    private static void probeAll(List<Endpoint> list) {
        StringBuilder audit = new StringBuilder();
        List<Callable<Void>> tasks = new ArrayList<>();
        for (final Endpoint e : list) {
            if (!e.probe) {
                audit.append(e.name).append("=SKIP(201禁测，零HTTP); ");
                Log.i(TAG, "probe " + e.name + " SKIP registry-only, no HTTP");
                continue;
            }
            if (!e.lan.isEmpty()) {
                audit.append(e.name).append(":LAN=").append(e.lan).append("; ");
                tasks.add(new Callable<Void>() {
                    @Override
                    public Void call() {
                        long t = System.currentTimeMillis();
                        e.lanOk = probe(e.name, e.lan, true);
                        e.lanMs = (int) (System.currentTimeMillis() - t);
                        Log.i(TAG, "probe " + e.name + " 内网 " + e.lan
                                + " -> " + (e.lanOk ? "OK" : "FAIL") + " " + e.lanMs + "ms");
                        return null;
                    }
                });
            }
            if (!e.pub.isEmpty() && !e.pub.equals(e.lan)) {
                audit.append(e.name).append(":PUB=").append(e.pub).append("; ");
                tasks.add(new Callable<Void>() {
                    @Override
                    public Void call() {
                        long t = System.currentTimeMillis();
                        e.pubOk = probe(e.name, e.pub, false);
                        e.pubMs = (int) (System.currentTimeMillis() - t);
                        Log.i(TAG, "probe " + e.name + " 公网 " + e.pub
                                + " -> " + (e.pubOk ? "OK" : "FAIL") + " " + e.pubMs + "ms");
                        return null;
                    }
                });
            }
        }
        lastProbeAudit = audit.toString().trim();
        Log.i(TAG, "probe targets: " + lastProbeAudit);
        if (tasks.isEmpty()) return;

        ExecutorService pool = Executors.newFixedThreadPool(Math.min(8, tasks.size()));
        try {
            List<Future<Void>> futures = pool.invokeAll(tasks, 6, TimeUnit.SECONDS);
            for (Future<Void> f : futures) {
                if (!f.isDone()) f.cancel(true);
            }
        } catch (Exception e) {
            Log.w(TAG, "probe pool interrupted: " + e);
        } finally {
            pool.shutdownNow();
        }
    }

    /**
     * 短超时 HTTP health。OCS 公网首页/health 在反代上会挂，所以 OCS 公网用 /api/net；
     * OCS 内网先 /health，再退 /api/net。其它实例统一 /health。
     * 201 是硬边界：即使未来有人误调用，这里也直接返回，绝不建连接。
     */
    private static boolean probe(String name, String base, boolean lan) {
        if ("201".equalsIgnoreCase(name)) {
            Log.e(TAG, "BLOCKED HTTP probe to 201: " + base);
            return false;
        }
        String[] paths;
        if ("ocs".equalsIgnoreCase(name)) {
            paths = lan ? new String[]{"/health", "/api/net"}
                    : new String[]{"/api/net", "/health"};
        } else {
            paths = new String[]{"/health"};
        }
        int connect = lan ? CONNECT_LAN_MS : CONNECT_PUBLIC_MS;
        int read = lan ? READ_LAN_MS : READ_PUBLIC_MS;
        for (String path : paths) {
            if (httpOk(base + path, connect, read)) return true;
        }
        return false;
    }

    private static boolean httpOk(String url, int connectMs, int readMs) {
        HttpURLConnection c = null;
        try {
            c = (HttpURLConnection) new URL(url).openConnection();
            c.setConnectTimeout(connectMs);
            c.setReadTimeout(readMs);
            c.setInstanceFollowRedirects(true);
            c.setUseCaches(false);
            c.setRequestProperty("Accept", "application/json,text/plain,*/*");
            c.setRequestProperty("User-Agent", "ocsTV/1.41");
            int code = c.getResponseCode();
            drain(code >= 400 ? c.getErrorStream() : c.getInputStream());
            return code >= 200 && code < 400;
        } catch (Exception e) {
            return false;
        } finally {
            if (c != null) c.disconnect();
        }
    }

    private static String httpGet(String url, int connectMs, int readMs) throws Exception {
        HttpURLConnection c = null;
        try {
            c = (HttpURLConnection) new URL(url).openConnection();
            c.setConnectTimeout(connectMs);
            c.setReadTimeout(readMs);
            c.setInstanceFollowRedirects(true);
            c.setUseCaches(false);
            c.setRequestProperty("Accept", "application/json");
            c.setRequestProperty("User-Agent", "ocsTV/1.41");
            int code = c.getResponseCode();
            if (code < 200 || code >= 400) {
                drain(c.getErrorStream());
                throw new Exception("HTTP " + code + " " + url);
            }
            return readAll(c.getInputStream());
        } finally {
            if (c != null) c.disconnect();
        }
    }

    private static String readAll(InputStream in) throws Exception {
        if (in == null) return "";
        ByteArrayOutputStream out = new ByteArrayOutputStream();
        byte[] buf = new byte[4096];
        int n;
        try {
            while ((n = in.read(buf)) >= 0) {
                out.write(buf, 0, n);
                if (out.size() > 512 * 1024) break;
            }
        } finally {
            try {
                in.close();
            } catch (Exception ignored) {
            }
        }
        return new String(out.toByteArray(), "UTF-8");
    }

    private static void drain(InputStream in) {
        if (in == null) return;
        try {
            byte[] buf = new byte[512];
            int total = 0;
            int n;
            while ((n = in.read(buf)) >= 0 && total < 2048) total += n;
        } catch (Exception ignored) {
        } finally {
            try {
                in.close();
            } catch (Exception ignored) {
            }
        }
    }

    static String clean(String s) {
        if (s == null) return "";
        s = s.trim();
        while (s.endsWith("/")) s = s.substring(0, s.length() - 1);
        if (!s.startsWith("http://") && !s.startsWith("https://")) return "";
        return s;
    }

    private static String hostOf(String base) {
        try {
            return new URL(clean(base)).getHost();
        } catch (Exception e) {
            return "";
        }
    }

    /** 给 TV 本机 /registry 调试端点用：完整解析/探测结果，不触发任何新请求。 */
    static String snapshotJson() {
        Snapshot s = lastResult != null ? lastResult : lastGood;
        JSONObject root = new JSONObject();
        try {
            root.put("ok", s != null);
            root.put("order_expected", ORDER_LABEL);
            root.put("probe_audit", lastProbeAudit);
            root.put("stale", s != null && s.stale);
            root.put("at", s == null ? 0L : s.at);
            root.put("count", s == null ? 0 : s.servers.size());
            root.put("probed_count", s == null ? 0 : s.probedCount());
            root.put("reachable_count", s == null ? 0 : s.reachableCount());
            root.put("unprobed_count", s == null ? 0 : s.unprobedCount());
            JSONArray arr = new JSONArray();
            if (s != null) {
                for (Endpoint e : s.servers) {
                    JSONObject o = new JSONObject();
                    o.put("name", e.name);
                    o.put("lan", e.lan);
                    o.put("public", e.pub);
                    o.put("probed", e.probe);
                    o.put("lan_ok", e.lanOk);
                    o.put("pub_ok", e.pubOk);
                    o.put("reachable", e.reachable());
                    o.put("selectable", e.selectable());
                    o.put("status", e.status());
                    o.put("selected", e.selectedUrl());
                    arr.put(o);
                }
            }
            root.put("servers", arr);
        } catch (Exception e) {
            return "{\"ok\":false,\"error\":\"json\"}";
        }
        return root.toString();
    }
}
