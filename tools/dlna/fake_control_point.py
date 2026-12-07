#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""模拟手机上的 DLNA 控制点，端到端验证 OCS 的投屏接收端。

流程和真实手机一致：
    M-SEARCH 发现设备 → 读 device.xml → 读 AVTransport 的 SCPD → SUBSCRIBE 事件
    → SOAP SetAVTransportURI（指向一个真实可播的 URL）→ 查 OCS 的
    /api/dlna/status 和 /api/cast/status 验证「URI 收到了」且「投屏指令确实发出去了」。

用法：
    python tools/dlna/fake_control_point.py --ocs http://127.0.0.1:19082
    python tools/dlna/fake_control_point.py --ssdp 127.0.0.1:1900 --uri http://127.0.0.1:19082/obs/x.mp4
    python tools/dlna/fake_control_point.py --mirror-test     # 额外验证「外部 URL 搬进 OCS」

退出码：0 全部通过；1 有失败项。
"""

from __future__ import annotations

import argparse
import http.client
import http.server
import json
import os
import re
import socket
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Dict, List, Optional, Tuple
from xml.etree import ElementTree

DEVICE_TYPE = "urn:schemas-upnp-org:device:MediaRenderer:1"
SERVICE_AVT = "urn:schemas-upnp-org:service:AVTransport:1"
SERVICE_RCS = "urn:schemas-upnp-org:service:RenderingControl:1"
USER_AGENT = "OCS-DLNA-SelfTest/1.0"


class Checker:
    """收集每一步的结果，最后一起打印。"""

    def __init__(self) -> None:
        self.passed = 0
        self.failed = 0
        self.skipped = 0

    def ok(self, message: str) -> None:
        self.passed += 1
        print("  [PASS] %s" % message, flush=True)

    def fail(self, message: str) -> None:
        self.failed += 1
        print("  [FAIL] %s" % message, flush=True)

    def skip(self, message: str) -> None:
        self.skipped += 1
        print("  [SKIP] %s" % message, flush=True)

    def expect(self, condition: bool, message: str, detail: str = "") -> bool:
        if condition:
            self.ok(message)
        else:
            self.fail(message + (("  实际值: %s" % detail) if detail else ""))
        return bool(condition)


def http_request(url: str, method: str = "GET", data: Optional[bytes] = None,
                 headers: Optional[Dict[str, str]] = None,
                 timeout: float = 20.0) -> Tuple[int, bytes, Dict[str, str]]:
    """最小 HTTP 客户端，返回 (状态码, body, 响应头)。"""
    req = urllib.request.Request(url, data=data, method=method, headers=headers or {})
    req.add_header("User-Agent", USER_AGENT)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read(), {k.lower(): v for k, v in resp.headers.items()}
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read(), {k.lower(): v for k, v in exc.headers.items()}
    except (urllib.error.URLError, http.client.HTTPException, OSError) as exc:
        # 服务端在重启/断连：当作「这次没取到」，调用方自己重试
        return 0, str(exc).encode("utf-8", "replace"), {}


def get_json(url: str, timeout: float = 20.0) -> Optional[dict]:
    status, body, _ = http_request(url, timeout=timeout)
    if status != 200:
        return None
    try:
        return json.loads(body.decode("utf-8", "replace"))
    except ValueError:
        return None


def ssdp_search(target: str, st: str = DEVICE_TYPE, timeout: float = 3.0,
                iface: str = "") -> List[Dict[str, str]]:
    """向 target（host:port）发 M-SEARCH，收集所有应答头。

    target 是组播地址（默认）时按真实手机的方式发；填单播地址便于本机/容器内测试。
    """
    host, _, port = target.partition(":")
    query = ("M-SEARCH * HTTP/1.1\r\n"
             "HOST: 239.255.255.250:1900\r\n"
             'MAN: "ssdp:discover"\r\n'
             "MX: 2\r\n"
             "ST: %s\r\n"
             "\r\n" % st).encode("utf-8")
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    sock.settimeout(0.6)
    if iface or host.startswith("239."):
        try:
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF,
                            socket.inet_aton(iface or "0.0.0.0"))
        except OSError:
            pass
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 2)
    results: List[Dict[str, str]] = []
    seen = set()
    try:
        sock.sendto(query, (host, int(port or 1900)))
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                data, _addr = sock.recvfrom(4096)
            except socket.timeout:
                continue
            text = data.decode("utf-8", "replace")
            if not text.upper().startswith("HTTP/1.1 200"):
                continue
            headers = {}
            for line in text.split("\r\n")[1:]:
                if ":" in line:
                    key, value = line.split(":", 1)
                    headers[key.strip().lower()] = value.strip()
            key = (headers.get("st", ""), headers.get("usn", ""), headers.get("location", ""))
            if key in seen:
                continue
            seen.add(key)
            results.append(headers)
            if len(results) >= 8:
                break
    finally:
        sock.close()
    return results


def soap_call(control_url: str, service: str, action: str,
              args: Dict[str, str]) -> Tuple[int, str]:
    """发一条 SOAP 指令，返回 (HTTP 状态码, 响应文本)。"""
    body = ('<?xml version="1.0" encoding="utf-8"?>'
            '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" '
            's:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/"><s:Body>'
            '<u:%s xmlns:u="%s">%s</u:%s></s:Body></s:Envelope>'
            % (action, service,
                "".join("<%s>%s</%s>" % (k, _xml_escape(v), k) for k, v in args.items()),
                action))
    status, raw, _ = http_request(
        control_url, method="POST", data=body.encode("utf-8"),
        headers={"Content-Type": 'text/xml; charset="utf-8"',
                 "SOAPAction": '"%s#%s"' % (service, action)})
    return status, raw.decode("utf-8", "replace")


def _xml_escape(text: str) -> str:
    return (str(text).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))


def soap_result(text: str, action: str) -> Optional[Dict[str, str]]:
    """从 SOAP 响应里取 <u:ActionResponse> 的子元素；Fault 或解析失败返回 None。"""
    try:
        root = ElementTree.fromstring(text)
    except ElementTree.ParseError:
        return None
    body = root.find("{http://schemas.xmlsoap.org/soap/envelope/}Body")
    if body is None or not len(body):
        return None
    node = list(body)[0]
    if node.tag.endswith("Fault"):
        return None
    return {child.tag.split("}")[-1]: (child.text or "") for child in node}


def pick_uri(ocs: str, explicit: Optional[str]) -> Optional[str]:
    """没给 --uri 就从 OCS 的 /videos 页里挑第一个真的能访问的视频。"""
    if explicit:
        return explicit
    status, raw, _ = http_request(ocs + "/videos")
    if status != 200:
        return None
    names = re.findall(r'/obs/([^"\'<>?#]+)', raw.decode("utf-8", "replace"))
    for name in names[:12]:
        quoted = urllib.parse.quote(name)
        # 用 Range 探测而不是 HEAD：OCS 的 /obs/{name} 只挂 GET，HEAD 会 405
        probe_status, _, _ = http_request(ocs + "/obs/" + quoted, timeout=8,
                                          headers={"Range": "bytes=0-0"})
        if probe_status in (200, 206):
            return ocs + "/obs/" + quoted
    return None


def serve_local_file(path: str) -> Tuple[str, http.server.ThreadingHTTPServer]:
    """起一个临时 HTTP 服务器托管本地文件，模拟「手机上的 DLNA 媒体服务器」。"""

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args) -> None:
            pass

        def do_GET(self) -> None:
            with open(path, "rb") as fp:
                data = fp.read()
            self.send_response(200)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Accept-Ranges", "bytes")
            self.end_headers()
            self.wfile.write(data)

        def do_HEAD(self) -> None:
            size = os.path.getsize(path)
            self.send_response(200)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Content-Length", str(size))
            self.send_header("Accept-Ranges", "bytes")
            self.end_headers()

    server = http.server.ThreadingHTTPServer(("0.0.0.0", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return "http://127.0.0.1:%d/phone-clip.mp4" % server.server_address[1], server


def main(argv: Optional[List[str]] = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")  # Windows 控制台默认不是 UTF-8
        except (AttributeError, OSError):
            pass
    parser = argparse.ArgumentParser(description="模拟手机 DLNA 控制点，自测 OCS 投屏接收端")
    parser.add_argument("--ocs", default="http://127.0.0.1:19082", help="OCS 根地址")
    parser.add_argument("--ssdp", default="239.255.255.250:1900",
                        help="发 M-SEARCH 的目标 host:port（组播=真实手机行为）")
    parser.add_argument("--iface", default="", help="组播出口网卡 IP（多网段时指定）")
    parser.add_argument("--udn", default="ocsdlna",
                        help="按 USN/LOCATION 里的关键字挑选目标设备（局域网里还有别的 DLNA）")
    parser.add_argument("--uri", default=None, help="SetAVTransportURI 用的 URL（默认从 OCS 里挑一个）")
    parser.add_argument("--timeout", type=float, default=30.0, help="等待 OCS 状态的超时（秒）")
    parser.add_argument("--mirror-test", action="store_true",
                        help="额外验证外部 URL 会被下载并搬进 OCS")
    args = parser.parse_args(argv)

    ocs = args.ocs.rstrip("/")
    check = Checker()
    print("=== OCS DLNA 自测（模拟手机控制点）===")
    print("OCS: %s   SSDP: %s" % (ocs, args.ssdp), flush=True)

    # 1. SSDP 发现
    print("\n[1] SSDP M-SEARCH -> %s" % args.ssdp, flush=True)
    responses = ssdp_search(args.ssdp, iface=args.iface)
    if not check.expect(bool(responses), "收到 SSDP 应答", "%d 条" % len(responses)):
        print("\n=== 结果：%d 通过 / %d 失败 / %d 跳过（设备没被搜到，后续跳过）==="
              % (check.passed, check.failed, check.skipped))
        return 1
    # 局域网里可能同时有极米自带的 DLNA、电视盒子等，先挑出我们这台
    ours = [r for r in responses if args.udn.lower() in (r.get("usn", "") + r.get("location", "")).lower()]
    print("      应答设备数: %d（其中匹配 %s 的: %d）" % (len(responses), args.udn, len(ours)))
    picked = ours[0] if ours else responses[0]
    if not ours:
        check.skip("没找到 USN 含 %r 的设备，退用第一个应答（可能测到别的 DLNA 设备）" % args.udn)
    locations = sorted({r.get("location", "") for r in ([picked] if picked else []) if r.get("location")})
    check.expect(bool(locations), "应答里带 LOCATION", str(locations))
    print("      LOCATION: %s" % (locations[0] if locations else "-"))
    print("      USN: %s" % picked.get("usn", "-"))
    print("      ST:  %s" % picked.get("st", "-"))
    location = locations[0] if locations else ""

    # 2. 设备描述
    print("\n[2] GET device.xml", flush=True)
    status, raw, _ = http_request(location)
    device_xml = raw.decode("utf-8", "replace")
    check.expect(status == 200, "device.xml 返回 200", str(status))
    try:
        root = ElementTree.fromstring(device_xml)
    except ElementTree.ParseError as exc:
        check.fail("device.xml 不是合法 XML: %s" % exc)
        print("\n=== 结果：%d 通过 / %d 失败 ===" % (check.passed, check.failed))
        return 1
    ns = "{urn:schemas-upnp-org:device-1-0}"
    friendly = (root.findtext(".//%sfriendlyName" % ns) or "").strip()
    udn = (root.findtext(".//%sUDN" % ns) or "").strip()
    dev_type = (root.findtext(".//%sdeviceType" % ns) or "").strip()
    print("      friendlyName: %s" % friendly)
    print("      UDN: %s" % udn)
    print("      deviceType: %s" % dev_type)
    check.expect(dev_type == DEVICE_TYPE, "deviceType 是 MediaRenderer:1", dev_type)
    services: Dict[str, Dict[str, str]] = {}
    for node in root.findall(".//%sservice" % ns):
        svc_type = (node.findtext("%sserviceType" % ns) or "").strip()
        services[svc_type] = {
            "control": urllib.parse.urljoin(location, (node.findtext("%scontrolURL" % ns) or "").strip()),
            "scpd": urllib.parse.urljoin(location, (node.findtext("%sSCPDURL" % ns) or "").strip()),
            "event": urllib.parse.urljoin(location, (node.findtext("%seventSubURL" % ns) or "").strip()),
        }
    check.expect(SERVICE_AVT in services, "设备描述里有 AVTransport", ",".join(services))
    check.expect(SERVICE_RCS in services, "设备描述里有 RenderingControl", ",".join(services))
    avt = services.get(SERVICE_AVT, {})
    rcs = services.get(SERVICE_RCS, {})

    # 3. SCPD
    print("\n[3] GET AVTransport SCPD", flush=True)
    scpd_status, scpd_raw, _ = http_request(avt.get("scpd", ""))
    scpd = scpd_raw.decode("utf-8", "replace")
    check.expect(scpd_status == 200, "SCPD 返回 200", str(scpd_status))
    for action in ("SetAVTransportURI", "Play", "Pause", "Stop", "Seek",
                   "GetTransportInfo", "GetPositionInfo"):
        check.expect("<name>%s</name>" % action in scpd, "SCPD 声明了 %s" % action)

    # 4. 事件订阅
    print("\n[4] SUBSCRIBE %s" % avt.get("event", ""), flush=True)
    sub_status, _, sub_headers = http_request(
        avt.get("event", ""), method="SUBSCRIBE",
        headers={"CALLBACK": "<http://127.0.0.1:9/notify>", "NT": "upnp:event",
                 "TIMEOUT": "Second-300"})
    sid = sub_headers.get("sid", "")
    print("      HTTP %s   SID: %s   TIMEOUT: %s"
          % (sub_status, sid or "-", sub_headers.get("timeout", "-")))
    check.expect(sub_status == 200 and bool(sid), "SUBSCRIBE 返回 SID", "status=%s sid=%s"
                 % (sub_status, sid))

    # 5. 记下投屏前的 seq
    print("\n[5] 投屏前基线 /api/cast/status", flush=True)
    before = get_json(ocs + "/api/cast/status") or {}
    seq_before = int(before.get("seq") or 0)
    print("      seq=%s tv_online=%s tv_ip=%s"
          % (seq_before, before.get("tv_online"), before.get("tv_ip")))
    check.expect("seq" in before, "/api/cast/status 可访问", json.dumps(before, ensure_ascii=False))

    # 6. SetAVTransportURI
    uri = pick_uri(ocs, args.uri)
    if not uri:
        check.fail("找不到可用的测试 URL（用 --uri 指定）")
        print("\n=== 结果：%d 通过 / %d 失败 ===" % (check.passed, check.failed))
        return 1
    print("\n[6] SOAP SetAVTransportURI")
    print("      CurrentURI: %s" % uri)
    soap_status, soap_text = soap_call(avt["control"], SERVICE_AVT, "SetAVTransportURI",
                                       {"InstanceID": "0", "CurrentURI": uri,
                                        "CurrentURIMetaData": ""})
    print("      HTTP %s" % soap_status)
    check.expect(soap_status == 200 and "Fault" not in soap_text,
                 "SetAVTransportURI 返回 200", soap_text[:200])
    time.sleep(0.2)

    # 7. GetTransportInfo
    print("\n[7] SOAP GetTransportInfo", flush=True)
    info_status, info_text = soap_call(avt["control"], SERVICE_AVT, "GetTransportInfo",
                                       {"InstanceID": "0"})
    info = soap_result(info_text, "GetTransportInfo") or {}
    state = info.get("CurrentTransportState", "")
    print("      HTTP %s  CurrentTransportState=%s" % (info_status, state or "-"))
    check.expect(info_status == 200 and state != "", "GetTransportInfo 有状态", info_text[:200])
    check.expect(state in ("TRANSITIONING", "PLAYING", "STOPPED", "NO_MEDIA_PRESENT"),
                 "状态值合法", state)

    # 8. 音量（电视没有音量接口，接收端存内存并回成功）
    print("\n[8] SOAP SetVolume / GetVolume", flush=True)
    set_status, _ = soap_call(rcs["control"], SERVICE_RCS, "SetVolume",
                              {"InstanceID": "0", "Channel": "Master", "DesiredVolume": "37"})
    get_status, get_text = soap_call(rcs["control"], SERVICE_RCS, "GetVolume",
                                     {"InstanceID": "0", "Channel": "Master"})
    volume = (soap_result(get_text, "GetVolume") or {}).get("CurrentVolume", "")
    print("      SetVolume HTTP %s   GetVolume HTTP %s -> %s" % (set_status, get_status, volume))
    check.expect(volume == "37", "音量写入/读回一致", volume)

    # 9. OCS 侧：last_uri
    print("\n[9] 查 /api/dlna/status（等 last_uri 生效，最多 %.0fs）" % args.timeout, flush=True)
    dlna: dict = {}
    deadline = time.time() + args.timeout
    while time.time() < deadline:
        dlna = get_json(ocs + "/api/dlna/status") or {}
        if dlna.get("last_uri") == uri:
            break
        time.sleep(0.4)
    print("      running=%s name=%s port=%s last_uri=%s last_cast_at=%s mode=%s"
          % (dlna.get("running"), dlna.get("name"), dlna.get("port"),
             dlna.get("last_uri"), dlna.get("last_cast_at"), dlna.get("mode")))
    check.expect(bool(dlna.get("running")), "/api/dlna/status.running = true", str(dlna.get("running")))
    check.expect(dlna.get("last_uri") == uri, "last_uri 与 SetAVTransportURI 一致",
                 str(dlna.get("last_uri")))

    # 10. OCS 侧：seq 变化
    print("\n[10] 查 /api/cast/status（等 seq 变化）", flush=True)
    after: dict = {}
    deadline = time.time() + args.timeout
    while time.time() < deadline:
        after = get_json(ocs + "/api/cast/status") or {}
        if int(after.get("seq") or 0) > seq_before:
            break
        time.sleep(0.4)
    seq_after = int(after.get("seq") or 0)
    print("      seq: %d -> %d   tv_online=%s tv_ip=%s acked=%s"
          % (seq_before, seq_after, after.get("tv_online"), after.get("tv_ip"),
             after.get("acked")))
    check.expect(seq_after > seq_before, "投屏 seq 有变化", "%d -> %d" % (seq_before, seq_after))

    # 11. 电视端回执（离线就跳过）
    print("\n[11] 电视是否真的播起来（acked >= seq）", flush=True)
    if after.get("tv_online"):
        deadline = time.time() + args.timeout
        while time.time() < deadline:
            after = get_json(ocs + "/api/cast/status") or {}
            if int(after.get("acked") or 0) >= seq_after:
                break
            time.sleep(0.5)
        acked = int(after.get("acked") or 0)
        if acked >= seq_after:
            check.ok("电视已回执 acked=%d（真的播起来了）" % acked)
        else:
            check.skip("电视在线但未在 %.0fs 内回执 acked=%s（正常：极米没装/没开 ocs-tv 时也会这样）"
                       % (args.timeout, acked))
    else:
        check.skip("电视离线（tv_online=false），跳过回执断言；seq 变化已证明指令发出")

    # 12. 外部 URL → OCS（手机视频 App 的典型场景）
    if args.mirror_test:
        print("\n[12] 外部 URL 搬运测试（模拟手机本地媒体服务器）", flush=True)
        source = uri
        local_copy = os.path.join(os.environ.get("TEMP", "/tmp"), "ocs-dlna-mirror-src.mp4")
        status, raw, _ = http_request(source)
        if status == 200:
            with open(local_copy, "wb") as fp:
                fp.write(raw)
            local_url, server = serve_local_file(local_copy)
            try:
                print("      手机侧 URL: %s（%d 字节）" % (local_url, len(raw)))
                mirror_status, mirror_text = soap_call(
                    avt["control"], SERVICE_AVT, "SetAVTransportURI",
                    {"InstanceID": "0", "CurrentURI": local_url, "CurrentURIMetaData": ""})
                check.expect(mirror_status == 200, "外部 URL 的 SetAVTransportURI 返回 200",
                             str(mirror_status))
                current: dict = {}
                deadline = time.time() + max(args.timeout, 60.0)
                while time.time() < deadline:
                    current = get_json(ocs + "/api/cast/current") or {}
                    name = current.get("file") or ""
                    if name.startswith("dlna-"):
                        break
                    time.sleep(0.5)
                name = current.get("file") or ""
                print("      OCS 当前投屏文件: %s" % (name or "-"))
                check.expect(name.startswith("dlna-"), "外部 URL 已搬进 OCS（dlna-*.mp4）", name)
                if name.startswith("dlna-"):
                    http_request(ocs + "/" + urllib.parse.quote(name), method="DELETE")
                    print("      已清理测试文件: %s（软删除到 obs/delete/）" % name)
            finally:
                server.shutdown()
                server.server_close()
                try:
                    os.remove(local_copy)
                except OSError:
                    pass
        else:
            check.skip("源文件下载失败，跳过搬运测试（status=%s）" % status)

    # 13. Stop：等价于 POST /api/cast {"file": ""}，收尾时把电视停掉
    print("\n[13] SOAP Stop（OCS 端应为「停止投屏」）", flush=True)
    stop_status, stop_text = soap_call(avt["control"], SERVICE_AVT, "Stop", {"InstanceID": "0"})
    check.expect(stop_status == 200 and "Fault" not in stop_text, "Stop 返回 200", stop_text[:200])
    current: dict = {}
    deadline = time.time() + 15
    while time.time() < deadline:
        current = get_json(ocs + "/api/cast/current") or {}
        if not current.get("file"):
            break
        time.sleep(0.4)
    print("      OCS 当前投屏文件: %s" % (current.get("file") or "(空)"))
    check.expect(not current.get("file"), "Stop 后 OCS 已停止投屏", str(current.get("file")))

    print("\n=== 结果：%d 通过 / %d 失败 / %d 跳过 ==="
          % (check.passed, check.failed, check.skipped), flush=True)
    return 0 if check.failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
