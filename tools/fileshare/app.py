#!/usr/bin/env python3
"""点对点文件隧道（一对卡片：harness 19114 ↔ hermit 18119）。

- 上层「传输」：把本机文件/文件夹发给对端；文件夹自动 zip（保留压缩包，不解压）
- 下层「文件管理」：浏览、上传、新建目录、压缩、删除、下载（对齐 OCS 公告栏以下那部分）

对端地址由环境变量 PEER_URL 指定，例如：
  harness: PEER_URL=http://dimond.top:18119
  hermit : PEER_URL=http://dimond.top:19114
"""
import html
import json
import os
import shutil
import threading
import time
import urllib.request
import uuid
import zipfile
from pathlib import Path
from urllib.parse import quote

from fastapi import FastAPI, File, Form, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response

BASE = Path(os.environ.get("FILES_ROOT", "/home/agent/.claude/workspace/project/files")).resolve()
INCOMING = BASE / "_incoming"
PEER_URL = (os.environ.get("PEER_URL") or "").rstrip("/")
ROLE = os.environ.get("ROLE", "node")
PORT = int(os.environ.get("PORT", "8082"))

BASE.mkdir(parents=True, exist_ok=True)
INCOMING.mkdir(parents=True, exist_ok=True)

app = FastAPI(title="P2P 文件隧道")
def safe(rel: str) -> Path:
    """把请求里的相对路径限制在 BASE 内。"""
    p = (BASE / (rel or "")).resolve()
    if not str(p).startswith(str(BASE)):
        raise ValueError("path escapes root")
    return p


def entry(p: Path) -> dict:
    st = p.stat()
    return {
        "name": p.name,
        "path": str(p.relative_to(BASE)).replace("\\", "/"),
        "dir": p.is_dir(),
        "size": 0 if p.is_dir() else st.st_size,
        "mtime": int(st.st_mtime),
    }

TRANSFERS = {}
STATE_FILE = BASE / "transfers.json"
LOCK = threading.Lock()


def _save_state() -> None:
    with LOCK:
        items = list(TRANSFERS.values())
    try:
        tmp = STATE_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(items, ensure_ascii=False), "utf-8")
        tmp.replace(STATE_FILE)
    except Exception:
        pass


def _load_state() -> None:
    try:
        for item in json.loads(STATE_FILE.read_text("utf-8")):
            TRANSFERS[item["id"]] = item
    except Exception:
        pass


_load_state()
# 进程重启后，之前"进行中"的任务一律标成 paused，等 /api/resume 再续
for _t in TRANSFERS.values():
    if _t.get("state") in ("running", "retrying"):
        _t["state"] = "paused"


def new_transfer(name: str, size: int, direction: str, path: str = "") -> str:
    tid = uuid.uuid4().hex[:12]
    with LOCK:
        TRANSFERS[tid] = {"id": tid, "name": name, "path": path, "size": size, "sent": 0,
                          "state": "queued", "direction": direction, "attempts": 0,
                          "error": "", "created": time.time(), "updated": time.time()}
    _save_state()
    return tid


def update(tid: str, **kw) -> None:
    with LOCK:
        t = TRANSFERS.get(tid)
        if t:
            t.update(kw)
            t["updated"] = time.time()


def finish(tid: str, state: str, error: str = "") -> None:
    update(tid, state=state, error=error)
    _save_state()


# ---------------------------------------------------------------- 传输
def zip_dir(src: Path) -> Path:
    """目录 → 同名 zip（放在同目录），返回 zip 路径。已存在则覆盖。"""
    out = src.with_name(src.name + ".zip")
    with zipfile.ZipFile(out, "w", zipfile.ZIP_STORED, allowZip64=True) as z:
        for root, dirs, files in os.walk(src):
            for f in files:
                full = Path(root) / f
                z.write(full, str(full.relative_to(src.parent)))
    return out


MAX_ATTEMPTS = 5


def remote_partial(name: str, host: str, port: int) -> int:
    """问对端 /api/partial：它那份 .part 已经有多少字节。"""
    import http.client
    try:
        c = http.client.HTTPConnection(host, port, timeout=8)
        c.request("GET", "/api/partial?name=" + quote(name))
        r = c.getresponse()
        data = json.loads(r.read().decode("utf-8", "replace") or "{}")
        c.close()
        return int(data.get("size") or 0)
    except Exception:
        return 0


def push(path: Path, tid: str) -> None:
    """把文件推到对端，支持断点续传：失败后从已发送的字节继续，最多 5 次。"""
    import http.client
    from urllib.parse import urlparse

    total = path.stat().st_size
    qname = quote(path.name)
    u = urlparse(PEER_URL + "/api/receive?name=" + qname)
    # 对端可能已经有 .part（上次被中断）：以对端进度为准，避免从头重传
    remote_have = remote_partial(path.name, u.hostname, u.port or 80)
    with LOCK:
        local_have = int(TRANSFERS.get(tid, {}).get("sent") or 0)
    if remote_have > local_have:
        update(tid, sent=remote_have)
    update(tid, size=total, state="running")

    for attempt in range(1, MAX_ATTEMPTS + 1):
        with LOCK:
            offset = int(TRANSFERS.get(tid, {}).get("sent") or 0)
        update(tid, attempts=attempt, state="running", error="")
        conn = None
        try:
            conn = http.client.HTTPConnection(u.hostname, u.port or 80, timeout=600)
            conn.putrequest("POST", u.path + ("?" + u.query if u.query else ""))
            conn.putheader("Content-Type", "application/octet-stream")
            conn.putheader("Content-Length", str(max(0, total - offset)))
            conn.putheader("X-Offset", str(offset))
            conn.putheader("X-Size", str(total))
            conn.putheader("X-From", ROLE)
            conn.endheaders()
            sent = offset
            last_save = offset
            with open(path, "rb") as f:
                f.seek(offset)
                while True:
                    chunk = f.read(1 << 20)
                    if not chunk:
                        break
                    conn.send(chunk)
                    sent += len(chunk)
                    update(tid, sent=sent)
                    if sent - last_save >= 8 * 1024 * 1024:
                        last_save = sent
                        _save_state()          # 定期落盘：进程被杀也能从最近进度续上
            resp = conn.getresponse()
            body = resp.read().decode("utf-8", "replace")
            if resp.status == 200:
                finish(tid, "done")
                return
            raise RuntimeError("HTTP %s %s" % (resp.status, body[:160]))
        except Exception as exc:
            # 对端没收到（409）说明它那边没有 .part：下次从 0 重来
            if "409" in str(exc):
                update(tid, sent=0)
            update(tid, state="retrying", error=str(exc)[:200])
            _save_state()
            time.sleep(min(30, 2 ** attempt))
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

    finish(tid, "error", "重试 %d 次仍失败" % MAX_ATTEMPTS)


@app.post("/api/send")
async def api_send(request: Request):
    try:
        body = await request.json()
    except Exception:
        body = {}
    rel = (body.get("path") or "").strip()
    if not rel:
        return JSONResponse({"ok": False, "error": "缺少 path"}, status_code=400)
    if not PEER_URL:
        return JSONResponse({"ok": False, "error": "PEER_URL 未配置"}, status_code=400)
    src = safe(rel)
    if not src.exists():
        return JSONResponse({"ok": False, "error": "不存在：%s" % rel}, status_code=404)
    if src.is_dir():
        src = zip_dir(src)          # 文件夹先压缩，压缩包保留
    tid = new_transfer(src.name, src.stat().st_size, "out", str(src.relative_to(BASE)))
    threading.Thread(target=push, args=(src, tid), daemon=True).start()
    return {"ok": True, "id": tid, "name": src.name, "size": src.stat().st_size}


@app.post("/api/resume")
async def api_resume(request: Request):
    """重试/续传一个任务（进程重启后 paused 的、或失败的）。"""
    try:
        body = await request.json()
    except Exception:
        body = {}
    tid = (body.get("id") or "").strip()
    with LOCK:
        t = TRANSFERS.get(tid)
    if not t:
        return JSONResponse({"ok": False, "error": "没有这个任务"}, status_code=404)
    if t.get("direction") != "out":
        return JSONResponse({"ok": False, "error": "只支持续传本机发出的任务"}, status_code=400)
    p = safe(t.get("path") or t.get("name") or "")
    if not p.is_file():
        return JSONResponse({"ok": False, "error": "源文件不在了"}, status_code=404)
    update(tid, state="queued", error="")
    threading.Thread(target=push, args=(p, tid), daemon=True).start()
    return {"ok": True, "id": tid, "resume_from": t.get("sent", 0)}


@app.post("/api/cancel")
async def api_cancel(request: Request):
    try:
        body = await request.json()
    except Exception:
        body = {}
    tid = (body.get("id") or "").strip()
    finish(tid, "cancelled")
    return {"ok": True}


@app.get("/api/partial")
async def api_partial(name: str = ""):
    """返回 .part 现有大小，供发送端续传时对齐进度。"""
    fname = os.path.basename(name or "")
    if not fname:
        return {"ok": False, "size": 0}
    for cand in (INCOMING / (fname + ".part"),):
        if cand.exists():
            return {"ok": True, "size": cand.stat().st_size}
    return {"ok": True, "size": 0}


@app.post("/api/receive")
async def api_receive(request: Request, name: str = ""):
    """接收：按 X-Offset 追加写 <name>.part，收满再改名；支持断点续传。"""
    fname = os.path.basename(name) or ("recv-%d.bin" % int(time.time()))
    total = int(request.headers.get("X-Size") or 0)
    offset = int(request.headers.get("X-Offset") or 0)
    part = INCOMING / (fname + ".part")
    final = INCOMING / fname
    if final.exists():
        stem, suf = os.path.splitext(fname)
        final = INCOMING / ("%s-%d%s" % (stem, int(time.time()), suf))
        part = final.with_name(final.name + ".part")

    if offset > 0 and not part.exists():
        # 对端记得的进度，但这里没有 .part（被清理过）→ 让它从 0 重来
        return JSONResponse({"ok": False, "error": "no partial", "received": 0}, status_code=409)

    tid = None
    if offset == 0:
        tid = new_transfer(final.name, total, "in")
        update(tid, sent=0, state="running")
    with open(part, "r+b" if offset > 0 else "wb") as f:
        if offset > 0:
            f.truncate(offset)
            f.seek(offset)
        received = offset
        async for chunk in request.stream():
            if not chunk:
                continue
            f.write(chunk)
            received += len(chunk)
            for t in TRANSFERS.values():
                if t.get("direction") == "in" and t.get("name") == final.name and t.get("state") == "running":
                    t["sent"] = received
                    t["updated"] = time.time()
                    break
    size = part.stat().st_size
    if total and size >= total:
        part.replace(final)
        for t in list(TRANSFERS.values()):
            if t.get("direction") == "in" and t.get("name") == final.name:
                finish(t["id"], "done")
                break
        return {"ok": True, "name": final.name, "size": size, "resumed_from": offset}
    _save_state()
    return {"ok": True, "partial": True, "name": final.name, "received": size, "resumed_from": offset}


@app.get("/api/transfers")
async def api_transfers():
    with LOCK:
        items = sorted(TRANSFERS.values(), key=lambda t: t.get("created", 0), reverse=True)[:50]
    return {"ok": True, "peer": PEER_URL, "role": ROLE, "items": items}

# ---------------------------------------------------------------- 文件管理
def peer_call(path_q: str, timeout: float = 8.0):
    """GET 对端接口，失败返回 None。"""
    if not PEER_URL:
        return None
    try:
        with urllib.request.urlopen(PEER_URL + path_q, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8", "replace"))
    except Exception:
        return None


@app.get("/api/peer")
async def api_peer():
    """两侧同步用：对端是否可达 + 它的角色。"""
    d = peer_call("/health")
    return {"ok": bool(d), "peer": PEER_URL, "info": d or {}}


@app.get("/api/list")
async def api_list(path: str = ""):
    p = safe(path)
    if not p.is_dir():
        return JSONResponse({"ok": False, "error": "不是目录"}, status_code=400)
    items = []
    for child in sorted(p.iterdir(), key=lambda x: (not x.is_dir(), x.name.lower())):
        try:
            items.append(entry(child))
        except OSError:
            continue
    return {"ok": True, "path": path, "items": items,
            "parent": "/".join(path.strip("/").split("/")[:-1]) if path.strip("/") else None}


@app.get("/api/list_merged")
async def api_list_merged(path: str = ""):
    """本地 + 对端合并视图：两边页面看到同样的内容。"""
    p = safe(path)
    local = []
    if p.is_dir():
        for child in sorted(p.iterdir(), key=lambda x: (not x.is_dir(), x.name.lower())):
            try:
                it = entry(child)
                it["where"] = "local"
                local.append(it)
            except OSError:
                continue
    remote = []
    d = peer_call("/api/list?path=" + quote(path))
    if isinstance(d, dict) and d.get("ok"):
        for it in d.get("items") or []:
            it = dict(it)
            it["where"] = "peer"
            remote.append(it)
    names_local = {i["name"] for i in local}
    merged = local + [r for r in remote if r["name"] not in names_local]
    merged.sort(key=lambda x: (not x["dir"], x["name"].lower()))
    return {"ok": True, "path": path, "items": merged,
            "peer_ok": bool(remote) or (d is not None),
            "parent": "/".join(path.strip("/").split("/")[:-1]) if path.strip("/") else None}


@app.post("/api/mkdir")
async def api_mkdir(request: Request):
    body = await request.json()
    p = safe((body.get("path") or "").strip())
    p.mkdir(parents=True, exist_ok=True)
    return {"ok": True, "path": str(p.relative_to(BASE))}


@app.post("/api/zip")
async def api_zip(request: Request):
    body = await request.json()
    p = safe((body.get("path") or "").strip())
    if not p.exists():
        return JSONResponse({"ok": False, "error": "不存在"}, status_code=404)
    out = zip_dir(p) if p.is_dir() else None
    if out is None:
        return JSONResponse({"ok": False, "error": "只有文件夹需要压缩"}, status_code=400)
    return {"ok": True, "name": out.name, "size": out.stat().st_size}


@app.post("/api/delete")
async def api_delete(request: Request):
    """两边一致删除：本机删掉，同时通知对端删掉（对端不会再回传，避免回环）。"""
    try:
        body = await request.json()
    except Exception:
        body = {}
    rel = (body.get("path") or "").strip()
    if not rel:
        return JSONResponse({"ok": False, "error": "缺少 path"}, status_code=400)

    result = {"ok": False, "local": False, "peer": False}
    try:
        p = safe(rel)
        if p == BASE:
            return JSONResponse({"ok": False, "error": "不能删根目录"}, status_code=400)
        if p.is_dir():
            shutil.rmtree(p)
        elif p.exists():
            p.unlink()
        result["local"] = True
    except Exception as exc:
        result["local_error"] = str(exc)[:160]

    if PEER_URL and body.get("peer", 1):
        try:
            req = urllib.request.Request(
                PEER_URL + "/api/delete",
                data=json.dumps({"path": rel, "peer": 0}).encode(),
                headers={"Content-Type": "application/json"}, method="POST")
            urllib.request.urlopen(req, timeout=15).read()
            result["peer"] = True
        except Exception as exc:
            result["peer_error"] = str(exc)[:160]

    result["ok"] = result["local"] or result["peer"]
    return result

@app.post("/api/upload")
async def api_upload(path: str = Form(""), file: UploadFile = File(...)):
    d = safe(path)
    d.mkdir(parents=True, exist_ok=True)
    dest = d / os.path.basename(file.filename or "upload.bin")
    with open(dest, "wb") as out:
        while True:
            chunk = await file.read(1 << 20)
            if not chunk:
                break
            out.write(chunk)
    return {"ok": True, "name": dest.name, "size": dest.stat().st_size}


@app.post("/api/upload_folder")
async def api_upload_folder(files: list[UploadFile] = File(...), deliver: str = Form("1")):
    """浏览器上传整个文件夹（webkitdirectory）：按相对路径还原目录 → 压成 zip → 直传对端。

    对端只收到一个 .zip（不解压），因为 OBS 的文件列表不显示文件夹。
    """
    tmp = BASE / ("_tmp_" + uuid.uuid4().hex[:8])
    root = None
    try:
        for f in files:
            rel = (f.filename or "file").replace("\\", "/")
            parts = [p for p in rel.split("/") if p not in ("", ".", "..")]
            if not parts:
                continue
            if root is None:
                root = parts[0] if len(parts) > 1 else "upload"
            dest = tmp.joinpath(*parts)
            dest.parent.mkdir(parents=True, exist_ok=True)
            with open(dest, "wb") as out:
                while True:
                    chunk = await f.read(1 << 20)
                    if not chunk:
                        break
                    out.write(chunk)
        if root is None:
            return JSONResponse({"ok": False, "error": "没有收到文件"}, status_code=400)
        src_dir = tmp / root
        if not src_dir.is_dir():
            # 单文件被选中时也包一层目录，保证对端拿到的是 zip
            src_dir.mkdir(parents=True, exist_ok=True)
            for p in tmp.iterdir():
                if p != src_dir:
                    shutil.move(str(p), str(src_dir / p.name))
        target = BASE / root
        if target.exists():
            target = BASE / ("%s-%s" % (root, time.strftime("%H%M%S")))
        shutil.move(str(src_dir), str(target))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    archive = zip_dir(target)          # 压缩包保留，不删
    tid = None
    if deliver != "0" and PEER_URL:
        tid = new_transfer(archive.name, archive.stat().st_size, "out")
        threading.Thread(target=push, args=(archive, tid), daemon=True).start()
    return {"ok": True, "folder": target.name, "zip": archive.name,
            "size": archive.stat().st_size, "transfer": tid}


PREVIEW_CSS = """
body{margin:0;background:#0d1117;color:#e6edf3;font:15px/1.6 -apple-system,"PingFang SC","Microsoft YaHei",sans-serif}
header{display:flex;gap:14px;align-items:center;padding:12px 20px;border-bottom:1px solid #21262d}
h1{font-size:15px;margin:0;font-weight:600}
.sub{color:#7d8590;font-size:12px}
main{padding:18px}
pre{margin:0;white-space:pre-wrap;word-break:break-word;font:13px/1.55 ui-monospace,Menlo,Consolas,monospace}
table{border-collapse:collapse;font-size:13px}
td,th{border:1px solid #21262d;padding:6px 10px;text-align:left}
th{background:#161b22;color:#9aa4af}
img,video{max-width:100%;max-height:calc(100vh - 120px);display:block;margin:0 auto;background:#000}
audio{width:100%}
.note{color:#7d8590;padding:40px;text-align:center}
a{color:#7aa2ff}\n.pager{margin-bottom:14px;display:flex;gap:8px;align-items:center;font-size:13px}\n.pg{padding:4px 10px;border-radius:8px;background:#161b22;border:1px solid #21262d;text-decoration:none}\n.pg.off{color:#4b5563}\n.pg.cur{background:#1f6feb;border-color:#1f6feb;color:#fff}
"""


def _preview_kind(name: str) -> str:
    n = (name or "").lower()
    if n.endswith((".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".svg")): return "image"
    if n.endswith((".mp4", ".mkv", ".webm", ".mov", ".m4v", ".avi")): return "video"
    if n.endswith((".mp3", ".wav", ".flac", ".m4a", ".ogg", ".aac")): return "audio"
    if n.endswith((".csv", ".tsv")): return "csv"
    if n.endswith((".xlsx", ".xls")): return "excel"
    if n.endswith((".txt", ".md", ".log", ".json", ".yml", ".yaml", ".xml", ".ini", ".conf")): return "text"
    if n.endswith((".py", ".js", ".ts", ".java", ".c", ".h", ".cpp", ".go", ".rs", ".sh", ".sql", ".html", ".css")): return "code"
    if n.endswith((".ppt", ".pptx", ".doc", ".docx", ".pdf")): return "office"
    return "other"


def _read_head(path: Path, limit: int = 262144) -> str:
    try:
        with open(path, "rb") as f:
            return f.read(limit).decode("utf-8", errors="replace")
    except Exception:
        return ""


def _pager(path: str, mirror: int, page: int, pages: int) -> str:
    if pages <= 1:
        return '<div class="pager">共 1 页</div>'
    def link(p, label, disabled=False):
        if disabled:
            return '<span class="pg off">%s</span>' % label
        return ('<a class="pg" href="/preview?path=%s%s&page=%d">%s</a>'
                % (quote(path), "&mirror=1" if mirror else "", p, label))
    return ('<div class="pager">%s %s <span class="pg cur">第 %d / %d 页</span> %s %s</div>'
            % (link(1, "« 首页", page <= 1), link(page - 1, "‹ 上一页", page <= 1),
               page, pages, link(page + 1, "下一页 ›", page >= pages),
               link(pages, "末页 »", page >= pages)))


def _fetch_bytes(path: str, mirror: int, limit: int = 0):
    if mirror:
        with urllib.request.urlopen(PEER_URL + "/download?path=" + quote(path), timeout=60) as r:
            return r.read(limit) if limit else r.read()
    with open(safe(path), "rb") as fh:
        return fh.read(limit) if limit else fh.read()


@app.get("/preview", response_class=HTMLResponse)
async def preview(path: str = "", mirror: int = 0, page: int = 1):
    name = os.path.basename(path)
    kind = _preview_kind(name)
    dl = "/download?path=" + quote(path) + ("&mirror=1" if mirror else "")
    page = max(1, page)
    head = ('<header><h1>%s</h1><span class="sub">%s · %s</span>'
            '<span style="margin-left:auto"><a href="%s">下载</a></span></header>'
            % (html.escape(name), "对端" if mirror else "本机", kind, dl))
    pager = ""

    if kind in ("image", "video", "audio"):
        tag = {"image": "img", "video": "video controls", "audio": "audio controls"}[kind]
        body = '<%s src="%s"></%s>' % (tag, dl, tag.split()[0])

    elif kind in ("text", "code"):
        PAGE_LINES = 400
        try:
            text = _fetch_bytes(path, mirror, limit=4 * 1024 * 1024).decode("utf-8", errors="replace")
        except Exception as exc:
            text = "读取失败：%s" % exc
        lines = text.splitlines()
        pages = max(1, (len(lines) + PAGE_LINES - 1) // PAGE_LINES)
        page = min(page, pages)
        chunk = lines[(page - 1) * PAGE_LINES: page * PAGE_LINES]
        body = "<pre>%s</pre>" % html.escape("\n".join(chunk))
        pager = _pager(path, mirror, page, pages)

    elif kind == "csv":
        PAGE_ROWS = 100
        rows = []
        try:
            import csv as _csv
            import io as _io
            raw = _fetch_bytes(path, mirror, limit=8 * 1024 * 1024).decode("utf-8", errors="replace")
            rows = list(_csv.reader(_io.StringIO(raw)))
        except Exception as exc:
            rows = [["读取失败", str(exc)]]
        header, data = (rows[0], rows[1:]) if rows else ([], [])
        pages = max(1, (len(data) + PAGE_ROWS - 1) // PAGE_ROWS)
        page = min(page, pages)
        chunk = data[(page - 1) * PAGE_ROWS: page * PAGE_ROWS]
        body = "<table>"
        if header:
            body += "<tr>" + "".join("<th>%s</th>" % html.escape(c) for c in header) + "</tr>"
        for row in chunk:
            body += "<tr>" + "".join("<td>%s</td>" % html.escape(c) for c in row) + "</tr>"
        body += "</table>"
        pager = _pager(path, mirror, page, pages)

    elif kind == "excel":
        PAGE_ROWS = 100
        rows, note = [], ""
        try:
            import openpyxl
            import io as _io
            data = _fetch_bytes(path, mirror, limit=32 * 1024 * 1024)
            wb = openpyxl.load_workbook(_io.BytesIO(data), read_only=True)
            ws = wb.active
            for row in ws.iter_rows(values_only=True):
                rows.append(["" if c is None else str(c) for c in row])
        except ImportError:
            note = "服务端未安装 openpyxl，无法内嵌预览表格；请下载后查看。"
        except Exception as exc:
            note = "解析失败：%s" % exc
        if rows:
            header, data = rows[0], rows[1:]
            pages = max(1, (len(data) + PAGE_ROWS - 1) // PAGE_ROWS)
            page = min(page, pages)
            chunk = data[(page - 1) * PAGE_ROWS: page * PAGE_ROWS]
            body = "<table><tr>" + "".join("<th>%s</th>" % html.escape(c) for c in header) + "</tr>"
            for row in chunk:
                body += "<tr>" + "".join("<td>%s</td>" % html.escape(c) for c in row) + "</tr>"
            body += "</table>"
            pager = _pager(path, mirror, page, pages)
        else:
            body = '<div class="note">%s<br><br><a href="%s">下载 %s</a></div>' % (
                html.escape(note or "没有可显示的内容"), dl, html.escape(name))

    elif kind == "office":
        fallback = ('<div class="note">这类 Office 文档暂不做内嵌预览<br><br>'
                    '<a href="%s">下载 %s</a></div>' % (dl, html.escape(name)))
        if name.lower().endswith((".ppt", ".pptx")):
            PAGE_SLIDES = 15
            try:
                from pptx import Presentation
                import io as _io
                prs = Presentation(_io.BytesIO(_fetch_bytes(path, mirror, limit=64 * 1024 * 1024)))
                slides = list(prs.slides)
                pages = max(1, (len(slides) + PAGE_SLIDES - 1) // PAGE_SLIDES)
                page = min(page, pages)
                part = slides[(page - 1) * PAGE_SLIDES: page * PAGE_SLIDES]
                out = []
                for i, slide in enumerate(part, (page - 1) * PAGE_SLIDES + 1):
                    texts = [sh.text for sh in slide.shapes
                             if getattr(sh, "has_text_frame", False) and (sh.text or "").strip()]
                    out.append("<h3>第 %d 页</h3><pre>%s</pre>"
                               % (i, html.escape("\n".join(texts) or "（无文字）")))
                body = "".join(out) or '<div class="note">这份 PPT 没有可提取的文字</div>'
                pager = _pager(path, mirror, page, pages)
            except ImportError:
                body = fallback
            except Exception as exc:
                body = '<div class="note">解析失败：%s<br><br><a href="%s">下载</a></div>' % (
                    html.escape(str(exc)), dl)
        else:
            body = fallback

    else:
        body = ('<div class="note">这个类型没有预览<br><br><a href="%s">下载 %s</a></div>'
                % (dl, html.escape(name)))

    return HTMLResponse('<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">'
                        '<meta name="viewport" content="width=device-width,initial-scale=1">'
                        '<title>%s</title><style>%s</style></head><body>%s<main>%s%s</main></body></html>'
                        % (html.escape(name), PREVIEW_CSS, head, pager, body))

@app.get("/download")
async def download(path: str = "", mirror: int = 0):
    if mirror and PEER_URL:
        from fastapi.responses import StreamingResponse
        upstream = urllib.request.urlopen(PEER_URL + "/download?path=" + quote(path), timeout=60)
        return StreamingResponse(upstream, media_type="application/octet-stream",
                                 headers={"Content-Disposition": 'attachment; filename="%s"' % os.path.basename(path)})
    p = safe(path)
    if not p.is_file():
        return JSONResponse({"ok": False, "error": "不是文件"}, status_code=404)
    return FileResponse(str(p), filename=p.name)


@app.get("/health")
async def health():
    return {"ok": True, "role": ROLE, "peer": PEER_URL,
            "files": sum(1 for _ in BASE.rglob("*"))}


PAGE = r"""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>P2P 文件隧道 · __ROLE__</title>
<style>
 body{margin:0;font:15px/1.6 -apple-system,"PingFang SC","Microsoft YaHei",sans-serif;background:#0d1117;color:#e6edf3}
 header{padding:14px 22px;border-bottom:1px solid #21262d;display:flex;gap:14px;align-items:center}
 h1{font-size:16px;margin:0}.sub{color:#7d8590;font-size:13px}
 main{max-width:1080px;margin:0 auto;padding:20px}
 .panel{background:#161b22;border:1px solid #21262d;border-radius:12px;padding:16px;margin-bottom:18px}
 .panel h2{font-size:14px;margin:0 0 12px;color:#9aa4af;font-weight:600}
 .drop{border:2px dashed #30363d;border-radius:14px;padding:38px 20px;text-align:center;color:#8b98a8;
       transition:.15s;cursor:pointer}
 .drop.hot{border-color:#4d6bfe;background:#101a2e;color:#c8d4e6}
 .drop b{color:#e6edf3}
 table{width:100%;border-collapse:collapse}
 th,td{text-align:left;padding:8px 10px;border-bottom:1px solid #21262d;font-size:14px}
 th{color:#7d8590;font-weight:500} tr:hover td{background:#10161f}
 .tag{display:inline-block;padding:1px 8px;border-radius:999px;background:#1f2a3a;color:#7aa2ff;font-size:12px}
 .bar{height:6px;background:#21262d;border-radius:3px;overflow:hidden;margin-top:6px}
 .bar>i{display:block;height:100%;background:linear-gradient(90deg,#4d6bfe,#7aa2ff)}
 .meta{color:#7d8590;font-size:12px} a{color:#7aa2ff;text-decoration:none}
 button{padding:6px 12px;border-radius:8px;border:0;background:#8b2c2c;color:#fff;font-size:13px;cursor:pointer}
</style></head><body>
<header><h1>🔗 P2P 文件隧道</h1><span class="sub">本机 __ROLE__ · 对端 <b>__PEER__</b></span></header>
<main>
 <div class="panel">
  <h2>拖进来直接发送（文件夹自动压缩；也支持 Ctrl+V 粘贴后确认）</h2>
  <div class="drop" id="drop">
    <div><b>拖文件 / 文件夹到这里</b></div>
    <div class="meta" style="margin-top:6px">文件夹会先压成 zip 再传，对端只保留压缩包 · 单击这里也可以选择文件</div>
  </div>
  <input type="file" id="picker" multiple style="display:none">
  <div id="status" class="meta" style="margin-top:10px"></div>
  <div id="transfers" style="margin-top:12px"></div>
 </div>
 <div class="panel">
  <h2>文件管理 <span class="meta" id="crumb"></span></h2>
  <table><thead><tr><th>名称</th><th>大小</th><th>修改</th><th></th></tr></thead>
  <tbody id="files"></tbody></table>
 </div>
</main>
<script>
var cur = "";
function fmt(n){ if(n>1048576) return (n/1048576).toFixed(1)+" MB"; if(n>1024) return (n/1024).toFixed(0)+" KB"; return n+" B"; }
function ts(s){ return new Date(s*1000).toLocaleString(); }
var drop = document.getElementById("drop");
var picker = document.getElementById("picker");
function status(msg, bad){ var el=document.getElementById("status"); if(!el) return; el.textContent=msg; el.style.color = bad? "#ff7b72" : "#7d8590"; }
function go(p){ cur=p; walk(); }

function walk(){
  fetch("/api/list_merged?path="+encodeURIComponent(cur)).then(function(r){return r.json();}).then(function(d){
    document.getElementById("crumb").textContent = " /" + (d.path||"") + (d.peer_ok===false? "（对端离线）" : "");
    var tb = document.getElementById("files"); tb.innerHTML = "";
    if(d.parent!==null && d.parent!==undefined){
      var up=document.createElement("tr");
      up.innerHTML = '<td colspan="4"><a href="#" onclick="go(\''+d.parent+'\');return false">⬆ 上级目录</a></td>';
      tb.appendChild(up);
    }
    (d.items||[]).forEach(function(it){
      var peer = (it.where === "peer");
      var tr = document.createElement("tr");
      var nm = it.dir ? '<a href="#" onclick="go(\''+it.path+'\');return false">📁 '+it.name+'</a>'
        : '<a target="_blank" href="/preview?path='+encodeURIComponent(it.path)+(peer?"&mirror=1":"")+'">📄 '+it.name+'</a>';
      var dl = it.dir ? "" : '<a href="/download?path='+encodeURIComponent(it.path)+(peer?"&mirror=1":"")+'">下载</a>';
      tr.innerHTML = '<td>'+nm+' <span class="tag">'+(peer?"对端":"本机")+'</span></td>'
        + '<td>'+(it.dir?"-":fmt(it.size))+'</td><td class="meta">'+ts(it.mtime)+'</td>'
        + '<td>'+dl+' <button onclick="del(\''+it.path+'\','+peer+')">删除</button></td>';
      tb.appendChild(tr);
    });
  }).catch(function(e){ status("列目录失败："+e, true); });
}

function del(p, mirror){
  if(!confirm("删除 "+p+" ?")) return;
  fetch("/api/delete",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({path:p, mirror:mirror?1:0})})
    .then(function(){ walk(); });
}

function sendFiles(files){
  if(!files || !files.length){ status("没拿到文件", true); return Promise.resolve(); }
  var chain = Promise.resolve();
  Array.prototype.forEach.call(files, function(f){
    chain = chain.then(function(){
      status("上传 "+f.name+" …");
      var fd = new FormData(); fd.append("path", cur); fd.append("file", f, f.name);
      return fetch("/api/upload",{method:"POST",body:fd}).then(function(r){
        if(!r.ok){ status("上传失败 "+f.name+"：HTTP "+r.status, true); return null; }
        var rel = (cur? cur+"/" : "") + f.name;
        return fetch("/api/send",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({path:rel})})
          .then(function(){ status("已发送 "+f.name); });
      }).catch(function(e){ status("上传失败 "+f.name+"："+e, true); });
    });
  });
  return chain.then(function(){ walk(); poll(); });
}

function sendFolderFiles(files, rootName){
  var fd = new FormData();
  Array.prototype.forEach.call(files, function(f){ fd.append("files", f, f.__rel || (rootName+"/"+f.name)); });
  fd.append("deliver","1");
  status("压缩并发送 "+rootName+" …");
  return fetch("/api/upload_folder",{method:"POST",body:fd}).then(function(r){ return r.json(); }).then(function(d){
    if(!d.ok) status("发送失败："+d.error, true);
    else status("已压缩 "+d.zip+"（"+fmt(d.size)+"）并发送");
    walk(); poll();
  }).catch(function(e){ status("发送失败："+e, true); });
}

function readEntries(reader){ return new Promise(function(res,rej){ reader.readEntries(res,rej); }); }

function walkEntry(entry, prefix, out){
  if(entry.isFile){ out.push({entry:entry, rel: prefix + entry.name}); return Promise.resolve(); }
  if(!entry.isDirectory) return Promise.resolve();
  var reader = entry.createReader();
  var loop = function(){
    return readEntries(reader).then(function(batch){
      if(!batch.length) return;
      var p = Promise.resolve();
      batch.forEach(function(e){ p = p.then(function(){ return walkEntry(e, prefix + entry.name + "/", out); }); });
      return p.then(loop);
    });
  };
  return loop();
}

function fileOf(en){ return new Promise(function(res){ en.file(res, function(){ res(null); }); }); }

function handleDrop(dt){
  var plain = Array.prototype.slice.call(dt.files || []);
  var entries = [];
  Array.prototype.forEach.call(dt.items || [], function(it){
    var en = it.webkitGetAsEntry && it.webkitGetAsEntry();
    if(en) entries.push(en);
  });
  if(!entries.length) return sendFiles(plain);

  var dirs = [], files = [];
  var p = Promise.resolve();
  entries.forEach(function(en){
    p = p.then(function(){
      if(en.isDirectory){
        var out = [];
        return walkEntry(en, "", out).then(function(){ dirs.push({root: en.name, items: out}); });
      }
      files.push(en);
    });
  });
  return p.then(function(){
    var q = Promise.resolve();
    dirs.forEach(function(d){
      q = q.then(function(){
        var list = [];
        var r = Promise.resolve();
        d.items.forEach(function(x){
          r = r.then(function(){ return fileOf(x.entry).then(function(f){ if(f){ f.__rel = x.rel; list.push(f); } }); });
        });
        return r.then(function(){ return sendFolderFiles(list, d.root); });
      });
    });
    return q;
  }).then(function(){
    var list = [];
    var r = Promise.resolve();
    files.forEach(function(en){ r = r.then(function(){ return fileOf(en).then(function(f){ if(f) list.push(f); }); }); });
    return r.then(function(){ return sendFiles(list); });
  });
}

drop.addEventListener("dragover", function(e){ e.preventDefault(); drop.classList.add("hot"); });
drop.addEventListener("dragleave", function(){ drop.classList.remove("hot"); });
drop.addEventListener("drop", function(e){
  e.preventDefault(); drop.classList.remove("hot");
  status("正在处理拖入内容…");
  handleDrop(e.dataTransfer).catch(function(err){ status("拖拽处理失败："+err, true); });
});
drop.addEventListener("click", function(){ picker.click(); });
picker.addEventListener("change", function(){
  var fs = Array.prototype.slice.call(picker.files);
  picker.value = "";
  sendFiles(fs);
});

document.addEventListener("paste", function(e){
  var files = Array.prototype.slice.call((e.clipboardData && e.clipboardData.files) || []);
  if(!files.length) return;
  e.preventDefault();
  var names = files.map(function(f){ return f.name || "粘贴内容"; }).join("、");
  if(!confirm("发往对端：\n"+names+"\n\n确认发送？")) return;
  var list = files.map(function(f,i){
    return f.name ? f : new File([f], "paste-"+Date.now()+"-"+i+".png", {type: f.type || "image/png"});
  });
  sendFiles(list);
});

function poll(){
  fetch("/api/transfers").then(function(r){ return r.json(); }).then(function(d){
    var box = document.getElementById("transfers"); box.innerHTML = "";
    (d.items||[]).forEach(function(t){
      var pct = t.size ? Math.min(100, Math.round(t.sent*100/t.size)) : 0;
      var el = document.createElement("div"); el.className = "meta";
      var retry = ((t.state==="error"||t.state==="paused"||t.state==="cancelled") && t.direction==="out")
        ? ' <a href="#" onclick="resume(\''+t.id+'\');return false">重试/续传</a>' : "";
      el.innerHTML = '<div>'+(t.direction==="in"?"⬇ 接收":"⬆ 发送")+' '+t.name+' · '+fmt(t.sent)+' / '+fmt(t.size)
        + ' · <span class="tag">'+t.state+'</span>'+(t.attempts? ' 第'+t.attempts+'次':'')+' '+(t.error||'')+retry+'</div>'
        + '<div class="bar"><i style="width:'+pct+'%"></i></div>';
      box.appendChild(el);
    });
  }).catch(function(){});
}
function resume(id){
  fetch("/api/resume",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({id:id})})
    .then(function(){ poll(); });
}
walk(); poll(); setInterval(poll, 1500);
</script></body></html>"""

@app.get("/", response_class=HTMLResponse)
async def index():
    html = PAGE.replace("__ROLE__", ROLE).replace("__PEER__", PEER_URL or "（未配置）")
    return HTMLResponse(html)


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=PORT)
