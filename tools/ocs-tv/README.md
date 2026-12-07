# ocs TV（电视/盒子版）

给 Android TV / 投影 / 盒子用的壳，和手机版是两个独立包名（`com.harness.ocs.tv`），可以同时装。

## 和手机版的区别

| | 手机版 `ocs` | 电视版 `ocs TV` |
|---|---|---|
| 包名 | `com.harness.ocs` | `com.harness.ocs.tv`（可共存） |
| 启动器 | LAUNCHER | **LEANBACK_LAUNCHER** + LAUNCHER（电视首页会出现大图标 + banner） |
| 触摸屏 | 需要 | **不要求**（`touchscreen required=false`），只能遥控器操作 |
| 屏幕 | 跟随系统 | 强制横屏、全屏沉浸（隐藏状态栏/导航栏） |
| 操作 | 手指 | **遥控器**：方向键 / OK / 返回 / 菜单 |
| 视频播放 | WebView 内播 | **原生播放器**（极米 M1 等投影仪 WebView 解码弱，会崩渲染进程） |
| 字号 | 100% | 130%（沙发距离看得清） |
| 默认服务器 | `https://ocs.dimond.top` | `https://ocs.dimond.top` |
| 分享接收 | 有（SEND / SEND_MULTIPLE） | 无（电视一般不用分享） |

## 遥控器映射（`shim.js`，注入到页面里）

- **文件/首页**：方向键做「空间焦点导航」——当前元素描蓝框，OK = 点击；左右键只在同一水平带内移动（不会乱跳到上面的排序栏）
- **`/video` 播放页**：方向键直接派发 `ArrowUp/Down/Left/Right` 给页面（页面原本就支持：上下切视频、左右翻页），OK = 空格（播放/暂停）
- **菜单键 / INFO 键**：打开服务器切换列表（电视上没法输网址，这是唯一入口，也可手动输入）
- **返回键**：先网页后退，退到底则弹「退出 ocs TV？」

## 构建

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File tools/ocs-tv/build.ps1
# 产物：tmp/ocs-tv/build/ocs-tv.apk（复用手机版的 ocs.keystore 签名）
```

`build.ps1` 会把 `shim.js` 转成 Java 字符串常量（`ShimJs.java`）再编译，避免手写转义。
依赖同手机版：JDK 17 + Android SDK（build-tools 34 / android-34）。

## 发布

放到 OCS 的 upload 目录 `ocstv.apk`，首页右上角（设置齿轮左边）会自动多出一个「TV版」链接；
没有这个文件就不显示。三处都放同一份：

- `https://ocs.dimond.top/ocstv.apk`
- `http://192.168.0.201/ocstv.apk`
- `http://oas.dimond.top/ocstv.apk`（= `192.168.0.202`）

## 动态服务器地址（v1.41，`TvHttpServer.VER = 1.15`）

TV App 里不再写死 `192.168.0.209` / `192.168.8.114` 或任何固定网段，启动和打开服务器弹窗时都现场取：

1. `GET https://ocs.dimond.top/api/net` → OCS 自己的 `lan_base` / `public_base`
2. `GET https://ocs.dimond.top/api/servers` → OAS / OBS / OCS / ODS / 201 等实例的 `lan_base` / `public_base`

列表顺序是用户指定的固定顺序，不按可达性、名称、字典序、Map 顺序或探测结果重排：

`oas → obs → ocs → ods → 201 → 202`

- 每条 registry 记录都保留；`/api/servers` 本轮失败时沿用上一份完整列表，绝不用“只有 OCS”的半份结果覆盖
- OCS registry 把 202 合并进 `oas`（`oas.lan_base` 指向 `192.168.0.202`）；TV 从 oas 的 202 LAN 还原独立 `202` 列表项并单独探测，历史列表不丢 202
- 每台的 LAN/公网分别探测（并行，连接 1.2–2.0 秒 / 读 1.5–2.5 秒；OCS 公网用 `/api/net`，其它实例用 `/health`）
- LAN 通 → 优先 LAN；LAN 不通 → 用公网；两个都不通 → 地址仍展示并标「不可达 · 保留」，不删除
- **201 是硬边界**：不发任何 health/ping/页面/测试 HTTP，只展示 registry 地址，状态固定「未探测（201 禁测）」；自动选服也不会选 201
- 弹窗每格都有真实地址和状态（`内网` / `公网` / `不可达` / `未探测（201 禁测）`），实色深底（`#12161F`）+ 高对比文字
- 启动时保留仍可达的已选地址；否则 ODS 优先、OCS 兜底；全挂才回退 `https://ocs.dimond.top`
- 服务器地址仍写入原来的 `ocs_tv/base_url`，选择/保存/切换逻辑不变
- `/registry` 只读 TV 内存中的解析/探测快照，供测试断言顺序、地址、状态和 201 零请求；测试：`tools/ocs-tv/test-registry.ps1`

## 开机自启与保活（v1.39 起，v1.41 `TvHttpServer.VER = 1.15`）

1.38 及以前，18099 和公网心跳只在 `TvActivity` 里启动，`onDestroy` 还会把它们停掉：
电视一重启或 App 被系统回收，接收端就消失，只能在电视上手动再点一次 App。

v1.39 把四条通道移进前台服务，结构如下：

| 组件 | 作用 |
|---|---|
| `BootReceiver` | 收 `BOOT_COMPLETED` / `QUICKBOOT_POWERON` / `MY_PACKAGE_REPLACED`，`startForegroundService` |
| `KeepAliveService` | 常驻通知的前台服务（`connectedDevice` 类型），持有 18099 / 心跳 / 长轮询 / WebSocket；`START_STICKY` + 45 秒看门狗 |
| `KeepAliveJobService` | 15 分钟一次的持久化 Job 兜底（`setPersisted`，重启后仍在） |
| `TvActivity` | 只负责界面；`onDestroy` 不再停通道，打开界面会顺手确认服务在跑 |

其它变化：

- `Announcer` 失败后 15 秒重试（原来固定 5 分钟），电视刚开机 Wi-Fi 还没起来时也能尽快补报
- Android 13+ 首次打开 App 会请求通知权限；拒绝不影响前台服务，只是看不到常驻通知
- Android 14 需要 `FOREGROUND_SERVICE_CONNECTED_DEVICE` + `CHANGE_WIFI_STATE` 才允许该类型前台服务

仍然做不到的：

- 用户在系统设置里「强行停止」App，或电视 ROM 的「自启动管理」禁止了本应用：广播不会送达，必须手动打开一次
- 部分电视的「内存清理/一键加速」会杀前台服务；Job 只能做到最长 15 分钟后复活，不能保证秒级恢复

## 视频不走 WebView（v1.2）


极米 M1 这类投影仪 WebView 解码能力弱，点标题进 `/video`、或点列表里的视频文件都会让渲染进程崩溃（表现为闪退）。

v1.2 起 WebView 只负责文件列表：

- 点标题（`/video`）→ 原生视频列表 `VideoListActivity`（拉 `/videos` 接口，遥控器上下选、OK 播）
- 点视频文件 / `/preview/<视频>` → 原生播放器 `PlayerActivity`（`VideoView`，OK 播放暂停、左右快退快进 10s、返回退出）
- 播放失败会提示「这台设备播不了这个格式」，不再影响页面

## 301 跳转（v1.3）

站点默认地址是 `http://`，nginx 会 301 到 https。原生取列表/播放都不一定自动跟随：

- `VideoListActivity` 手动跟 301/302/303/307/308（最多 5 跳）
- `PlayerActivity` 对非 IP/localhost 的 `http://` 直接升级成 `https://`，播放失败还会换协议重试一次

## 上报局域网地址，服务器直接推（v1.4 起，v1.6 改成按需探测）

v1.3 及以前只有一条路：电视每 3 秒去问**它配置的那一台**服务器「有要播的吗」。所以换域名、换实例，
都得到电视上按菜单键改地址——投屏能力和「电视连的是谁」绑死了。

v1.4 起电视在 `18099` 端口常驻一个最小 HTTP 服务：

- `GET /ping` 报身份（含版本号）、`POST /play?file=&base=&seq=` 播片、`POST /stop` 退出
- 服务器记住这台电视的地址后，手机点「投屏」直接 `POST http://<电视IP>:18099/play`，不必等它轮询，
  也不再要求「手机用的那台 = 电视连的那台」
- 回执仍然是播放器 `onPrepared` 时的 `/api/cast/ack`：推过去只代表电视收到了指令，真播起来才显示「已投屏」

v1.6 把「谁在说话」倒过来了：

- **电视不再定时上报**（v1.4/1.5 每 10 秒两次 POST，一天上万次），只在启动时报一次地址
- **在线状态由服务器探测**：`GET /api/cast/status` 时服务器自己 `GET http://<电视IP>:18099/ping`（结果缓存 3 秒）
- 电视地址来源优先级：环境变量 `OCS_TV_HOSTS`（`ip[:port]`，逗号分隔）> 上次成功/上报的地址（落盘到
  `<LOG_DIR>/tv_address.json`）> 旧版 App 的心跳。三者都没有就退回轮询通道
- 待机时电视零流量；IP 变了只要在电视上重开一次 App（会重新报一次）或改环境变量

为什么不用 SSDP/mDNS：组播是链路本地的，电视在 192.168.0.x、OCS 卡片在 192.168.8.x（隔着 NAT），
广播/组播过不去。服务器单播探测是这套网络里唯一稳定可行的等价方案。

## 升级（v1.6 起电视上直接点「TV版」）

v1.5 及以前，WebView 没有 `DownloadListener`，点首页右上角的「TV版」是死链接。
v1.6 加上了：下载到 App 私有目录 → 通过内置的 `ApkProvider`（content://）交给系统安装器，
Android 8+ 会先跳到「安装未知应用」授权页。

从 v1.5 升到 v1.6 需要**手动装一次**（旧版本点不动那个链接）：在电视浏览器里打开
`https://ocs.dimond.top/ocstv.apk`，或者在手机上装好后用电视的应用商店/U 盘装。之后再升级点「TV版」就行。

## 崩溃处理（v1.1）

点首页标题会跳到 /video 视频页，电视上的 WebView 渲染进程容易在这类重页面上崩（内存小 / 解码不支持）。

v1.1 起接管了 WebViewClient.onRenderProcessGone：渲染进程挂掉时不再连带杀掉 App，而是提示一句、重建 WebView 并退回文件列表；/video 连续崩两次就直接回首页。加载失败会显示一个深色错误页（提示用「菜单」键换服务器）。

## 快速切换：ready 后再 seek / ack（1.49，`TvHttpServer.VER = 1.23`）

服务端快速切 A→B→C 时只把最后一个文件推给电视，切换中收到的 ctl 先暂存、等 ack 后再 flush。
电视侧必须配合，否则播放器在 prepare/首帧前被 seek 会反复缓冲：

- `PlayerActivity` 新增 `playerReady`（onPrepared）与 pending 状态：ready 前的 ctl 只保留**最后一条**
  pos/paused/rate，不碰 VideoView；切视频/停止立即清空；旧 seq/epoch 的 ctl 直接丢弃。
- `onPrepared` 后先应用一次最后 pending（只 seek 一次），再回 ack；`TvHttpServer` 反向 WS 的 cast
  不再提前 ack，ack 统一由播放器 ready 后发送，服务端据此 flush 最后位置，顺序不会反。
- `/state` 增加 `ready`、`pending`、`pendingPos`、`seeks`、`ctls`、`buffered`、`ignored`、`acked`，
  用来断言切换期间没有反复 seek。

验证（202，2026-12-05）：A→B→C 快速切换最终 C、ready 前 `seeks=0`、ready 后只 seek 一次到 300s；
ready 前 13 条 ctl 洪泛全部只暂存（`seeks=0`），ready 后一次 seek 到最后位置；暂停/2x/停止正常；201 零操作。

## 已知限制

- 还是 WebView 壳，页面本身不是为电视设计的；焦点框靠 JS 描边，个别元素（如纯文字）不可点
- 视频播放依赖设备自带的 H.264/HLS 解码能力；个别盒子播不了 mkv
- 仍依赖 WebView 壳和电视自带解码器；1.41 已在极米 XGIMI TV（Android 9，192.168.8.203）上验证固定顺序、全部 registry 项保留、OCS/ODS/OAS/OBS/202 实际探测可达、201 未探测/零 HTTP，遥控器按键用 adb 注入方向键/OK 验证
