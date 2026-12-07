#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""DLNA / UPnP MediaRenderer 接收端（OCS 投屏接收器）。

手机上的 DLNA 控制点（BubbleUPnP、小米「投屏」、视频 App 的「投到电视」等）先靠 SSDP
在局域网里发现本设备，再通过 HTTP 读设备描述 / 发 SOAP 指令。本模块把这些指令翻译成
OCS 已有的投屏接口 POST {ocs}/api/cast，由 OCS 转给电视上的 ocs-tv 播放。

组成：
  - SSDP（UDP，默认 1900）：回 M-SEARCH，周期发 NOTIFY ssdp:alive / byebye；
  - HTTP（默认 9197）：device.xml、三个 service 的 SCPD、SOAP control、事件 SUBSCRIBE；
  - 媒体落地：CurrentURI 已经是 OCS 上的文件就直接投；是外部 URL 就先拉到本地再
    PUT 到 OCS（电视只会播 {base}/obs/<file>，见 tools/ocs-tv CastPoller）。

两种跑法：
  1) 独立进程（推荐，宿主机的网络才收得到组播）：
         python tools/dlna/receiver.py --ocs http://127.0.0.1:19082 \
             --ifaces 192.168.0.209,192.168.8.209 --report
  2) 由 OCS 进程内启动：设置 DLNA_RECEIVER=1（见 src/obs/server.py 的 lifespan）。

命令行参数见 `--help`，环境变量见 README.md。
"""

from __future__ import annotations

import argparse
import http.client
import json
import os
import re
import shutil
import socket
import struct
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List, Optional, Tuple
from xml.etree import ElementTree
from xml.sax.saxutils import escape as xml_escape

DEVICE_TYPE = "urn:schemas-upnp-org:device:MediaRenderer:1"
SERVICE_AVT = "urn:schemas-upnp-org:service:AVTransport:1"
SERVICE_RCS = "urn:schemas-upnp-org:service:RenderingControl:1"
SERVICE_CMS = "urn:schemas-upnp-org:service:ConnectionManager:1"
SSDP_GROUP = "239.255.255.250"
SSDP_PORT_DEFAULT = 1900
HTTP_PORT_DEFAULT = 9197
DEVICE_NAME_DEFAULT = "OCS 投屏"
UDN_DEFAULT = "uuid:9f1c2d4a-6b3e-4c7d-8a51-ocsdlna00001"
SERVER_HEADER = "Windows/10 UPnP/1.0 OCS-DLNA/1.0"
MAX_AGE = 300

# 电视能播的协议（给 ConnectionManager 用；实际播放能力由 ocs-tv 的播放器决定）
SINK_PROTOCOLS = ",".join(
    "http-get:*:%s:*" % mime
    for mime in (
        "video/mp4", "video/x-matroska", "video/webm", "video/mpeg",
        "video/x-flv", "video/quicktime", "application/vnd.apple.mpegurl",
        "audio/mpeg", "audio/mp4", "image/jpeg", "image/png", "*",
    )
)

VIDEO_EXTS = {".mp4", ".mkv", ".mov", ".avi", ".webm", ".m4v", ".ts", ".flv", ".mpg", ".mpeg"}


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------

def now_iso(ts: Optional[float] = None) -> Optional[str]:
    """时间戳 -> 'YYYY-MM-DD HH:MM:SS'（本地时区）；None 原样返回。"""
    if ts is None:
        return None
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")


def safe_name(raw: str, fallback: str = "media") -> str:
    """把任意文件名压成「无路径分隔符、无控制字符」的扁平名字。"""
    name = urllib.parse.unquote(raw or "").replace("\\", "/").split("/")[-1]
    name = re.sub(r"[\x00-\x1f<>:\"|?*]", "", name).strip().strip(".")
    return name[:120] or fallback


def fmt_time(seconds: float) -> str:
    """秒 -> UPnP 的 H:MM:SS。"""
    seconds = max(0, int(seconds))
    return "%d:%02d:%02d" % (seconds // 3600, (seconds % 3600) // 60, seconds % 60)


def parse_time(text: str) -> float:
    """UPnP 的 H:MM:SS / MM:SS / 秒数 -> 秒。"""
    text = (text or "").strip()
    if not text:
        return 0.0
    if ":" not in text:
        try:
            return float(text)
        except ValueError:
            return 0.0
    total = 0.0
    for part in text.split(":"):
        try:
            total = total * 60 + float(part)
        except ValueError:
            return 0.0
    return total


class Logger:
    """带时间戳的日志：同时写 stdout 和文件；文件不可写时退回 stdout（容器里 tools 只读）。"""

    def __init__(self, path: Optional[str] = None):
        self.path = self._resolve(path)
        self._lock = threading.Lock()

    @staticmethod
    def _resolve(path: Optional[str]) -> Optional[str]:
        here = os.path.dirname(os.path.abspath(__file__))
        candidates = [p for p in (path, os.environ.get("DLNA_LOG")) if p]
        candidates.append(os.path.join(here, "dlna.log"))
        candidates.append(os.path.join(tempfile.gettempdir(), "ocs-dlna.log"))
        for cand in candidates:
            try:
                os.makedirs(os.path.dirname(os.path.abspath(cand)) or ".", exist_ok=True)
                with open(cand, "a", encoding="utf-8"):
                    pass
                return os.path.abspath(cand)
            except OSError:
                continue
        return None

    def __call__(self, message: str) -> None:
        line = "[%s] %s" % (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), message)
        print(line, flush=True)
        if not self.path:
            return
        with self._lock:
            try:
                with open(self.path, "a", encoding="utf-8") as fp:
                    fp.write(line + "\n")
            except OSError:
                pass


# ---------------------------------------------------------------------------
# OCS 客户端：所有「投屏」最终都落到已有的 /api/cast 上
# ---------------------------------------------------------------------------

class OcsClient:
    """调用 OCS 的投屏/控制 API，并把外部 URL 的媒体搬进 OCS 的 obs 目录。"""

    def __init__(self, base: str, log: Logger, timeout: float = 8.0):
        self.base = (base or "").rstrip("/")
        self.log = log
        self.timeout = timeout

    def _json(self, method: str, path: str, payload: Optional[dict] = None,
              timeout: Optional[float] = None) -> Optional[dict]:
        url = self.base + path
        data = json.dumps(payload or {}).encode("utf-8") if payload is not None else None
        req = urllib.request.Request(url, data=data, method=method,
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=timeout or self.timeout) as resp:
                body = resp.read().decode("utf-8", "replace")
                return json.loads(body) if body.strip() else {}
        except (urllib.error.URLError, http.client.HTTPException, OSError, ValueError) as exc:
            self.log("[ocs] %s %s 失败: %s" % (method, path, exc))
            return None

    def cast(self, file_name: str) -> Optional[dict]:
        """POST /api/cast。file 为空 = 停止投屏（契约与网页端一致）。"""
        return self._json("POST", "/api/cast", {"file": file_name}, timeout=max(self.timeout, 30.0))

    def ctl(self, pos: float, paused: bool, rate: float) -> bool:
        out = self._json("POST", "/api/cast/ctl",
                         {"pos": round(pos, 2), "paused": bool(paused), "rate": rate})
        return bool(out and out.get("ok"))

    def status(self) -> Optional[dict]:
        return self._json("GET", "/api/cast/status")

    def exists(self, file_name: str) -> bool:
        """GET {base}/obs/<file> 带 Range: bytes=0-0，确认这个名字 OCS 真的能放。

        不用 HEAD：OCS 的 /obs/{name} 只接受 GET，HEAD 回 405。"""
        url = self.base + "/obs/" + urllib.parse.quote(file_name)
        req = urllib.request.Request(url, headers={"Range": "bytes=0-0"})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                return 200 <= resp.status < 300
        except (urllib.error.URLError, http.client.HTTPException, OSError):
            return False

    def upload(self, file_name: str, local_path: str) -> bool:
        """PUT {base}/<name>：走 OCS 已有的整段直传接口，落到 obs 根目录。"""
        parsed = urllib.parse.urlsplit(self.base)
        conn_cls = http.client.HTTPSConnection if parsed.scheme == "https" else http.client.HTTPConnection
        conn = conn_cls(parsed.hostname, parsed.port or (443 if parsed.scheme == "https" else 80),
                        timeout=max(self.timeout, 60.0))
        size = os.path.getsize(local_path)
        target = (parsed.path.rstrip("/") or "") + "/" + urllib.parse.quote(file_name)
        try:
            conn.putrequest("PUT", target)
            conn.putheader("Content-Length", str(size))
            conn.putheader("Content-Type", "application/octet-stream")
            conn.endheaders()
            with open(local_path, "rb") as fp:
                while True:
                    chunk = fp.read(1024 * 1024)
                    if not chunk:
                        break
                    conn.send(chunk)
            resp = conn.getresponse()
            body = resp.read().decode("utf-8", "replace")
            if 200 <= resp.status < 300:
                return True
            self.log("[ocs] PUT %s 失败: %s %s" % (file_name, resp.status, body[:200]))
            return False
        except (OSError, http.client.HTTPException) as exc:
            self.log("[ocs] PUT %s 异常: %s" % (file_name, exc))
            return False
        finally:
            conn.close()

    def report(self, payload: dict) -> bool:
        """把状态上报给 OCS 的 /api/dlna/status（独立进程模式下用）。"""
        return self._json("POST", "/api/dlna/report", payload, timeout=3.0) is not None


# ---------------------------------------------------------------------------
# 服务描述（SCPD）与动作表：一份定义同时给 SCPD 和 SOAP 分发用
# ---------------------------------------------------------------------------

# {动作名: [(参数名, in/out, 关联状态变量), ...]}
AVT_ACTIONS: Dict[str, List[Tuple[str, str, str]]] = {
    "SetAVTransportURI": [
        ("InstanceID", "in", "A_ARG_TYPE_InstanceID"),
        ("CurrentURI", "in", "AVTransportURI"),
        ("CurrentURIMetaData", "in", "AVTransportURIMetaData")],
    "SetNextAVTransportURI": [
        ("InstanceID", "in", "A_ARG_TYPE_InstanceID"),
        ("NextURI", "in", "NextAVTransportURI"),
        ("NextURIMetaData", "in", "NextAVTransportURIMetaData")],
    "GetMediaInfo": [
        ("InstanceID", "in", "A_ARG_TYPE_InstanceID"),
        ("NrTracks", "out", "NumberOfTracks"),
        ("MediaDuration", "out", "CurrentMediaDuration"),
        ("CurrentURI", "out", "AVTransportURI"),
        ("CurrentURIMetaData", "out", "AVTransportURIMetaData"),
        ("NextURI", "out", "NextAVTransportURI"),
        ("NextURIMetaData", "out", "NextAVTransportURIMetaData"),
        ("PlayMedium", "out", "PlaybackStorageMedium"),
        ("RecordMedium", "out", "RecordStorageMedium"),
        ("WriteStatus", "out", "RecordMediumWriteStatus")],
    "GetTransportInfo": [
        ("InstanceID", "in", "A_ARG_TYPE_InstanceID"),
        ("CurrentTransportState", "out", "TransportState"),
        ("CurrentTransportStatus", "out", "TransportStatus"),
        ("CurrentSpeed", "out", "TransportPlaySpeed")],
    "GetPositionInfo": [
        ("InstanceID", "in", "A_ARG_TYPE_InstanceID"),
        ("Track", "out", "CurrentTrack"),
        ("TrackDuration", "out", "CurrentTrackDuration"),
        ("TrackMetaData", "out", "CurrentTrackMetaData"),
        ("TrackURI", "out", "CurrentTrackURI"),
        ("RelTime", "out", "RelativeTimePosition"),
        ("AbsTime", "out", "AbsoluteTimePosition"),
        ("RelCount", "out", "RelativeCounterPosition"),
        ("AbsCount", "out", "AbsoluteCounterPosition")],
    "GetDeviceCapabilities": [
        ("InstanceID", "in", "A_ARG_TYPE_InstanceID"),
        ("PlayMedia", "out", "PossiblePlaybackStorageMedia"),
        ("RecMedia", "out", "PossibleRecordStorageMedia"),
        ("RecQualityModes", "out", "PossibleRecordQualityModes")],
    "GetTransportSettings": [
        ("InstanceID", "in", "A_ARG_TYPE_InstanceID"),
        ("PlayMode", "out", "CurrentPlayMode"),
        ("RecQualityMode", "out", "CurrentRecordQualityMode")],
    "Stop": [("InstanceID", "in", "A_ARG_TYPE_InstanceID")],
    "Play": [("InstanceID", "in", "A_ARG_TYPE_InstanceID"),
             ("Speed", "in", "TransportPlaySpeed")],
    "Pause": [("InstanceID", "in", "A_ARG_TYPE_InstanceID")],
    "Seek": [("InstanceID", "in", "A_ARG_TYPE_InstanceID"),
             ("Unit", "in", "A_ARG_TYPE_SeekMode"),
             ("Target", "in", "A_ARG_TYPE_SeekTarget")],
    "Next": [("InstanceID", "in", "A_ARG_TYPE_InstanceID")],
    "Previous": [("InstanceID", "in", "A_ARG_TYPE_InstanceID")],
    "SetPlayMode": [("InstanceID", "in", "A_ARG_TYPE_InstanceID"),
                    ("NewPlayMode", "in", "CurrentPlayMode")],
    "GetCurrentTransportActions": [
        ("InstanceID", "in", "A_ARG_TYPE_InstanceID"),
        ("Actions", "out", "CurrentTransportActions")],
}

RCS_ACTIONS: Dict[str, List[Tuple[str, str, str]]] = {
    "GetVolume": [("InstanceID", "in", "A_ARG_TYPE_InstanceID"),
                  ("Channel", "in", "A_ARG_TYPE_Channel"),
                  ("CurrentVolume", "out", "Volume")],
    "SetVolume": [("InstanceID", "in", "A_ARG_TYPE_InstanceID"),
                  ("Channel", "in", "A_ARG_TYPE_Channel"),
                  ("DesiredVolume", "in", "Volume")],
    "GetMute": [("InstanceID", "in", "A_ARG_TYPE_InstanceID"),
                ("Channel", "in", "A_ARG_TYPE_Channel"),
                ("CurrentMute", "out", "Mute")],
    "SetMute": [("InstanceID", "in", "A_ARG_TYPE_InstanceID"),
                ("Channel", "in", "A_ARG_TYPE_Channel"),
                ("DesiredMute", "in", "Mute")],
    "ListPresets": [("InstanceID", "in", "A_ARG_TYPE_InstanceID"),
                    ("CurrentPresetNameList", "out", "PresetNameList")],
    "SelectPreset": [("InstanceID", "in", "A_ARG_TYPE_InstanceID"),
                     ("PresetName", "in", "A_ARG_TYPE_PresetName")],
}

CMS_ACTIONS: Dict[str, List[Tuple[str, str, str]]] = {
    "GetProtocolInfo": [("Source", "out", "SourceProtocolInfo"),
                        ("Sink", "out", "SinkProtocolInfo")],
    "GetCurrentConnectionIDs": [("ConnectionIDs", "out", "CurrentConnectionIDs")],
    "GetCurrentConnectionInfo": [
        ("ConnectionID", "in", "A_ARG_TYPE_ConnectionID"),
        ("RcsID", "out", "A_ARG_TYPE_RcsID"),
        ("AVTransportID", "out", "A_ARG_TYPE_AVTransportID"),
        ("ProtocolInfo", "out", "A_ARG_TYPE_ProtocolInfo"),
        ("PeerConnectionManager", "out", "A_ARG_TYPE_ConnectionManager"),
        ("PeerConnectionID", "out", "A_ARG_TYPE_ConnectionID"),
        ("Direction", "out", "A_ARG_TYPE_Direction"),
        ("Status", "out", "A_ARG_TYPE_ConnectionStatus")],
}

# {状态变量名: (dataType, 是否 evented)}
STATE_VARS: Dict[str, Dict[str, Tuple[str, bool]]] = {
    SERVICE_AVT: {
        "TransportState": ("string", True), "TransportStatus": ("string", True),
        "PlaybackStorageMedium": ("string", True), "RecordStorageMedium": ("string", True),
        "PossiblePlaybackStorageMedia": ("string", False),
        "PossibleRecordStorageMedia": ("string", False),
        "CurrentPlayMode": ("string", True), "TransportPlaySpeed": ("string", True),
        "RecordMediumWriteStatus": ("string", True),
        "CurrentRecordQualityMode": ("string", True),
        "PossibleRecordQualityModes": ("string", False),
        "NumberOfTracks": ("ui4", True), "CurrentTrack": ("ui4", True),
        "CurrentTrackDuration": ("string", True), "CurrentMediaDuration": ("string", True),
        "CurrentTrackMetaData": ("string", True), "CurrentTrackURI": ("string", True),
        "AVTransportURI": ("string", True), "AVTransportURIMetaData": ("string", True),
        "NextAVTransportURI": ("string", True), "NextAVTransportURIMetaData": ("string", True),
        "RelativeTimePosition": ("string", True), "AbsoluteTimePosition": ("string", True),
        "RelativeCounterPosition": ("i4", True), "AbsoluteCounterPosition": ("i4", True),
        "CurrentTransportActions": ("string", True), "LastChange": ("string", True),
        "A_ARG_TYPE_SeekMode": ("string", False), "A_ARG_TYPE_SeekTarget": ("string", False),
        "A_ARG_TYPE_InstanceID": ("ui4", False),
    },
    SERVICE_RCS: {
        "PresetNameList": ("string", True), "LastChange": ("string", True),
        "Mute": ("boolean", True), "Volume": ("ui2", True),
        "A_ARG_TYPE_Channel": ("string", False),
        "A_ARG_TYPE_InstanceID": ("ui4", False),
        "A_ARG_TYPE_PresetName": ("string", False),
    },
    SERVICE_CMS: {
        "SourceProtocolInfo": ("string", True), "SinkProtocolInfo": ("string", True),
        "CurrentConnectionIDs": ("string", True),
        "A_ARG_TYPE_ConnectionStatus": ("string", False),
        "A_ARG_TYPE_ConnectionManager": ("string", False),
        "A_ARG_TYPE_Direction": ("string", False),
        "A_ARG_TYPE_ProtocolInfo": ("string", False),
        "A_ARG_TYPE_ConnectionID": ("i4", False),
        "A_ARG_TYPE_AVTransportID": ("i4", False),
        "A_ARG_TYPE_RcsID": ("i4", False),
    },
}

SERVICE_ACTIONS = {SERVICE_AVT: AVT_ACTIONS, SERVICE_RCS: RCS_ACTIONS, SERVICE_CMS: CMS_ACTIONS}
SERVICE_IDS = {SERVICE_AVT: "urn:upnp-org:serviceId:AVTransport",
               SERVICE_RCS: "urn:upnp-org:serviceId:RenderingControl",
               SERVICE_CMS: "urn:upnp-org:serviceId:ConnectionManager"}
SERVICE_PATHS = {SERVICE_AVT: "AVTransport", SERVICE_RCS: "RenderingControl",
                 SERVICE_CMS: "ConnectionManager"}


def scpd_xml(service: str) -> str:
    """按动作表生成 SCPD（设备描述里 SCPDURL 指向的 XML）。"""
    actions = SERVICE_ACTIONS[service]
    parts = ['<?xml version="1.0" encoding="utf-8"?>\n'
             '<scpd xmlns="urn:schemas-upnp-org:service-1-0">\n'
             '<specVersion><major>1</major><minor>0</minor></specVersion>\n<actionList>\n']
    for name, args in actions.items():
        parts.append("<action><name>%s</name>" % name)
        if args:
            parts.append("<argumentList>")
            for arg_name, direction, related in args:
                parts.append("<argument><name>%s</name><direction>%s</direction>"
                             "<relatedStateVariable>%s</relatedStateVariable></argument>"
                             % (arg_name, direction, related))
            parts.append("</argumentList>")
        parts.append("</action>\n")
    parts.append("</actionList>\n<serviceStateTable>\n")
    for var, (dtype, evented) in STATE_VARS[service].items():
        parts.append('<stateVariable sendEvents="%s"><name>%s</name><dataType>%s</dataType>'
                     "</stateVariable>\n" % ("yes" if evented else "no", var, dtype))
    parts.append("</serviceStateTable>\n</scpd>\n")
    return "".join(parts)


class SoapError(Exception):
    """SOAP 层错误：带 UPnP errorCode，按规范回 Fault 而不是 500。"""

    def __init__(self, code: int, description: str):
        super().__init__(description)
        self.code = code
        self.description = description


# ---------------------------------------------------------------------------
# 接收端本体
# ---------------------------------------------------------------------------

class Renderer:
    """MediaRenderer 的状态机 + SOAP 动作实现。"""

    def __init__(self, ocs_base: str, name: str = DEVICE_NAME_DEFAULT,
                 http_port: int = HTTP_PORT_DEFAULT, http_host: str = "0.0.0.0",
                 ifaces: Optional[List[str]] = None, ssdp_port: int = SSDP_PORT_DEFAULT,
                 log_path: Optional[str] = None, udn: Optional[str] = None,
                 report_url: Optional[str] = None, report_interval: float = 10.0,
                 extra_hosts: Optional[List[str]] = None, mirror: bool = True):
        self.log = Logger(log_path)
        self.name = name
        self.udn = udn or UDN_DEFAULT
        self.http_port = int(http_port)
        self.http_host = http_host
        self.ssdp_port = int(ssdp_port)
        self.ifaces = list(ifaces or [])
        self.ocs = OcsClient(ocs_base, self.log)
        self.report_url = (report_url or "").rstrip("/") or None
        self.report_interval = max(2.0, float(report_interval))
        self.extra_hosts = [h.strip().lower() for h in (extra_hosts or []) if h.strip()]
        self.allow_mirror = bool(mirror)
        self._stop = threading.Event()
        self._lock = threading.RLock()
        self._cast_queue: "list[str]" = []
        self._cast_cv = threading.Condition(self._lock)
        self._httpd: Optional[ThreadingHTTPServer] = None
        self._threads: List[threading.Thread] = []
        self._ssdp: Optional["SsdpServer"] = None
        self._cancel_gen = 0        # 每次投屏/停止都 +1，用来作废还在搬运的旧任务
        self.started_at = time.time()
        self.ssdp_ok = False
        self.http_ok = False
        # 播放状态：position 用「基准 + 单调时钟」算，Seek/Pause 时重置基准
        self._pos_base = 0.0
        self._pos_at = time.monotonic()
        self.state: Dict[str, Any] = {
            "transport": "NO_MEDIA_PRESENT",
            "last_uri": None,
            "last_uri_at": None,
            "last_cast_at": None,
            "last_cast_ts": None,
            "current_file": None,
            "current_uri": None,
            "metadata": "",
            "volume": 50,
            "muted": False,
            "play_mode": "NORMAL",
            "speed": 1.0,
            "note": "",
            "casts": 0,
        }

    # -- 生命周期 ----------------------------------------------------------
    def start(self) -> "Renderer":
        self._httpd = _build_http_server(self.http_host, self.http_port, self)
        self.http_ok = True
        self._spawn("dlna-http", self._httpd.serve_forever)
        self._ssdp = SsdpServer(self)
        self.ssdp_ok = self._ssdp.start()
        self._spawn("dlna-cast", self._cast_loop)
        if self.report_url:
            self._spawn("dlna-report", self._report_loop)
        self.log("接收端已启动 name=%s http=%s:%d ssdp=%s ifaces=%s ocs=%s"
                 % (self.name, self.http_host, self.http_port,
                    "on" if self.ssdp_ok else "off", ",".join(self.ifaces) or "-", self.ocs.base))
        self._touch()
        return self

    def stop(self) -> None:
        self._stop.set()
        with self._cast_cv:
            self._cast_cv.notify_all()
        if self._ssdp:
            self._ssdp.stop()
        if self._httpd:
            self._httpd.shutdown()
            self._httpd.server_close()
        self.http_ok = False
        self.ssdp_ok = False
        self.log("接收端已停止")

    def _spawn(self, name: str, target) -> None:
        thread = threading.Thread(target=target, name=name, daemon=True)
        thread.start()
        self._threads.append(thread)

    @property
    def alive(self) -> bool:
        return self.http_ok and not self._stop.is_set()

    # -- 状态 --------------------------------------------------------------
    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            state = dict(self.state)
            state["position"] = self.position()
        state.update({
            "name": self.name,
            "udn": self.udn,
            "port": self.http_port,
            "http_ok": self.http_ok,
            "ssdp_ok": self.ssdp_ok,
            "ifaces": list(self.ifaces),
            "ocs": self.ocs.base,
            "transport_state": state.pop("transport"),
            "last_cast_at": now_iso(state.get("last_cast_ts")),
            "last_uri_at": now_iso(state.get("last_uri_at")),
            "started_at": now_iso(self.started_at),
            "uptime": round(time.time() - self.started_at, 1),
        })
        return state

    def report_payload(self) -> Dict[str, Any]:
        """上报给 OCS 的字段（服务器 /api/dlna/status 直接转发这些）。"""
        snap = self.snapshot()
        return {k: snap.get(k) for k in (
            "name", "port", "last_uri", "last_cast_at", "last_cast_ts", "transport_state",
            "current_file", "position", "volume", "muted", "ifaces", "ocs", "started_at")}

    def _touch(self) -> None:
        if self.report_url:
            threading.Thread(target=self._report_once, name="dlna-report-now", daemon=True).start()

    def _report_loop(self) -> None:
        while not self._stop.wait(self.report_interval):
            self._report_once()

    def _report_once(self) -> None:
        url = self.report_url
        if not url:
            return
        payload = self.report_payload()
        data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(url, data=data, method="POST",
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=3.0) as resp:
                resp.read()
        except (urllib.error.URLError, http.client.HTTPException, OSError):
            pass  # OCS 暂时不可达就等下一拍，不影响本机播放

    def position(self) -> float:
        with self._lock:
            if self.state["transport"] != "PLAYING":
                return round(self._pos_base, 2)
            return round(self._pos_base + (time.monotonic() - self._pos_at), 2)

    def _set_position(self, seconds: float) -> None:
        self._pos_base = max(0.0, float(seconds))
        self._pos_at = time.monotonic()

    def _set_transport(self, value: str) -> None:
        with self._lock:
            self.state["transport"] = value

    # -- 媒体来源解析 ------------------------------------------------------
    def _looks_like_ocs(self, host: str) -> bool:
        host = (host or "").lower()
        if not host:
            return False
        ocs_host = urllib.parse.urlsplit(self.ocs.base).hostname or ""
        if host in (ocs_host.lower(), "127.0.0.1", "localhost", "::1"):
            return True
        if host in self.extra_hosts:
            return True
        # 局域网里的 OCS 地址（手机/电视看到的可能是宿主机内网 IP）
        return bool(re.match(r"^(10\.|192\.168\.|172\.(1[6-9]|2\d|3[01])\.)", host))

    def _ocs_file_for(self, uri: str) -> Optional[str]:
        """CurrentURI 若已经是 OCS 上的文件，返回它相对 obs 的文件名。"""
        try:
            parsed = urllib.parse.urlsplit(uri)
        except ValueError:
            return None
        if parsed.scheme not in ("http", "https"):
            return None
        if not self._looks_like_ocs(parsed.hostname or ""):
            return None
        path = urllib.parse.unquote(parsed.path or "")
        if path.startswith("/obs/"):
            candidate = path[len("/obs/"):]
        elif path.startswith("/") and path.count("/") == 1:
            candidate = path[1:]
        else:
            return None
        candidate = safe_name(candidate, "")
        if not candidate:
            return None
        return candidate if self.ocs.exists(candidate) else None

    def _mirror_to_ocs(self, uri: str, gen: int) -> Optional[str]:
        """外部 URL：先下载到本地临时目录，再 PUT 进 OCS 的 obs 根目录。"""
        parsed = urllib.parse.urlsplit(uri)
        base = safe_name(parsed.path, "media")
        if not os.path.splitext(base)[1]:
            base += ".mp4"
        name = "dlna-%s-%s" % (datetime.now().strftime("%Y%m%d-%H%M%S"), base)
        if self.ocs.exists(name):
            name = "dlna-%s-%s-%s" % (datetime.now().strftime("%Y%m%d-%H%M%S"),
                                      uuid.uuid4().hex[:6], base)
        workdir = tempfile.mkdtemp(prefix="ocs-dlna-")
        local = os.path.join(workdir, base)
        try:
            self._download(uri, local, gen)
            if self._stale(gen):
                return None
            size = os.path.getsize(local)
            self.log("下载完成 %s (%.1f MB)，开始上传到 OCS" % (uri, size / 1048576.0))
            if not self.ocs.upload(name, local):
                return None
            self.log("已上传到 OCS: %s (%.1f MB)" % (name, size / 1048576.0))
            return name
        finally:
            shutil.rmtree(workdir, ignore_errors=True)

    def _download(self, uri: str, local_path: str, gen: int) -> None:
        req = urllib.request.Request(uri, headers={
            "User-Agent": "OCS-DLNA/1.0 (UPnP MediaRenderer)",
            "Accept": "*/*",
            "GetContentFeatures.DLNA.ORG": "1",
        })
        with urllib.request.urlopen(req, timeout=30) as resp, open(local_path, "wb") as out:
            total = int(resp.headers.get("Content-Length") or 0)
            done = 0
            while not self._stop.is_set() and not self._stale(gen):
                chunk = resp.read(1024 * 1024)
                if not chunk:
                    break
                out.write(chunk)
                done += len(chunk)
                if total:
                    with self._lock:
                        self.state["note"] = "下载中 %d%%" % min(100, done * 100 // total)
        with self._lock:
            self.state["note"] = ""

    # -- 投屏动作 ----------------------------------------------------------
    def _stale(self, gen: int) -> bool:
        """新的投屏/停止会让旧的搬运任务作废（代次变了就退出）。"""
        with self._lock:
            return gen != self._cancel_gen

    def set_uri(self, uri: str, metadata: str = "") -> None:
        """SetAVTransportURI：记下 URI 并排队投屏（不阻塞 SOAP 响应）。"""
        with self._lock:
            same = (uri == self.state["current_uri"]
                    and self.state["transport"] in ("TRANSITIONING", "PLAYING"))
            self.state["last_uri"] = uri
            self.state["last_uri_at"] = time.time()
            self.state["current_uri"] = uri
            self.state["metadata"] = metadata or ""
            self.state["note"] = ""
            self._cancel_gen += 1
            gen = self._cancel_gen
            if not same:
                self.state["transport"] = "TRANSITIONING"
                self._pos_base = 0.0
                self._pos_at = time.monotonic()
        self.log("SetAVTransportURI %s" % uri)
        if same:
            self.log("同一个 URI 且已在投/正在投，忽略重复投屏")
            return
        if not uri:
            self.stop_playback()
            return
        with self._cast_cv:
            self._cast_queue = [(uri, gen)]  # 只保留最新一条，旧的作废
            self._cast_cv.notify_all()
        self._touch()

    def _cast_loop(self) -> None:
        while not self._stop.is_set():
            with self._cast_cv:
                while not self._cast_queue and not self._stop.is_set():
                    self._cast_cv.wait(1.0)
                if self._stop.is_set():
                    return
                uri, gen = self._cast_queue.pop(0)
            try:
                self._cast(uri, gen)
            except Exception as exc:  # 单个 URI 失败不能带崩线程
                self.log("投屏失败 %s: %s" % (uri, exc))
                self._set_transport("STOPPED")

    def _cast(self, uri: str, gen: int) -> None:
        name = self._ocs_file_for(uri)
        if name:
            self.log("CurrentURI 已是 OCS 文件：%s" % name)
        elif self.allow_mirror:
            self.log("CurrentURI 是外部地址，先搬进 OCS：%s" % uri)
            name = self._mirror_to_ocs(uri, gen)
            if not name:
                if self._stale(gen):
                    self.log("投屏已被新的指令取代，放弃：%s" % uri)
                    return
                self.log("媒体搬运失败，放弃投屏：%s" % uri)
                self._set_transport("STOPPED")
                return
        else:
            # 没开搬运：退化成「按文件名投」，方便 OCS 里已有的同名文件
            name = safe_name(urllib.parse.urlsplit(uri).path, "")
            if not name:
                self.log("无法解析出 OCS 文件名：%s" % uri)
                self._set_transport("STOPPED")
                return
        if self._stale(gen):
            self.log("投屏已被新的指令取代，放弃：%s" % uri)
            return
        result = self.ocs.cast(name)
        if result is None:
            self.log("调用 /api/cast 失败：%s" % name)
            self._set_transport("STOPPED")
            return
        with self._lock:
            self.state["current_file"] = name
            self.state["last_cast_at"] = time.time()
            self.state["last_cast_ts"] = self.state["last_cast_at"]
            self.state["casts"] += 1
            self.state["transport"] = "PLAYING"
            self.state["note"] = ""
            self._pos_base = 0.0
            self._pos_at = time.monotonic()
        self.log("/api/cast -> %s seq=%s pushed=%s tv_ip=%s"
                 % (name, result.get("seq"), result.get("pushed"), result.get("tv_ip")))
        self._touch()

    def stop_playback(self) -> None:
        """Stop：投屏空文件（OCS 端既定语义 = 停止投屏）。

        本地状态立刻更新、远程调用放后台线程：OCS 探测电视可能要几秒，
        不能让手机那边等 SOAP 超时；同时作废还在搬运的旧任务。"""
        with self._lock:
            self._cancel_gen += 1
            self._cast_queue = []
            self.state["transport"] = "STOPPED"
            self.state["current_file"] = None
            self.state["last_cast_ts"] = time.time()
            self.state["last_cast_at"] = self.state["last_cast_ts"]
            self.state["note"] = ""
            self._pos_base = 0.0
            self._pos_at = time.monotonic()
        with self._cast_cv:
            self._cast_cv.notify_all()
        self.log("Stop -> /api/cast 空文件（后台发送）")
        threading.Thread(target=self._stop_remote, name="dlna-stop", daemon=True).start()
        self._touch()

    def _stop_remote(self) -> None:
        result = self.ocs.cast("")
        self.log("Stop 已通知 OCS seq=%s" % (result or {}).get("seq"))

    def play(self) -> None:
        with self._lock:
            transport = self.state["transport"]
            paused = transport == "PAUSED_PLAYBACK"
            uri = self.state["current_uri"]
        if paused:
            self.ocs.ctl(self.position(), False, 1.0)
            self._pos_at = time.monotonic()
            self._set_transport("PLAYING")
            self.log("Play -> 继续播放 @%.1fs" % self.position())
        elif transport in ("STOPPED", "NO_MEDIA_PRESENT") and uri:
            self.set_uri(uri)
        self._touch()

    def pause(self) -> None:
        pos = self.position()
        self.ocs.ctl(pos, True, 1.0)
        with self._lock:
            self._pos_base = pos
            self._pos_at = time.monotonic()
            self.state["transport"] = "PAUSED_PLAYBACK"
        self.log("Pause @%.1fs" % pos)
        self._touch()

    def seek(self, unit: str, target: str) -> None:
        unit = (unit or "REL_TIME").upper()
        if unit not in ("REL_TIME", "ABS_TIME", "TRACK_NR"):
            raise SoapError(710, "Seek mode not supported")
        pos = parse_time(target)
        self._set_position(pos)
        with self._lock:
            paused = self.state["transport"] == "PAUSED_PLAYBACK"
        self.ocs.ctl(pos, paused, 1.0)
        self.log("Seek %s %s -> %.1fs" % (unit, target, pos))
        self._touch()

    def set_volume(self, volume: int) -> int:
        volume = max(0, min(100, int(volume)))
        with self._lock:
            self.state["volume"] = volume
        self.log("SetVolume %d（电视没有音量接口，先只存内存）" % volume)
        self._touch()
        return volume

    def set_mute(self, muted: bool) -> bool:
        with self._lock:
            self.state["muted"] = bool(muted)
        self._touch()
        return bool(muted)

    # -- SOAP 动作分发 -----------------------------------------------------
    def dispatch(self, service: str, action: str, args: Dict[str, str]) -> Dict[str, str]:
        handler = getattr(self, "_soap_%s" % action, None)
        if service not in SERVICE_ACTIONS or action not in SERVICE_ACTIONS[service] or handler is None:
            raise SoapError(401, "Invalid Action")
        return handler(args) or {}

    # AVTransport
    def _soap_SetAVTransportURI(self, args: Dict[str, str]) -> Dict[str, str]:
        self.set_uri(args.get("CurrentURI", ""), args.get("CurrentURIMetaData", ""))
        return {}

    def _soap_SetNextAVTransportURI(self, args: Dict[str, str]) -> Dict[str, str]:
        return {}

    def _soap_Play(self, args: Dict[str, str]) -> Dict[str, str]:
        self.play()
        return {}

    def _soap_Pause(self, args: Dict[str, str]) -> Dict[str, str]:
        self.pause()
        return {}

    def _soap_Stop(self, args: Dict[str, str]) -> Dict[str, str]:
        self.stop_playback()
        return {}

    def _soap_Seek(self, args: Dict[str, str]) -> Dict[str, str]:
        self.seek(args.get("Unit", "REL_TIME"), args.get("Target", "0"))
        return {}

    def _soap_Next(self, args: Dict[str, str]) -> Dict[str, str]:
        raise SoapError(701, "Transition not available")

    def _soap_Previous(self, args: Dict[str, str]) -> Dict[str, str]:
        raise SoapError(701, "Transition not available")

    def _soap_SetPlayMode(self, args: Dict[str, str]) -> Dict[str, str]:
        with self._lock:
            self.state["play_mode"] = args.get("NewPlayMode") or "NORMAL"
        return {}

    def _soap_GetTransportInfo(self, args: Dict[str, str]) -> Dict[str, str]:
        with self._lock:
            transport = self.state["transport"]
            speed = self.state["speed"]
        return {"CurrentTransportState": transport, "CurrentTransportStatus": "OK",
                "CurrentSpeed": "%g" % speed}

    def _soap_GetPositionInfo(self, args: Dict[str, str]) -> Dict[str, str]:
        with self._lock:
            uri = self.state["current_uri"] or ""
            meta = self.state["metadata"] or ""
            has_media = bool(uri)
        pos = fmt_time(self.position()) if has_media else "0:00:00"
        return {"Track": "1" if has_media else "0", "TrackDuration": "0:00:00",
                "TrackMetaData": meta, "TrackURI": uri, "RelTime": pos, "AbsTime": pos,
                "RelCount": "0", "AbsCount": "0"}

    def _soap_GetMediaInfo(self, args: Dict[str, str]) -> Dict[str, str]:
        with self._lock:
            uri = self.state["current_uri"] or ""
            meta = self.state["metadata"] or ""
        return {"NrTracks": "1" if uri else "0", "MediaDuration": "0:00:00",
                "CurrentURI": uri, "CurrentURIMetaData": meta, "NextURI": "",
                "NextURIMetaData": "", "PlayMedium": "NETWORK",
                "RecordMedium": "NOT_IMPLEMENTED", "WriteStatus": "NOT_IMPLEMENTED"}

    def _soap_GetDeviceCapabilities(self, args: Dict[str, str]) -> Dict[str, str]:
        return {"PlayMedia": "NETWORK", "RecMedia": "NOT_IMPLEMENTED",
                "RecQualityModes": "NOT_IMPLEMENTED"}

    def _soap_GetTransportSettings(self, args: Dict[str, str]) -> Dict[str, str]:
        with self._lock:
            mode = self.state["play_mode"]
        return {"PlayMode": mode, "RecQualityMode": "NOT_IMPLEMENTED"}

    def _soap_GetCurrentTransportActions(self, args: Dict[str, str]) -> Dict[str, str]:
        with self._lock:
            transport = self.state["transport"]
        actions = "Play,Stop"
        if transport in ("PLAYING", "PAUSED_PLAYBACK", "TRANSITIONING"):
            actions = "Play,Pause,Stop,Seek"
            if transport == "PAUSED_PLAYBACK":
                actions = "Play,Stop,Seek"
        elif transport == "NO_MEDIA_PRESENT":
            actions = ""
        return {"Actions": actions}

    # RenderingControl
    def _soap_GetVolume(self, args: Dict[str, str]) -> Dict[str, str]:
        with self._lock:
            return {"CurrentVolume": str(self.state["volume"])}

    def _soap_SetVolume(self, args: Dict[str, str]) -> Dict[str, str]:
        try:
            volume = int(float(args.get("DesiredVolume", "0")))
        except ValueError:
            raise SoapError(402, "Invalid Args")
        self.set_volume(volume)
        return {}

    def _soap_GetMute(self, args: Dict[str, str]) -> Dict[str, str]:
        with self._lock:
            return {"CurrentMute": "1" if self.state["muted"] else "0"}

    def _soap_SetMute(self, args: Dict[str, str]) -> Dict[str, str]:
        value = str(args.get("DesiredMute", "0")).strip().lower()
        self.set_mute(value in ("1", "true", "yes"))
        return {}

    def _soap_ListPresets(self, args: Dict[str, str]) -> Dict[str, str]:
        return {"CurrentPresetNameList": "FactoryDefaults"}

    def _soap_SelectPreset(self, args: Dict[str, str]) -> Dict[str, str]:
        return {}

    # ConnectionManager
    def _soap_GetProtocolInfo(self, args: Dict[str, str]) -> Dict[str, str]:
        return {"Source": "", "Sink": SINK_PROTOCOLS}

    def _soap_GetCurrentConnectionIDs(self, args: Dict[str, str]) -> Dict[str, str]:
        return {"ConnectionIDs": "0"}

    def _soap_GetCurrentConnectionInfo(self, args: Dict[str, str]) -> Dict[str, str]:
        return {"RcsID": "0", "AVTransportID": "0", "ProtocolInfo": "",
                "PeerConnectionManager": "", "PeerConnectionID": "-1",
                "Direction": "Input", "Status": "OK"}

    # -- 描述文档 ----------------------------------------------------------
    def device_xml(self) -> str:
        services = []
        for service in (SERVICE_AVT, SERVICE_RCS, SERVICE_CMS):
            path = SERVICE_PATHS[service]
            services.append(
                "<service><serviceType>%s</serviceType><serviceId>%s</serviceId>"
                "<SCPDURL>/%s.xml</SCPDURL><controlURL>/%s/control</controlURL>"
                "<eventSubURL>/%s/event</eventSubURL></service>"
                % (service, SERVICE_IDS[service], path, path, path))
        return ('<?xml version="1.0" encoding="utf-8"?>\n'
                '<root xmlns="urn:schemas-upnp-org:device-1-0" xmlns:dlna="urn:schemas-dlna-org:device-1-0">'
                "<specVersion><major>1</major><minor>0</minor></specVersion>"
                "<device><deviceType>%s</deviceType>"
                "<friendlyName>%s</friendlyName>"
                "<manufacturer>OCS</manufacturer><manufacturerURL>https://ocs.dimond.top</manufacturerURL>"
                "<modelDescription>OCS 收到手机的 DLNA 投屏后转给电视</modelDescription>"
                "<modelName>OCS DLNA Renderer</modelName><modelNumber>1.0</modelNumber>"
                "<serialNumber>ocs-dlna</serialNumber><UDN>%s</UDN>"
                "<dlna:X_DLNADOC>DMR-1.50</dlna:X_DLNADOC>"
                "<serviceList>%s</serviceList>"
                "</device></root>"
                % (DEVICE_TYPE, xml_escape(self.name), self.udn, "".join(services)))


# ---------------------------------------------------------------------------
# SSDP：发现 + 存活通告
# ---------------------------------------------------------------------------

def local_ipv4_addresses() -> List[str]:
    """枚举本机 IPv4（含多网卡）；拿不准时用 DLNA_IFACES 显式指定。"""
    found: List[str] = []
    try:
        probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            probe.connect(("8.8.8.8", 80))  # UDP connect 不发包，只查路由
            found.append(probe.getsockname()[0])
        finally:
            probe.close()
    except OSError:
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            found.append(info[4][0])
    except OSError:
        pass
    result = []
    for ip in found:
        if ip and ip not in result and not ip.startswith("127.") and not ip.startswith("169.254."):
            result.append(ip)
    return result


class SsdpServer:
    """UDP 1900：回 M-SEARCH，并周期广播 ssdp:alive。"""

    def __init__(self, renderer: Renderer):
        self.r = renderer
        self.log = renderer.log
        self.sock: Optional[socket.socket] = None
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def start(self) -> bool:
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            if hasattr(socket, "SO_REUSEPORT"):
                try:
                    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
                except OSError:
                    pass
            sock.bind(("", self.r.ssdp_port))
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 2)
            sock.settimeout(1.0)
            self.sock = sock
        except OSError as exc:
            self.log("SSDP 绑定 UDP %d 失败（%s）：HTTP 仍可用，但手机搜不到设备"
                     % (self.r.ssdp_port, exc))
            return False
        joined = []
        for iface in self.r.ifaces:
            try:
                mreq = struct.pack("4s4s", socket.inet_aton(SSDP_GROUP), socket.inet_aton(iface))
                sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq)
                joined.append(iface)
            except OSError as exc:
                self.log("加入组播失败 iface=%s: %s" % (iface, exc))
        if not joined:
            self.log("没有加入任何组播组（ifaces=%s），只能等手机单播 M-SEARCH"
                     % (",".join(self.r.ifaces) or "空"))
        self._thread = threading.Thread(target=self._loop, name="dlna-ssdp", daemon=True)
        self._thread.start()
        threading.Thread(target=self._notify_loop, name="dlna-ssdp-notify", daemon=True).start()
        self.log("SSDP 就绪 udp=%d 组播=%s ifaces=%s" % (self.r.ssdp_port, SSDP_GROUP, joined))
        return True

    def stop(self) -> None:
        self._stop.set()
        if self.sock:
            self._send_notify(alive=False)
            try:
                self.sock.close()
            except OSError:
                pass

    # 一台设备对 ssdp:all 要按 USN 分别应答
    def _targets(self) -> List[Tuple[str, str]]:
        udn = self.r.udn
        return [
            ("upnp:rootdevice", "%s::upnp:rootdevice" % udn),
            (udn, udn),
            (DEVICE_TYPE, "%s::%s" % (udn, DEVICE_TYPE)),
            (SERVICE_AVT, "%s::%s" % (udn, SERVICE_AVT)),
            (SERVICE_RCS, "%s::%s" % (udn, SERVICE_RCS)),
            (SERVICE_CMS, "%s::%s" % (udn, SERVICE_CMS)),
        ]

    def _local_ip_for(self, peer: str) -> str:
        """按请求方地址挑一个同网段的本机 IP，保证 LOCATION 手机能回连。"""
        ifaces = self.r.ifaces
        if not ifaces:
            return "127.0.0.1" if peer.startswith("127.") else (local_ipv4_addresses() or ["127.0.0.1"])[0]
        if peer.startswith("127.") or peer.startswith("::1"):
            return "127.0.0.1"
        peer_prefix = ".".join(peer.split(".")[:3])
        for ip in ifaces:
            if ".".join(ip.split(".")[:3]) == peer_prefix:
                return ip
        return ifaces[0]

    def _response(self, peer: str, st: str, usn: str) -> bytes:
        location = "http://%s:%d/device.xml" % (self._local_ip_for(peer), self.r.http_port)
        lines = [
            "HTTP/1.1 200 OK",
            "CACHE-CONTROL: max-age=%d" % MAX_AGE,
            "DATE: %s" % time.strftime("%a, %d %b %Y %H:%M:%S GMT", time.gmtime()),
            "EXT:",
            "LOCATION: %s" % location,
            "SERVER: %s" % SERVER_HEADER,
            "ST: %s" % st,
            "USN: %s" % usn,
            "BOOTID.UPNP.ORG: %d" % int(self.r.started_at),
            "CONFIGID.UPNP.ORG: 1",
            "",
            "",
        ]
        return "\r\n".join(lines).encode("utf-8")

    def _loop(self) -> None:
        assert self.sock is not None
        while not self._stop.is_set():
            try:
                data, addr = self.sock.recvfrom(4096)
            except socket.timeout:
                continue
            except OSError:
                return
            try:
                self._handle(data.decode("utf-8", "replace"), addr)
            except Exception as exc:  # 单条坏包不影响继续监听
                self.log("SSDP 处理异常 %s: %s" % (addr, exc))

    def _handle(self, text: str, addr: Tuple[str, int]) -> None:
        if not text.upper().startswith("M-SEARCH"):
            return
        headers = {}
        for line in text.split("\r\n")[1:]:
            if ":" in line:
                key, value = line.split(":", 1)
                headers[key.strip().lower()] = value.strip()
        if "ssdp:discover" not in headers.get("man", "").lower():
            return
        st = headers.get("st", "")
        peer = addr[0]
        targets = self._targets()
        if st in ("ssdp:all", ""):
            matches = targets
        else:
            matches = [(t, u) for t, u in targets if t.lower() == st.lower()]
        for device_target, usn in matches:
            try:
                self.sock.sendto(self._response(peer, device_target, usn), addr)
            except OSError:
                pass
        if matches:
            self.log("M-SEARCH from %s:%s st=%s -> 回 %d 条"
                     % (peer, addr[1], st or "(空)", len(matches)))
        else:
            self.log("M-SEARCH from %s:%s st=%s 不匹配，忽略" % (peer, addr[1], st))

    def _notify_loop(self) -> None:
        self._send_notify(alive=True)   # 启动就先喊一声，免得手机等缓存过期才看得到
        while not self._stop.wait(60.0):
            self._send_notify(alive=True)

    def _send_notify(self, alive: bool) -> None:
        """向每个网段各发一轮 NOTIFY（手机缓存过期后靠它重新出现）。"""
        nts = "ssdp:alive" if alive else "ssdp:byebye"
        for iface in self.r.ifaces or [""]:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
            try:
                sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 2)
                if iface:
                    sock.bind((iface, 0))
                    sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF,
                                    socket.inet_aton(iface))
                location = "http://%s:%d/device.xml" % (iface or "127.0.0.1", self.r.http_port)
                for target, usn in self._targets():
                    lines = ["NOTIFY * HTTP/1.1", "HOST: %s:%d" % (SSDP_GROUP, self.r.ssdp_port),
                             "CACHE-CONTROL: max-age=%d" % MAX_AGE, "NT: %s" % target,
                             "NTS: %s" % nts, "USN: %s" % usn,
                             "BOOTID.UPNP.ORG: %d" % int(self.r.started_at),
                             "CONFIGID.UPNP.ORG: 1"]
                    if alive:
                        lines += ["LOCATION: %s" % location, "SERVER: %s" % SERVER_HEADER]
                    lines += ["", ""]
                    sock.sendto("\r\n".join(lines).encode("utf-8"),
                                (SSDP_GROUP, self.r.ssdp_port))
            except OSError as exc:
                self.log("NOTIFY %s 失败 iface=%s: %s" % (nts, iface or "-", exc))
            finally:
                sock.close()


# ---------------------------------------------------------------------------
# HTTP：设备描述 / SCPD / SOAP 控制 / 事件订阅
# ---------------------------------------------------------------------------

SOAP_NS = "http://schemas.xmlsoap.org/soap/envelope/"


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "OCS-DLNA/1.0"
    timeout = 30

    # 关掉 stderr 上的默认访问日志（我们自己写文件）
    def log_message(self, fmt: str, *args) -> None:
        pass

    @property
    def renderer(self) -> Renderer:
        return self.server.renderer  # type: ignore[attr-defined]

    # -- 响应助手 ----------------------------------------------------------
    def _send(self, code: int, body: bytes = b"", content_type: str = "text/xml; charset=\"utf-8\"",
              extra: Optional[Dict[str, str]] = None, send_body: bool = True) -> None:
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if send_body and body:
            self.wfile.write(body)

    def _soap_fault(self, error: SoapError) -> None:
        body = ('<?xml version="1.0" encoding="utf-8"?>'
                '<s:Envelope xmlns:s="%s" s:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/">'
                "<s:Body><s:Fault><faultcode>s:Client</faultcode><faultstring>UPnPError</faultstring>"
                '<detail><UPnPError xmlns="urn:schemas-upnp-org:control-1-0">'
                "<errorCode>%d</errorCode><errorDescription>%s</errorDescription>"
                "</UPnPError></detail></s:Fault></s:Body></s:Envelope>"
                % (SOAP_NS, error.code, xml_escape(error.description)))
        self._send(500, body.encode("utf-8"))

    # -- 路由 --------------------------------------------------------------
    def do_HEAD(self) -> None:
        self.do_GET(head_only=True)

    def do_GET(self, head_only: bool = False) -> None:
        path = urllib.parse.urlsplit(self.path).path
        if path in ("/", "/index.html"):
            body = ("OCS DLNA 接收端\nname: %s\ntransport: %s\nlast_uri: %s\n"
                    % (self.renderer.name, self.renderer.snapshot()["transport_state"],
                       self.renderer.snapshot()["last_uri"])).encode("utf-8")
            self._send(200, body, content_type="text/plain; charset=utf-8", send_body=not head_only)
        elif path in ("/device.xml", "/rootDesc.xml"):
            self._send(200, self.renderer.device_xml().encode("utf-8"), send_body=not head_only)
        elif path in ("/status", "/api/status"):
            body = json.dumps(self.renderer.snapshot(), ensure_ascii=False, indent=2).encode("utf-8")
            self._send(200, body, content_type="application/json; charset=utf-8",
                       send_body=not head_only)
        elif path.endswith(".xml") and path.lstrip("/").split(".")[0] in SERVICE_PATHS.values():
            self._send(200, scpd_xml(self._service_of(path)).encode("utf-8"),
                       send_body=not head_only)
        elif path.endswith("/event"):
            self._response_subscribe()  # 有些控制点会先 GET 一下 event URL
        else:
            self._send(404, b"not found", content_type="text/plain; charset=utf-8")

    def do_POST(self) -> None:
        path = urllib.parse.urlsplit(self.path).path
        if not path.endswith("/control"):
            self._send(404, b"not found", content_type="text/plain; charset=utf-8")
            return
        try:
            service = self._service_of(path)
        except ValueError:
            self._send(404, b"unknown service", content_type="text/plain; charset=utf-8")
            return
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        action, args = self._parse_soap(raw)
        if not action:
            self._soap_fault(SoapError(401, "Invalid Action"))
            return
        try:
            result = self.renderer.dispatch(service, action, args)
        except SoapError as exc:
            self.renderer.log("SOAP %s#%s -> 错误 %d" % (service.split(":")[-2], action, exc.code))
            self._soap_fault(exc)
            return
        except Exception as exc:  # 未预期错误也给控制点一个规范 Fault
            self.renderer.log("SOAP %s 异常: %s" % (action, exc))
            self._soap_fault(SoapError(501, "Action Failed"))
            return
        self._soap_ok(service, action, result)

    def do_SUBSCRIBE(self) -> None:
        self._response_subscribe()

    def do_UNSUBSCRIBE(self) -> None:
        sid = self.headers.get("SID", "")
        self.renderer.log("UNSUBSCRIBE %s sid=%s" % (self.path, sid))
        self._send(200, content_type="text/plain; charset=utf-8")

    # -- 细节 --------------------------------------------------------------
    def _service_of(self, path: str) -> str:
        first = path.strip("/").split("/")[0].split(".")[0]
        for service, prefix in SERVICE_PATHS.items():
            if first == prefix:
                return service
        raise ValueError(path)

    def _parse_soap(self, raw: bytes) -> Tuple[str, Dict[str, str]]:
        action = ""
        header = (self.headers.get("SOAPAction") or "").strip().strip('"')
        if "#" in header:
            action = header.split("#", 1)[1]
        if not raw:
            return action, {}
        try:
            root = ElementTree.fromstring(raw)
        except ElementTree.ParseError:
            return action, {}
        body = root.find("{%s}Body" % SOAP_NS)
        node = list(body)[0] if body is not None and len(body) else None
        if node is None:
            return action, {}
        tag = node.tag.split("}")[-1]
        action = action or tag
        args = {}
        for child in node:
            args[child.tag.split("}")[-1]] = (child.text or "").strip()
        return action, args

    def _soap_ok(self, service: str, action: str, values: Dict[str, str]) -> None:
        parts = "".join("<%s>%s</%s>" % (key, xml_escape(str(value)), key)
                        for key, value in values.items())
        body = ('<?xml version="1.0" encoding="utf-8"?>'
                '<s:Envelope xmlns:s="%s" s:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/">'
                '<s:Body><u:%sResponse xmlns:u="%s">%s</u:%sResponse></s:Body></s:Envelope>'
                % (SOAP_NS, action, service, parts, action))
        self._send(200, body.encode("utf-8"))

    def _response_subscribe(self) -> None:
        """事件订阅：只回 SID/TIMEOUT（没有 NOTIFY 推送，够控制点把设备列出来）。"""
        sid = self.headers.get("SID") or "uuid:%s" % uuid.uuid4()
        timeout = self.headers.get("TIMEOUT") or "Second-1800"
        self.renderer.log("SUBSCRIBE %s sid=%s" % (self.path, sid))
        self._send(200, b"", content_type="text/plain; charset=utf-8",
                   extra={"SID": sid, "TIMEOUT": timeout, "SERVER": SERVER_HEADER})


class _HttpServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, addr, handler, renderer: Renderer):
        self.renderer = renderer
        super().__init__(addr, handler)


def _build_http_server(host: str, port: int, renderer: Renderer) -> _HttpServer:
    try:
        return _HttpServer((host, port), _Handler, renderer)
    except OSError as exc:
        raise RuntimeError("DLNA HTTP 端口 %s:%d 绑定失败: %s" % (host, port, exc)) from exc


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def build_renderer(args: argparse.Namespace) -> Renderer:
    ifaces = [ip.strip() for ip in (args.ifaces or "").split(",") if ip.strip()]
    if not ifaces:
        ifaces = [ip.strip() for ip in os.environ.get("DLNA_IFACES", "").split(",") if ip.strip()]
    if not ifaces:
        ifaces = local_ipv4_addresses()
    extra_hosts = [h.strip() for h in (args.ocs_hosts or "").split(",") if h.strip()]
    if not extra_hosts:
        extra_hosts = [h.strip() for h in os.environ.get("DLNA_OCS_HOSTS", "").split(",") if h.strip()]
    report_url = args.report_url
    if report_url is None and args.report:
        report_url = args.ocs.rstrip("/") + "/api/dlna/report"
    return Renderer(
        ocs_base=args.ocs,
        name=args.name,
        http_port=args.port,
        http_host=args.bind,
        ifaces=ifaces,
        ssdp_port=args.ssdp_port,
        log_path=args.log,
        report_url=report_url,
        report_interval=args.report_interval,
        extra_hosts=extra_hosts,
        mirror=not args.no_mirror,
    )


def main(argv: Optional[List[str]] = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")  # Windows 控制台默认不是 UTF-8
        except (AttributeError, OSError):
            pass
    parser = argparse.ArgumentParser(description="OCS DLNA/UPnP MediaRenderer 接收端")
    parser.add_argument("--ocs", default=os.environ.get("OCS_BASE", "http://127.0.0.1:19082"),
                        help="OCS 根地址（默认 http://127.0.0.1:19082）")
    parser.add_argument("--name", default=os.environ.get("DLNA_NAME", DEVICE_NAME_DEFAULT),
                        help="手机上显示的设备名")
    parser.add_argument("--port", type=int, default=int(os.environ.get("DLNA_PORT", HTTP_PORT_DEFAULT)),
                        help="HTTP 端口（默认 9197）")
    parser.add_argument("--bind", default=os.environ.get("DLNA_BIND", "0.0.0.0"),
                        help="HTTP 监听地址")
    parser.add_argument("--ssdp-port", type=int,
                        default=int(os.environ.get("DLNA_SSDP_PORT", SSDP_PORT_DEFAULT)),
                        help="SSDP UDP 端口（默认 1900）")
    parser.add_argument("--ifaces", default="", help="参与组播的本机 IP，逗号分隔（多网段就写多个）")
    parser.add_argument("--ocs-hosts", default="", help="额外认作 OCS 的主机名，逗号分隔")
    parser.add_argument("--log", default=os.environ.get("DLNA_LOG"), help="日志文件路径")
    parser.add_argument("--report", action="store_true",
                        help="把状态上报到 OCS 的 /api/dlna/report（独立进程模式要用）")
    parser.add_argument("--report-url", default=None, help="自定义上报地址")
    parser.add_argument("--report-interval", type=float, default=10.0, help="上报心跳间隔（秒）")
    parser.add_argument("--no-mirror", action="store_true",
                        help="不下载外部 URL（只投 OCS 上已有的同名文件）")
    args = parser.parse_args(argv)

    renderer = build_renderer(args)
    try:
        renderer.start()
    except RuntimeError as exc:
        print("启动失败: %s" % exc, file=sys.stderr)
        return 1
    print("DLNA 接收端已启动：http://%s:%d/device.xml（Ctrl+C 退出）"
          % (args.bind if args.bind != "0.0.0.0" else "127.0.0.1", args.port), flush=True)
    try:
        while True:
            time.sleep(1.0)
    except KeyboardInterrupt:
        renderer.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
