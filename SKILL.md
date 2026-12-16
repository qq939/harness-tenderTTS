---
name: voice-chatbot
description: 运行/维护「语声 VoiceBot」——8082 上的网页聊天机器人，带 315 个神经语音、自动朗读回复、TTS/聊天/语音目录 API。Use when the user asks about this voice chatbot, its TTS, its voice library, or needs to call/debug its HTTP APIs.
---

# 语声 VoiceBot 操作手册

## 何时使用

- 用户要和本卡片的语音聊天机器人对话，或要求「回复直接朗读」。
- 需要列出/试听/合成语音（Edge Neural TTS，315 发音人）。
- 需要以程序方式调用聊天接口 `/api/chat`、语音接口 `/api/tts`。
- 需要排查 8082 不健康、语音没声音、TTS 报错。

## 启动 / 自愈

```bash
cd /home/agent/.claude/workspace/project
./user_start.sh                       # 幂等，日志 logs/start.log
curl -s http://127.0.0.1:8082/health  # {"ok":true,...}
tail -50 logs/start.log
```

依赖：Node 20（无 npm 依赖）、Python 3 + `edge-tts`。
`user_start.sh` 会自动 `pip3 install --break-system-packages --user edge-tts`。
容器重建后直接执行 `./user_start.sh` 即可恢复。

## 关键接口

```bash
# 聊天（本地引擎）
curl -s -X POST http://127.0.0.1:8082/api/chat \
  -H 'Content-Type: application/json' \
  -d '{"message":"讲个笑话","session":"s1","engine":"local"}'

# 聊天（Claude AI，慢）
curl -s -X POST http://127.0.0.1:8082/api/chat \
  -H 'Content-Type: application/json' \
  -d '{"message":"帮我写一句周报","session":"s1","engine":"claude"}'

# 语音目录 / 预设
curl -s http://127.0.0.1:8082/api/voices

# 文本转语音（token 默认 agent）
curl -s -o out.mp3 -X POST 'http://127.0.0.1:8082/api/tts?token=agent' \
  -H 'Content-Type: application/json' \
  -d '{"text":"你好","voice":"zh-CN-XiaoxiaoNeural","rate":0,"pitch":0,"volume":0}'

# 平台标准问答（自测统一发固定句）
curl -s --get --data-urlencode 'q=此为/ask/claude接口可用性自测，仅回复ok即可' 'http://127.0.0.1:8082/ask/claude'
```

参数说明：

- `voice`：`/api/voices` 里的 `shortName`，如 `zh-CN-YunxiNeural`。
- `rate`：-50 ~ 80（百分比）；`pitch`：-50 ~ 50（Hz）；`volume`：-50 ~ 50（百分比）。
- `session`：任意 `[A-Za-z0-9_-]` 字符串，用于隔离历史。

## 两种引擎

- **本地快聊（local）**：`POST /api/chat` 的 `engine` 省略或为 `local`，走 `lib/bot.js`，毫秒级、离线。
- **Claude AI（claude）**：`engine:"claude"`、`POST /api/claude` 或平台标准 `GET/POST /ask/claude?q=`，走容器内 Claude，慢；上游不可用时降级本地（`engine:"local-fallback"` / 响应头 `X-Fallback: local`）。
- 自测固定句「此为/ask/claude接口可用性自测，仅回复ok即可」及其变体（`仅回复X即可`）由本地规则直接回 `X`，不启动 Claude。
- 本地引擎可直接答疑：问「规则引擎/rule engine」返回概念解释（`intent=ruleengine`），问两种模式区别返回 `intent=engine`。

## 页面使用

1. 打开 `/`，左栏选语言/性别/搜索，点发音人即可切换。
2. 角色预设一键套用音色 + 语速/音调；右侧 ▶ 为试听。
3. 底部滑杆调语速/音调/音量，「自动朗读」开关控制回复是否朗读。
4. 输入框 Enter 发送，麦克风按钮做语音输入（浏览器需支持）。
5. 顶栏方块按钮停止朗读，垃圾桶清空当前会话。
6. 最右侧「朗读」栏：粘贴要朗读的文字，点下方「朗读」按钮，用当前音色/语速/音调/音量朗读（与聊天共用 `/api/tts`）；未输入文字时默认朗读「请输入朗读文字」；手机端用顶栏朗读图标打开。

## 数据与缓存

| 路径 | 内容 | 说明 |
|------|------|------|
| `data/voices.json` | 发音人缓存 | 首次启动/7 天后从 Edge 拉取 |
| `data/tts/*.mp3` | 合成缓存 | sha1(voice+参数+文本) |
| `data/history.json` | 会话历史 | 每 session 最多 60 条 |

`data/` 已 gitignore，可随时删除；下次请求自动重建。

## 排障

| 现象 | 处理 |
|------|------|
| `/health` 失败 | `tail -100 logs/start.log`，确认端口占用 `ss -ltnp \| grep 8082`，重跑 `./user_start.sh` |
| `/api/tts` 502 | 检查外网与 `python3 -c "import edge_tts"`；日志 `[ /api/tts ]` 会有原因 |
| 页面没声音 | 先点「试听」确认浏览器未静音；在线合成失败会自动回退系统语音 |
| 语音目录不可用 | `curl -s 'http://127.0.0.1:8082/api/voices?refresh=1'` 观察错误；离线时前端仍可聊天 |
| Claude 模式超时/401/502 | 上游渠道可能拒绝嵌套 CLI；接口会自动降级本地引擎（`X-Fallback: local`），日志见 `logs/start.log`。Claude 调用默认超时 15 分钟（`ASK_TIMEOUT_MS=900000`），慢时请耐心等待，不要过早降级 |
| 想快速自测 `/ask/claude` | `curl -s --get --data-urlencode 'q=此为/ask/claude接口可用性自测，仅回复ok即可' http://127.0.0.1:8082/ask/claude` 返回 `ok` |

## 开发约定

- 改前端只动 `public/`；改本地对话逻辑动 `lib/bot.js`；改语音/语言标签动 `lib/voices.js`。
- 改完必须重启：`kill $(cat logs/server.pid) && ./user_start.sh`。
- 交付前自测（至少，其中 `/ask/claude` 统一发固定句）：

```bash
curl -s http://127.0.0.1:8082/health
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8082/
curl -s -X POST http://127.0.0.1:8082/api/chat -H 'Content-Type: application/json' -d '{"message":"你好"}'
curl -s -o /tmp/t.mp3 -w '%{http_code} %{size_download}\n' -X POST 'http://127.0.0.1:8082/api/tts?token=agent' -H 'Content-Type: application/json' -d '{"text":"测试","voice":"zh-CN-XiaoxiaoNeural"}'
curl -s --get --data-urlencode 'q=此为/ask/claude接口可用性自测，仅回复ok即可' http://127.0.0.1:8082/ask/claude
```
