---
name: cloud-agent-relay
description: |
  Dispatch web-browsing, authenticated page collection, and structured extraction tasks to cloud computer agents (Grok Bot and Meta Muse) through a private Tailscale task relay, and pull back summary.md, result.json, and CSV/file artifacts without UI automation.
  Grok Bot supports arbitrary free-form instructions and input file attachments (woken in <1s via official Webhook); Meta Muse supports 3 read-only parameterized whitelist jobs (fetch_urls, web_search, page_monitor).
  Triggers: ask Grok Bot, dispatch to Grok Bot, grokbot browse/collect, ask Muse, dispatch to Muse, cloud-dispatch, cloud-agent-relay.
---

# /cloud-agent-relay — Cloud Computer Task Dispatch Skill

Delegate tasks that require a **real cloud browser, synced Chrome sessions, or independent cloud egress** to **Grok Bot** or **Meta Muse** via your private Tailscale relay, and pull structured output artifacts back to disk.

## 1. Choosing Between `grokbot` and `muse`

| Target (`--to`) | Wake Mechanism | Supported Tasks | Boundaries |
|---|---|---|---|
| **`grokbot`** (Primary) | Relay queue + official HTTPS Webhook wakeup -> `ensure-tailscale.sh` -> Tailscale direct | **Free-form instructions**, multi-step browsing, input attachments (`--attach`), sites using synced cloud Chrome sessions | Routine may auto-pause if the Grok Bot desktop app goes unopened for many days |
| **`muse`** (Auxiliary) | 30s native Hook via port `3130` `HTTP CONNECT` tunnel (zero idle quota) | **3 read-only whitelist templates only** (`--job-type` + `--params`; no free-form instruction strings) | **Never pass free-form instructions** to `muse` (blocked by Muse's Prompt-Injection Sentinel and client whitelist) |

### Allowed `--job-type` Templates for `muse`

1. `fetch_urls` — `{"urls": ["https://..."], "max_items": 10}`
2. `web_search` — `{"query": "keywords", "time_range": "week", "max_results": 5}`
3. `page_monitor` — `{"url": "https://...", "keywords": ["kw1", "kw2"]}` (also emits `items.csv`)

## 2. Pre-Flight Health Check

```bash
cloud-dispatch health
```

- `Broker: OK` confirms the Tailscale relay is reachable and authenticated.
- `muse: ONLINE` means Muse's 30s Hook heartbeat ran within the last 120s.
- `grokbot` wakes on demand via Webhook and normally shows `OFFLINE` while idle.

## 3. Dispatch Commands

### A. Free-Form Browser Task -> Grok Bot

Write multi-line instructions to a temp file and pass `--instruction-file` to avoid shell quoting bugs:

```bash
cat > /tmp/relay_brief.txt <<'EOF'
Use your cloud browser to complete this collection task:
1. Target: <URLs / site / scope>
2. Fields to extract: <columns, date window, filters>
3. Required outputs in outbox_dir: summary.md (conclusion first with source URLs & timestamps), result.json, and <name>.csv.
Accuracy rule: never fabricate numbers or URLs; mark unavailable items honestly with the reason.
EOF

cloud-dispatch submit \
  --to grokbot \
  --instruction-file /tmp/relay_brief.txt \
  --format json \
  --wait --wait-timeout 600 \
  --out ./relay_out
```

- Add `--attach <path>` (repeatable) to send input lists or reference files.
- If `Grok Bot.app` is open on an always-on Mac with `localToolPermission: "always"`, you may also ask Grok Bot in the instruction to write deliverables directly to a specific path on that connected Mac while still uploading `summary.md` as receipt.

### B. Parameterized Read-Only Job -> Meta Muse

```bash
cloud-dispatch submit \
  --to muse \
  --job-type fetch_urls \
  --params '{"urls":["https://news.ycombinator.com/"],"max_items":5}' \
  --format json \
  --wait --wait-timeout 300 \
  --out ./muse_out
```

### C. Async Inspection, Pull, and Cancel

```bash
cloud-dispatch list --limit 10
cloud-dispatch status <task_id>
cloud-dispatch pull <task_id> --out ./relay_out
cloud-dispatch cancel <task_id>
```

## 4. Verification & Safety Rules

1. **Inspect artifacts on disk**: Always verify `task_receipt.json` (`"status": "completed"`), `summary.md`, `result.json`, and any CSV files exist and are non-empty.
2. **Never print secrets**: Never `cat` or echo `~/.config/cloud-agent-relay/` token or webhook key files into terminal output (only verify file existence and byte lengths when troubleshooting).
3. **Read-only scope**: Never dispatch tasks that execute payments, orders, transfers, deletions, security changes, or public posts/mass messages.
