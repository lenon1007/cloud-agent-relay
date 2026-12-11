# cloud-agent-relay

**Turn walled-garden cloud computer desktop agents (Grok Bot, Meta Muse) into headless, programmatic workers for your local AI coding agents (Claude Code, Codex, Cursor, Antigravity) — over your private Tailscale network, with zero UI screen-clicking.**

[English](#why-this-exists) · [中文说明](#中文说明)

---

## Why This Exists

Desktop "Cloud Computer" AI apps like **Grok Bot** (Anysphere) and **Meta Muse** give you an isolated Linux cloud VM with a real browser, synced Chrome sessions, and residential/cloud network egress. However, they have **no local CLI, SDK, or localhost RPC API**: local terminal coding agents cannot dispatch tasks to them or retrieve output files programmatically.

`cloud-agent-relay` bridges that gap cleanly using **each platform's official/native background mechanism** + a **zero-dependency private Tailscale HTTP + SQLite relay** running on your NAS or home server:

```
Local Coding Agent (Claude Code / Codex / Cursor / Antigravity)
        │  cloud-dispatch submit ... --wait --out ./results/
        ▼
  ┌──────────────────────────────────────────────────────────────────┐
  │  cloud-agent-relay (Synology NAS / Linux Server on Tailscale)    │
  │  http://100.64.0.10:18900  ·  Python 3.8+ stdlib + SQLite (WAL)  │
  │  Private tailnet bind only (never 0.0.0.0) + Bearer Token auth   │
  └─────────────────────▲───────────────────────────▲────────────────┘
                        │                           │
     Official HTTPS     │ Tailscale TUN             │ Outbound Port 3130
     Webhook Doorbell   │ Direct Pull/Upload        │ HTTP CONNECT Tunnel
     (<1s wakeup)       │                           │ (30s zero-quota Hook)
                        ▼                           ▼
              ┌───────────────────┐       ┌───────────────────┐
              │     Grok Bot      │       │     Meta Muse     │
              │ Free-form tasks,  │       │ Pure-parameter    │
              │ input files,      │       │ read-only jobs:   │
              │ synced browser    │       │ fetch_urls,       │
              │ sessions, CSV/MD  │       │ web_search,       │
              │ + optional direct │       │ page_monitor      │
              │ write to local Mac│       │                   │
              └───────────────────┘       └───────────────────┘
```

## Supported Cloud Agents & Capabilities

| Target (`--to`) | Wake & Transport | Supported Workloads | Typical Latency | Safety & Platform Guardrails |
|---|---|---|---|---|
| **`grokbot`** | Enqueues on Tailscale relay + rings official HTTPS Webhook -> runs `ensure-tailscale.sh` -> claims & uploads over Tailscale | **Arbitrary free-form instructions**, input file attachments (`--attach`), multi-step browser research, synced login sessions, optional direct write to connected Macs | ~40–120s | Respects Grok Bot safety boundaries; wakes hibernated `tailscaled` in ~50ms |
| **`muse`** | Native 30s Hook (`silent` exit uses **zero** LLM quota when idle) via port `3130` `HTTP CONNECT` tunnel | **3 read-only parameterized templates** (`fetch_urls`, `web_search`, `page_monitor`) | ~40–90s | Strips free-form `instruction` strings to work harmoniously with Muse's Prompt-Injection Sentinel |
| **`dots`** *(ChatGPT Dot)* | Built-in `Scheduled` cloud runs -> executes `client.py` (`target="dots"`) on an always-on connected Mac (`exec-server`) | **Scheduled batch queues** requiring Dot's persistent logged-in cloud browser *(for on-demand stateless cloud Playwright, call bundled `codex exec --cloud --json` directly)* | Per schedule | No HTTP Webhook; Slack OAuth `chat.postMessage` carries `bot_id` and is filtered at ingress (see [`bots/dots/INSTALL.md`](./bots/dots/INSTALL.md)) |

## Features

- **Zero External Dependencies**: Pure Python 3.8+ standard library (`http.server`, `sqlite3` WAL, `urllib`, `http.client`). Runs out of the box on any Synology NAS Docker image (`python:3.11-slim-bookworm`), Raspberry Pi, or cloud VM.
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

Or run locally without Docker:

```bash
python3 -c 'import secrets; print(secrets.token_hex(32))' > /tmp/relay.token
python3 server/broker.py --host 127.0.0.1 --port 18900 --data-dir /tmp/relay_data --token-file /tmp/relay.token
```

### 2. Connect Grok Bot and/or Meta Muse

- **Grok Bot**: Follow [`bots/grokbot/INSTALL.md`](./bots/grokbot/INSTALL.md) (install `client.py` + `ensure-tailscale.sh` + create 1 Webhook Routine using [`ROUTINE_PROMPT.md`](./bots/grokbot/ROUTINE_PROMPT.md)).
- **Meta Muse**: Follow [`bots/muse/INSTALL.md`](./bots/muse/INSTALL.md) (install `client.py` + `agent-bridge.sh` + register the `agent-bridge` Hook via Muse's native Hook tool).

### 3. Dispatch Tasks & Pull Artifacts

```bash
# Optional symlink onto PATH
ln -sf "$(pwd)/cli/cloud_dispatch.py" ~/.local/bin/cloud-dispatch
chmod +x cli/cloud_dispatch.py

# Check relay and worker status
cloud-dispatch health

# 1) Dispatch a free-form browser collection task to Grok Bot (with optional input attachment)
cloud-dispatch submit --to grokbot \
  --attach ./tickers.txt \
  "Browse the latest official announcements for each ticker, summarize key changes, and output summary.md, result.json, and events.csv" \
  --format json --wait --out ./out_grokbot

# 2) Dispatch a parameterized read-only job to Meta Muse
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

**把封闭的桌面云电脑（Grok Bot、Meta Muse）变成可被本机终端 Agent（Claude Code、Codex、Cursor、Antigravity）命令行无人值守调度的「外包浏览器采集员」——全程走私有 Tailscale 内网，无需模拟鼠标点屏幕。**

### 核心设计

1. **为什么需要自家 NAS / 内网接力站**：
   - Grok Bot 与 Meta Muse 都自带云端 Linux 虚拟机和真实浏览器，但桌面端没有开放本地 CLI 或 SDK；同时主力笔记本/台式机休眠关机时，纯本机直传容易断档丢件。
   - 在 7×24 在线的群晖 NAS（或任意 Linux 小主机）上跑一个**零第三方依赖**的 Python 3.8+ + SQLite (WAL) 中转站，只绑定 Tailscale 内网 IP（绝不暴露公网 `0.0.0.0`），派单与收货完全解耦。
2. **两台云电脑各走最顺手的原生通道**：
   - **Grok Bot（主力，自由指令 + 登录态采集）**：`cloud-dispatch` 先把任务单与附件存入 NAS，再自动请求 Grok Bot 官方 HTTPS Webhook 秒级唤醒例行任务；云电脑先跑 `ensure-tailscale.sh`（50 毫秒唤醒休眠掉线的 `tailscaled`），直连 Tailscale 领活并将 `summary.md`、`result.json`、CSV 回传 NAS（若常开 Mac 上挂着 `Grok Bot.app`，还可在指令中点名直写该 Mac 本地目录）。
   - **Meta Muse（辅助，公开网页轻量巡检）**：云主机走原生 30 秒 Hook（队列为空时 `silent` 退出，**零额度消耗**），通过出网代理主机 `3130` 端口建立 `HTTP CONNECT` 隧道连回 Tailscale 中转站；客户端强制执行纯参数只读白名单（`fetch_urls` / `web_search` / `page_monitor`）并剥离自由指令字段，与 Muse 后台防提示词注入护栏天然兼容。

### 目录结构

- `server/broker.py`：Tailscale 内网任务中转站（Python 标准库 + SQLite WAL + Bearer Token 鉴权）
- `server/deploy_nas.sh`：读取 `.env` 一键部署到群晖 / Linux Docker 容器（幂等，不覆盖已有 Token 与数据库）
- `cli/cloud_dispatch.py`：本机派单与拉件 CLI（自动绕过本机 `HTTP_PROXY` 直连 Tailscale，支持自动触发公网 Webhook）
- `bots/grokbot/`：Grok Bot 云电脑客户端、`ensure-tailscale.sh` 休眠唤醒脚本、Webhook 例行任务提示词与安装指南
- `bots/muse/`：Meta Muse 云主机客户端、30 秒 Hook 脚本、原生 Hook 定义模板与安装指南
- `skill/SKILL.md`：开箱即用的 Claude Code / Codex / Antigravity 技能定义
- `tests/test_relay.py`：全链路单元与端到端集成测试

## License

[MIT](./LICENSE)
