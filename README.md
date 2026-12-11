# cloud-agent-relay

**Turn walled-garden cloud computer desktop agents (Grok Bot, Meta Muse, ChatGPT Dot) into headless, programmatic workers for your local AI coding agents (Claude Code, Codex, Cursor, Antigravity) — over your private Tailscale network, with zero foreground UI screen-clicking.**

[English](#why-this-exists) · [中文说明](#中文说明)

---

## Why This Exists

Desktop "Cloud Computer" AI apps like **Grok Bot** (Anysphere), **Meta Muse**, and **ChatGPT Dot** give you an isolated Linux cloud VM with a real browser, persistent login sessions, and independent cloud egress. However, their persistent cloud agents expose **no local CLI, SDK, or localhost RPC API**: local terminal coding agents cannot dispatch tasks to them or retrieve output files programmatically.

`cloud-agent-relay` bridges all three platforms cleanly using **each platform's most reliable wakeup mechanism** + a **zero-dependency private Tailscale HTTP + SQLite relay** running on your NAS or home server:

```
Local Coding Agent (Claude Code / Codex / Cursor / Antigravity)
        │  cloud-dispatch submit --to <grokbot|dots|muse> ... --wait --out ./results/
        ▼
  ┌──────────────────────────────────────────────────────────────────────────────────┐
  │  cloud-agent-relay (Synology NAS / Linux Server on Tailscale)                    │
  │  http://100.64.0.10:18900  ·  Python 3.8+ stdlib + SQLite (WAL)                  │
  │  Private tailnet bind only (never 0.0.0.0) + Bearer Token auth                   │
  └───────────▲─────────────────────────────────▲──────────────────────────▲─────────┘
              │                                 │                          │
   Official HTTPS Webhook           OpenCLI 1s Background          Outbound Port 3130
   Doorbell (<1s) +                 Chrome Slack Web Doorbell      HTTP CONNECT Tunnel
   Tailscale Direct                 + Connected Mac Client         (30s zero-quota Hook)
              ▼                                 ▼                          ▼
    ┌───────────────────┐             ┌───────────────────┐      ┌───────────────────┐
    │     Grok Bot      │             │    ChatGPT Dot    │      │     Meta Muse     │
    │ Free-form tasks,  │             │ Free-form tasks,  │      │ Pure-parameter    │
    │ input files,      │             │ input files,      │      │ read-only jobs:   │
    │ synced browser,   │             │ persistent Dot    │      │ fetch_urls,       │
    │ + direct Mac write│             │ browser & memory  │      │ web_search,       │
    └───────────────────┘             └───────────────────┘      │ page_monitor      │
                                                                 └───────────────────┘
```

## Supported Cloud Agents & Capabilities

| Target (`--to`) | Wake & Transport | Supported Workloads | Typical Latency | Safety & Platform Guardrails |
|---|---|---|---|---|
| **`grokbot`** | Enqueues on Tailscale relay + rings official HTTPS Webhook -> runs `ensure-tailscale.sh` -> claims & uploads over Tailscale | **Arbitrary free-form instructions**, input file attachments (`--attach`), multi-step browser research, synced login sessions, optional direct write to connected Macs | ~40–120s | Respects Grok Bot safety boundaries; wakes hibernated `tailscaled` in ~50ms |
| **`dots`** *(ChatGPT Dot)* | Enqueues on Tailscale relay + sends 1s silent background Chrome Slack Web DM via `opencli --window background` (zero `bot_id`, zero focus theft, auto-closes tab) -> runs `dots_client.py` on connected Mac | **Arbitrary free-form instructions**, input file attachments (`--attach`), persistent Dot cloud browser & long-term memory, optional direct write to connected Macs | ~90–210s | Avoids Slack OAuth `bot_id` ingress filtering; 100% of files & status travel over your private Tailscale relay |
| **`muse`** | Native 30s Hook (`silent` exit uses **zero** LLM quota when idle) via port `3130` `HTTP CONNECT` tunnel | **3 read-only parameterized templates** (`fetch_urls`, `web_search`, `page_monitor`) | ~40–90s | Strips free-form `instruction` strings to work harmoniously with Muse's Prompt-Injection Sentinel |

## Features

- **Zero External Server Dependencies**: Pure Python 3.8+ standard library (`http.server`, `sqlite3` WAL, `urllib`, `http.client`). Runs out of the box on any Synology NAS Docker image (`python:3.11-slim-bookworm`), Raspberry Pi, or cloud VM.
- **Private by Construction**: Never exposes your task queue to the public internet; binds strictly to your Tailscale IP (`100.x.y.z`), authenticates with constant-time Bearer token comparison (`secrets.compare_digest`), and sanitizes Unicode/CJK filenames against path traversal.
- **Proxy-Proof Local CLI**: `cli/cloud_dispatch.py` explicitly bypasses local `HTTP_PROXY` / `HTTPS_PROXY` when talking to your `100.x.y.z` Tailscale relay so local proxy tools (Clash / Surge / mitmproxy) never hijack internal mesh traffic.
- **Ready-to-Use AI Agent Skill**: Drop [`skill/`](./skill/SKILL.md) into `~/.claude/skills/`, `~/.codex/skills/`, or `~/.agents/skills/` so Claude Code, Codex, and Antigravity can delegate web-browsing jobs autonomously.

## Quick Start

### 1. Deploy the Relay on Your NAS / Linux Host

```bash
git clone https://github.com/lenon1007/cloud-agent-relay.git
cd cloud-agent-relay

cp .env.example .env
# Edit .env with your NAS Tailscale IP (NAS_HOST) and SSH username (NAS_USER)
bash server/deploy_nas.sh
```

This generates `~/.config/cloud-agent-relay/token` (`chmod 600`), writes `~/.config/cloud-agent-relay/config.json`, starts the persistent `cloud-agent-relay` Docker container on `${NAS_HOST}:18900`, and verifies `health`.

### 2. Connect Your Cloud Agents

- **Grok Bot**: Follow [`bots/grokbot/INSTALL.md`](./bots/grokbot/INSTALL.md) (install `client.py` + `ensure-tailscale.sh` + create 1 Webhook Routine using [`ROUTINE_PROMPT.md`](./bots/grokbot/ROUTINE_PROMPT.md)).
- **ChatGPT Dot**: Follow [`bots/dots/INSTALL.md`](./bots/dots/INSTALL.md) (install standalone `bots/dots/client.py` on your connected Mac + save your Slack Web DM URL to `~/.config/cloud-agent-relay/dots_slack_dm_url`).
- **Meta Muse**: Follow [`bots/muse/INSTALL.md`](./bots/muse/INSTALL.md) (install `client.py` + `agent-bridge.sh` + register the `agent-bridge` Hook via Muse's native Hook tool).

### 3. Dispatch Tasks & Pull Artifacts

```bash
ln -sf "$(pwd)/cli/cloud_dispatch.py" ~/.local/bin/cloud-dispatch
chmod +x cli/cloud_dispatch.py

# Check relay and worker status
cloud-dispatch health

# 1) Free-form browser collection task -> Grok Bot
cloud-dispatch submit --to grokbot \
  --attach ./tickers.txt \
  "Browse the latest official announcements for each ticker, summarize key changes, and output summary.md, result.json, and events.csv" \
  --format json --wait --out ./out_grokbot

# 2) Free-form browser collection task -> ChatGPT Dot
cloud-dispatch submit --to dots \
  --attach ./urls.txt \
  "Open the target pages with your cloud browser, extract the top 5 items, and output summary.md, result.json, and top5.csv" \
  --format json --wait --out ./out_dots

# 3) Parameterized read-only job -> Meta Muse
cloud-dispatch submit --to muse \
  --job-type fetch_urls \
  --params '{"urls":["https://news.ycombinator.com/"],"max_items":5}' \
  --format json --wait --out ./out_muse
```

### 4. Install as a Skill for Claude Code / Codex / Antigravity

```bash
ln -s "$(pwd)/skill" ~/.claude/skills/cloud-agent-relay
ln -s "$(pwd)/skill" ~/.codex/skills/cloud-agent-relay
```

## Running Tests

```bash
python3 -m unittest discover -s tests -v
```

---

## 中文说明

**把三款封闭的桌面云电脑（Grok Bot、ChatGPT Dot、Meta Muse）变成可被本机终端 Agent（Claude Code、Codex、Cursor、Antigravity）命令行无人值守调度的「外包浏览器采集员」——数据全程走私有 Tailscale 内网，不抢鼠标键盘焦点。**

### 核心设计

1. **为什么需要自家 NAS / 内网接力站**：
   - 三款桌面云电脑都自带云端 Linux 虚拟机和真实浏览器，但常驻 Agent 没有开放本地 CLI 或 SDK；同时主力电脑休眠关机时，纯本机直传容易断档丢件。
   - 在 7×24 在线的群晖 NAS（或任意 Linux 小主机）上跑一个**零第三方依赖**的 Python 3.8+ + SQLite (WAL) 中转站，只绑定 Tailscale 内网 IP（绝不暴露公网 `0.0.0.0`），派单与收货完全解耦。
2. **三台云电脑各走最顺手的唤醒与回传通道**：
   - **Grok Bot（自由指令 + 登录态采集）**：`cloud-dispatch` 先把任务单与附件存入 NAS，再自动请求官方 HTTPS Webhook 秒级唤醒例行任务；云电脑先跑 `ensure-tailscale.sh`（50 毫秒唤醒休眠的 `tailscaled`），直连 Tailscale 领活并回传 `summary.md`、`result.json`、CSV。
   - **ChatGPT Dot（自由指令 + 常驻记忆与云浏览器）**：因 OpenAI 的 Slack 网关在入口层直接过滤一切带 `bot_id` 的 Slack OAuth API 消息，`cloud-dispatch` 通过 OpenCLI 在已登录 Slack 网页版的 Chrome 后台标签页（`--window background`）静默发出一条真人 WebSocket 私信门铃并即刻关闭临时标签页（无需安装 `Slack.app`、不弹窗、不抢焦点）；Dot 秒级唤醒后用云浏览器完成采集，并借道已连接常开 Mac 上的 `dots_client.py` 将产物整包回传 NAS。
   - **Meta Muse（公开网页轻量巡检）**：云主机走原生 30 秒 Hook（队列为空时 `silent` 退出，**零额度消耗**），经出网代理 `3130` 端口建立 `HTTP CONNECT` 隧道连回 Tailscale 中转站；客户端强制执行纯参数只读白名单（`fetch_urls` / `web_search` / `page_monitor`），与 Muse 防提示词注入护栏天然兼容。

### 目录结构

- `server/broker.py`：Tailscale 内网任务中转站（Python 标准库 + SQLite WAL + Bearer Token 鉴权）
- `server/deploy_nas.sh`：读取 `.env` 一键部署到群晖 / Linux Docker 容器（幂等，不覆盖已有 Token 与数据库）
- `cli/cloud_dispatch.py`：本机派单与拉件 CLI（自动绕过本机 `HTTP_PROXY` 直连 Tailscale，自动触发 Webhook 或 OpenCLI 后台门铃）
- `bots/grokbot/`：Grok Bot 云电脑客户端、`ensure-tailscale.sh` 休眠唤醒脚本、Webhook 例行任务提示词与安装指南
- `bots/dots/`：ChatGPT Dot 已连接 Mac 侧独立客户端 `client.py` 与 OpenCLI 后台 Slack 网页门铃配置指南
- `bots/muse/`：Meta Muse 云主机客户端、30 秒 Hook 脚本、原生 Hook 定义模板与安装指南
- `skill/SKILL.md`：开箱即用的 Claude Code / Codex / Antigravity 技能定义
- `tests/test_relay.py`：全链路单元与端到端集成测试

## License

[MIT](./LICENSE)
