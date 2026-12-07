# DLNA / UPnP 投屏接收端（手机 → OCS → 电视）

让手机用系统「投屏」、BubbleUPnP、视频 App 的 DLNA 按钮把视频**推给 OCS**，OCS 再转给电视上的 `ocs-tv`。
本目录不碰 `/api/cast` 的契约：它只是这台电视的一个「标准 DLNA 渲染器」，收到 `SetAVTransportURI`
后调用 OCS 已有的 `POST /api/cast`，剩下的事（电视拉流、回执、进度同步）和网页投屏完全一样。

```
手机 App ──SSDP 发现──▶ receiver.py ──device.xml / SOAP──▶ receiver.py
                              │
                              └─POST {OCS}/api/cast {"file": "xxx.mp4"}
                                        │
                                   OCS 转给电视 ──▶ ocs-tv 播 {base}/obs/xxx.mp4
```

## 文件

| 文件 | 作用 |
| --- | --- |
| `receiver.py` | 接收端本体：SSDP + HTTP + SOAP + 把外部 URL 搬进 OCS。也能被 `server.py` 进程内加载 |
| `fake_control_point.py` | 模拟手机的自测脚本：M-SEARCH 发现 → 读描述 → SUBSCRIBE → SetAVTransportURI → 校验 OCS 状态 |
| `dlna.log` | 运行日志（首次启动时自动创建，UTF-8） |

## 端口与环境变量

| 端口 | 协议 | 说明 |
| --- | --- | --- |
| 1900 | UDP | SSDP：收 M-SEARCH、周期发 NOTIFY（`DLNA_SSDP_PORT` 可改，但手机默认只搜 1900） |
| 9197 | TCP | HTTP：`device.xml`、三个 SCPD、`/control`、`/event`、`/status`（`DLNA_PORT` 可改） |
| 19082（宿主机）/ 8082（容器） | TCP | OCS 自身，接收端回调 `/api/cast`、`/api/cast/ctl`、`/api/dlna/report` |

| 环境变量 | 默认值 | 说明 |
| --- | --- | --- |
| `DLNA_RECEIVER` | 空（关） | `1` = OCS 进程内启动接收端（见「两种跑法」） |
| `DLNA_NAME` | `OCS 投屏` | 手机上显示的名字 |
| `DLNA_PORT` | `9197` | HTTP 端口 |
| `DLNA_BIND` | `0.0.0.0` | HTTP 监听地址 |
| `DLNA_SSDP_PORT` | `1900` | SSDP 端口 |
| `DLNA_IFACES` | 自动探测 | 参与组播的本机 IP，逗号分隔；**双网段必填**，例如 `192.168.0.209,192.168.8.209` |
| `DLNA_OCS_HOSTS` | 空 | 额外认作「OCS 自己」的主机名，例如 `ocs.dimond.top` |
| `DLNA_OCS_BASE` | `http://127.0.0.1:${PORT}` | 进程内模式回调 OCS 用 |
| `DLNA_LOG` | `tools/dlna/dlna.log` | 日志路径（不可写时退回系统临时目录） |
| `DLNA_DIR` | `<项目>/tools/dlna` | `server.py` 找 `receiver.py` 的位置 |

## 两种跑法

### 1) 宿主机独立进程（推荐）

Docker 默认的 bridge 网络收不到局域网组播，**容器里的接收端手机搜不到**。真正能用的是让接收端跑在宿主机上：

```powershell
# Windows 宿主机（需要一个 Python 3.8+）
# 宿主机上的路径是 C:\Users\qq939\Downloads\hermitclaw\tools\dlna\
# 容器里看到的是 /home/agent/.claude/workspace/project/tools/dlna/（同一个目录，只读挂载）
cd C:\Users\qq939\Downloads\hermitclaw
py -3 tools\dlna\receiver.py --ocs http://127.0.0.1:19082 --ifaces 192.168.0.209 --report
```

`--report` 让它每 10 秒把状态打到 OCS 的 `/api/dlna/report`，这样公网/网页上的
`GET /api/dlna/status` 也能看到「接收端在跑、上一次投的是什么」。加 `--log` 可指定日志文件。

后台常驻（Windows，登录即启动）：把上面那条命令写进任务计划或 `startup` 文件夹即可；
Linux 用 `nohup python3 tools/dlna/receiver.py ... &` 或 systemd。

### 2) OCS 进程内（`DLNA_RECEIVER=1`）

`server.py` 的 lifespan 会在同进程里起一套接收端（`/api/dlna/status` 直接返回 `mode=inproc`）。
只有容器改用 host 网络（`--network host`）或者把 1900/udp、9197/tcp 都映射出去，手机才看得见：

```yaml
services:
  ocs:
    network_mode: host          # 组播才出得去
    environment:
      DLNA_RECEIVER: "1"
      DLNA_IFACES: "192.168.0.209,192.168.8.209"
```

普通 `-p 19082:8082` 的部署下，进程内模式只能在本机/容器网络里自测，收不到手机的 M-SEARCH。

## 手机端怎么用

前提：手机和 OCS 宿主机在同一局域网（或路由器做了组播转发），接收端已按上面的方式跑起来。

1. **BubbleUPnP（Android，最推荐）**：装好后在「Devices / RENDERERS」里能看到 `OCS 投屏`；
   在 LIBRARY 里选视频（本机文件或它自己的媒体服务器）→ 点渲染器名 → Play。
2. **VLC for Android**：播放视频 → 右上角「渲染器/播放到」图标 → 选 `OCS 投屏`。
3. **小米手机**：控制中心「投屏」是 Miracast（镜像，不走这条路）；要投文件用
   **小米视频** App 播放页右上角的「TV」→ 选设备；或装 BubbleUPnP。
4. **视频 App（爱奇艺/腾讯/优酷/B 站等）**：播放页右上角「TV」→ 同网段的 DLNA 设备列表里选 `OCS 投屏`。
5. **Pixel / 原生 Android**：系统「投屏」(Cast) 是 Google Cast，**不是 DLNA**，看不到本设备；
   装 BubbleUPnP、VLC 或 nPlayer 即可（它们走 DLNA/UPnP）。
6. **Windows 电脑**：右键视频 →「播放到设备」→ `OCS 投屏`（即 Play To，同一套协议，适合先验证）。
7. **iOS**：没有 DLNA 客户端体系，走 AirPlay（OCS 现有网页投屏），不在本方案范围内。

投屏后手机上的暂停/继续/进度会通过 `Play`/`Pause`/`Seek` 转到 OCS 的 `/api/cast/ctl`；
`Stop` 等价于 `POST /api/cast {"file": ""}`（停止投屏）。

## 跨网段（192.168.0.0/24 与 192.168.8.0/24）

- 接收端在**每个**网段都要有一条「自己在场」的记录，否则另一网段的手机搜不到：
  `--ifaces 192.168.0.209,192.168.8.209`（或 `DLNA_IFACES`）。启动日志会打印加入成功的网卡，
  没加入的会单独报错。
- SSDP 用的是组播 `239.255.255.250:1900`，**路由器默认不跨网段转发**。要让手机发现设备，需要：
  - 把手机和 OCS 宿主机放同一个 VLAN/SSID（最省事）；或
  - 路由器开 IGMP Proxy / 组播转发（`239.255.255.250`），或者用 udpxy 之类的中继；
  - 或者干脆在手机 App 里手动添加渲染器地址 `http://<OCS 宿主机 IP>:9197/device.xml`
    （BubbleUPnP 支持手动填 renderer URL）。
- 发现成功之后，真正传流走的是单播 HTTP：手机拿到的 `LOCATION` 是按**请求方网段**挑的本机 IP
  （同网段优先），所以 `.0.x` 的手机拿到 `.0.x` 的 LOCATION，`.8.x` 的拿到 `.8.x` 的。

## 已知限制

1. **Docker bridge 出不了组播**：`-p 19082:8082` 的默认部署，容器里的 1900/udp 到不了局域网，
   所以默认用「宿主机独立进程」跑法；容器要用进程内模式就得 `--network host`。
2. **电视只能播 OCS 的 `/obs/<file>`**（见 `tools/ocs-tv` 的 `CastPoller`/`TvHttpServer`），
   所以手机给的外部 URL 不能直接透传：接收端会先**下载到本地再 `PUT` 到 OCS 的 obs 根目录**，
   文件名形如 `dlna-20261128-060923-phone-clip.mp4`。大文件要等下载完才开始播
   （期间 `GetTransportInfo` 报 `TRANSITIONING`）；不想搬运就加 `--no-mirror`，只投 OCS 上已有文件。
3. **音量只在内存里**：电视的 `/ctl` 没有音量接口，`SetVolume`/`GetVolume` 存内存并回成功，
   不会真的改电视音量。
4. **事件订阅只回 SID**：`SUBSCRIBE` 返回 SID/TIMEOUT 会让控制点把设备列出来，但不推送
   `LastChange` NOTIFY，个别依赖事件刷新的 App 进度条可能不刷新（播放/暂停仍可用）。
5. **Seek 依赖电视**：位置会经 `/api/cast/ctl` 同步给 `ocs-tv`，电视播放器能不能跳由它决定。
6. **UDN 固定**：同一网段里跑两个实例会互相抢名字，需要时用 `--name` / 自行改 `UDN_DEFAULT`。
7. **`/api/dlna/report` 没有鉴权**：和 OCS 其它接口一样对内网开放，别把 9197/19082 直接暴露到公网。
8. **Windows 防火墙**：首次运行要给 `python.exe` 放行入站 UDP 1900、TCP 9197，
   否则手机能搜到设备却打不开 `device.xml`。
9. **Windows 上 UDP 1900 已被系统 SSDP 服务占用**：接收端用 `SO_REUSEADDR` 共享端口，
   组播（手机真正用的路径）正常；但**单播** M-SEARCH 到 1900 会被系统服务拿走，
   自测请用组播地址（`fake_control_point.py` 默认就是组播）。

## 自测

```powershell
cd C:\Users\qq939\Downloads\hermitclaw

# 1) 起接收端（宿主机）
py -3 tools\dlna\receiver.py --ocs http://127.0.0.1:19082 --ifaces 192.168.0.209 --report

# 2) 另开一个窗口，模拟手机
py -3 tools\dlna\fake_control_point.py --ocs http://127.0.0.1:19082 `
    --ssdp 239.255.255.250:1900 --iface 192.168.0.209 --mirror-test
```

自测会检查：SSDP 应答与 LOCATION → `device.xml`（MediaRenderer:1、三个服务）→ AVTransport SCPD →
SUBSCRIBE 有 SID → `SetAVTransportURI` 返回 200 → OCS `/api/dlna/status` 的 `last_uri` 一致 →
`/api/cast/status` 的 `seq` 增加 →（电视在线时）`acked >= seq` 说明真的播起来了 →
（加 `--mirror-test`）外部 URL 被搬成 `dlna-*.mp4` 并投到电视，测完自动软删除。

容器内自测（进程内模式、没有真手机时）：

```bash
docker exec -i 19082-ocs python3 - <<'PY'
import os, sys, urllib.request
os.environ.update(DLNA_RECEIVER="1", DLNA_PORT="9397", DLNA_SSDP_PORT="1901", DLNA_IFACES="127.0.0.1")
sys.path.insert(0, "src/obs")
import server
r = server._start_dlna_receiver()
print(server._dlna_status_payload()["mode"], urllib.request.urlopen("http://127.0.0.1:9397/device.xml").status)
r.stop()
PY
```

## 排错

```powershell
curl http://127.0.0.1:9197/device.xml            # 描述文件
curl http://127.0.0.1:19082/api/dlna/status      # 接收端在不在、上次投了什么
Get-Content tools\dlna\dlna.log -Tail 30 -Encoding UTF8
docker logs --tail 50 19082-ocs                  # 进程内模式看这里
```

常见现象：

| 现象 | 原因 |
| --- | --- |
| 手机搜不到设备 | 接收端没跑 / 不在同一网段 / 组播被路由器挡了 / Windows 防火墙没放行 UDP 1900 |
| 搜到但点不动，`device.xml` 打不开 | 手机拿到的 LOCATION 是别的网卡 IP：用 `--ifaces` 明确指定，或检查防火墙 TCP 9197 |
| 投了但电视不动 | `curl /api/cast/status` 看 `tv_online`/`acked`；电视上 `ocs-tv` 没开或格式不支持 |
| 投了要等很久才播 | 外部 URL 正在下载搬运（看 `dlna.log` 的「下载中」），大文件正常 |
