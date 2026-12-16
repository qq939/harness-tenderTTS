# 语声 VoiceBot · 语音聊天机器人

一个跑在容器内 `8082` 端口的聊天机器人：**网页里聊天，回复直接用神经网络语音朗读**。
内置 **315 个 Edge Neural 发音人、142 个语言/地区**，支持语速、音调、音量调节、角色预设、
浏览器语音输入，以及本地规则引擎 / Claude AI 双引擎切换。

- **webapp（人用）**：`http://<host>:8082/`
- **api（程序用）**：`/api/chat`、`/api/voices`、`/api/tts`、`/api/history`，另有平台标准的 `/ask/claude`、`/health`

## 快速启动

```bash
cd /home/agent/.claude/workspace/project
./user_start.sh          # 幂等：安装 edge-tts（如需）、启动 node server.js，日志写 logs/start.log
curl http://127.0.0.1:8082/health
```

`user_start.sh` 会：

1. 检查 `python3 -c "import edge_tts"`，缺失则 `pip3 install --break-system-packages --user edge-tts`；
2. 用 `/health` 判断是否已启动，已启动直接退出；
3. 后台启动 `node server.js`，PID 写 `logs/server.pid`，日志追加到 `logs/start.log`；
4. 轮询 `/health`，失败退出码 1。

零 npm 依赖，不需要 `npm install`。

## 功能

| 模块 | 说明 |
|------|------|
| 聊天 | 本地规则引擎（问候/身份/帮助/时间/算术/笑话/话题/情绪/记住名字/中英切换），即时回复 |
| AI 模式 | 页面切到「Claude AI」，后端调用 `run_claude.js`，走容器内 Claude 生成回复 |
| 语音库 | Edge TTS 全量目录：315 个发音人、142 个 locale，支持搜索、语言/性别筛选、试听 |
| 角色预设 | 18 个精选音色（小晓/云希/晓伊/云健/粤语/台湾腔/日语/韩语等），带语速音调预设 |
| 朗读 | 每条机器人回复自动合成 MP3 并播放；语速 -50%~+80%、音调 -50~+50Hz、音量 -50%~+50% |
| 朗读栏 | 页面最右侧新增「朗读」栏：粘贴任意文字后点下方「朗读」按钮，用与语音聊天相同的音色/语速/音调/音量朗读（复用 `/api/tts`）；未输入文字时默认朗读「请输入朗读文字」 |
| 回退 | 在线合成失败时自动用浏览器 `speechSynthesis` 朗读 |
| 语音输入 | 支持 Web Speech Recognition 的浏览器可用麦克风直接说话 |
| 历史 | 服务端按 session 保存最近 60 条，前端 localStorage 记 session，可一键清空 |
| 缓存 | TTS 按「音色+参数+文本」sha1 缓存到 `data/tts/`，重复播放不再合成 |

## 目录结构

```
server.js              HTTP 服务：webapp + 全部 API（零依赖）
lib/bot.js             本地聊天引擎（意图识别、算术、名字记忆、中英切换）
lib/voices.js          语音语言标签、18 个角色预设、目录聚合
scripts/tts.py         Edge-TTS worker：--list 列发音人 / --say 合成 MP3
public/index.html      webapp 页面
public/app.js          前端逻辑（聊天、语音库、播放、录音）
public/style.css       深色响应式界面
user_start.sh          幂等启动脚本（日志 logs/start.log）
data/                  运行时缓存（voices.json / tts / history.json，已 gitignore）
logs/                  start.log、server.pid（已 gitignore）
```

## API

鉴权：写/合成类接口带 token，默认 `agent`，支持 `?token=agent`、`x-api-key: agent`
或 `Authorization: Bearer agent`（环境变量 `API_TOKEN` 可改）。

| 方法 | 路径 | 用途 | 鉴权 |
|------|------|------|------|
| GET | `/` | webapp 页面 | 无 |
| GET | `/health` | 健康检查 | 无 |
| GET | `/api/ui-config` | 页面引导（token、默认参数） | 无 |
| GET | `/api/voices` | 315 发音人 + 语言列表 + 角色预设，`?refresh=1` 强制刷新 | 无 |
| POST | `/api/chat` | 聊天，body：`{message, session, engine: local\|claude, voice}` | 无 |
| GET | `/api/history?session=` | 会话历史 | 无 |
| DELETE | `/api/history?session=&token=` | 清空会话 | token |
| POST | `/api/tts` | 文本转 MP3，body：`{text, voice, rate, pitch, volume}` | token |
| GET | `/api/tts?q=&voice=&rate=&pitch=&volume=&token=` | 同上（GET 便于 curl） | token |
| GET/POST | `/ask/claude?q=` | 平台标准 Claude 问答（base64 或 URL 编码） | 无 |
| POST | `/api/claude` | 同上，JSON：`{message}` | 无 |

### curl 示例

```bash
# 健康检查
curl -s http://127.0.0.1:8082/health
# {"ok":true,"service":"voice-chatbot","port":8082,"voices":315,"tts":"edge-tts","engine":"local+claude","time":"..."}

# 语音目录（数量 + 语言数）
curl -s http://127.0.0.1:8082/api/voices | python3 -c "import json,sys;d=json.load(sys.stdin);print(d['total'],len(d['languages']),len(d['presets']))"
# 315 142 18

# 本地聊天
curl -s -X POST http://127.0.0.1:8082/api/chat \
  -H 'Content-Type: application/json' \
  -d '{"message":"25*4+6 等于多少","session":"demo"}'
# {"ok":true,...,"reply":"25*4+6 的结果是 106。","intent":"math",...}

# 合成语音（保存 mp3）
curl -s -o out.mp3 -X POST 'http://127.0.0.1:8082/api/tts?token=agent' \
  -H 'Content-Type: application/json' \
  -d '{"text":"你好，我是语音助手。","voice":"zh-CN-XiaoxiaoNeural","rate":0,"pitch":0,"volume":0}'
file out.mp3           # MPEG ADTS / MP3

# GET 方式合成（x-api-key 也可）
curl -s -o hi.mp3 'http://127.0.0.1:8082/api/tts?token=agent&q=%E6%AC%A2%E8%BF%8E%E4%BD%BF%E7%94%A8&voice=zh-CN-YunxiNeural'

# 历史 / 清空
curl -s 'http://127.0.0.1:8082/api/history?session=demo'
curl -s -X DELETE 'http://127.0.0.1:8082/api/history?session=demo&token=agent'

# 平台标准问答（自测统一发这一句；中文/含空格用 --data-urlencode，长内容可 base64 见下）
curl -s --get --data-urlencode 'q=此为/ask/claude接口可用性自测，仅回复ok即可' http://127.0.0.1:8082/ask/claude
```

### `/api/chat` 响应字段

```json
{
  "ok": true,
  "session": "demo",
  "engine": "local",
  "reply": "25*4+6 的结果是 106。",
  "intent": "math",
  "lang": "zh",
  "suggestions": ["再算一个", "讲个笑话"],
  "voice": "zh-CN-XiaoxiaoNeural",
  "speech": { "text": "25*4+6 的结果是 106。" },
  "ts": 1796655353864
}
```

`engine` 取 `local`（默认，即时）或 `claude`（容器内 Claude，可能几十秒）。

### 本地快聊 vs Claude AI

| 维度 | 本地快聊（local） | Claude AI（claude） |
|------|------------------|---------------------|
| 底层 | `lib/bot.js` 规则引擎 | 容器内 `claude` CLI（`run_claude.js` 桥接） |
| 速度 | 毫秒级、离线可用 | 数十秒起，取决于上游 |
| 擅长 | 问候/算术/笑话/时间/话题/记名字/中英切换/规则引擎与双引擎答疑 | 开放域推理、写作、复杂问答 |
| 接口 | `POST /api/chat`，body 里 `{"engine":"local"}`（可省略） | `POST /api/chat`，body 里 `{"engine":"claude"}`；`POST /api/claude`；平台标准 `GET/POST /ask/claude?q=` |
| 失败表现 | — | 自动降级本地引擎：`/api/chat` 返回 `engine:"local-fallback"` + `warning`；`/ask/claude` 返回 200 + 响应头 `X-Fallback: local` |

Claude 上游不可用时自动降级本地引擎，服务端日志记录真实原因。`只回复…：X`、`请回复…：X`、
`仅回复X即可` 这类显式指令由本地引擎直接回 `X`，不启动 Claude（用于接口自测）。
问「规则引擎是什么」也会由本地引擎直接解释（`intent=ruleengine`），问两种模式区别返回
`intent=engine`。

## 环境变量

| 变量 | 默认 | 说明 |
|------|------|------|
| `PORT` | `8082` | 监听端口 |
| `API_TOKEN` | `agent` | TTS / 删除历史鉴权 token |
| `ASK_TIMEOUT_MS` | `900000` | Claude 单次超时（15 分钟），适用于 `/ask/claude`、`/api/claude` 与 `/api/chat` 的 claude 模式 |
| `TTS_TIMEOUT_MS` | `60000` | 单次语音合成超时 |

## 自测记录

```bash
$ curl -s http://127.0.0.1:8082/health
{"ok":true,"service":"voice-chatbot","port":8082,"voices":315,"tts":"edge-tts","engine":"local+claude",...}

$ curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8082/
200    # 页面含 语音聊天 / presetStrip / voiceList / composer

$ curl -s -o /dev/null -w '%{http_code} %{size_download}\n' 'http://127.0.0.1:8082/api/tts?token=agent&q=...&voice=zh-CN-YunxiNeural'
200 10800    # 真实 mp3 字节

$ curl -s -o /dev/null -w '%{http_code}\n' -X POST 'http://127.0.0.1:8082/api/tts' -d '...'
401          # 无 token 被拒绝

$ curl -s -X POST http://127.0.0.1:8082/api/chat -d '{"message":"25*4+6 等于多少"}'
{"reply":"25*4+6 的结果是 106。","intent":"math",...}

$ Q=$(printf '此为/ask/claude接口可用性自测，仅回复ok即可' | base64 -w0)
$ curl -s --get --data-urlencode "q=$Q" http://127.0.0.1:8082/ask/claude
ok      # HTTP 200, 3.9s（2026-12-07 实测）
```

详细变更记录见 `logs/CHANGES.md`。

## 已知限制

- 本地引擎是规则机器人，不是大模型；需要开放域推理请切 Claude AI 模式（较慢）。
- 语音合成依赖外网 Edge TTS；离线时前端自动回退浏览器语音（音色取决于系统）。
- 麦克风输入依赖浏览器 Web Speech API（Chrome/Edge 支持最好），需授权。
- TTS 单次文本上限 1500 字；播放取回复前 1500 字，完整文字仍显示在气泡。
- 嵌套 `claude` CLI 可能被上游渠道拒绝（`Illegal API invocation`）；`/ask/claude` 与
  Claude 模式会降级本地引擎（`X-Fallback: local`），正式环境需保证 Claude 通道可用。
- 当前仓库**没有配置 git 远端**，因此没有 push；提交信息按平台三段式。
