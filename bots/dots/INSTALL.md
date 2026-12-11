# ChatGPT Dot (`dots`) Integration Guide

## Empirical Architecture (`ChatGPT.app` v26.1209+)

1. **Why Slack OAuth API (`xoxp-...`) Fails — and Why Background Slack Web + Tailscale Relay Succeeds**:
   - ChatGPT Dot (`orbit / aeon`) has **no** inbound HTTP Webhook and **no** zero-quota shell polling Hook;
   - `ChatGPT.app`'s bundled `codex exec --cloud` targets a separate stateless cloud container (`asenvcfg_base`), not persistent Dot (`resume <dot_thread_id>` returns `gRPC NOT_FOUND`);
   - Calling Slack's `chat.postMessage` API — even with your own `User OAuth Token (xoxp-...)` — causes Slack to stamp `"bot_id"` and `"app_id"` onto the message event, which OpenAI's Slack gateway drops at ingress to prevent bot-to-bot loops;
   - You do **not** need `Slack.app` desktop (`opencli` has no `slack-app` desktop adapter, and driving the Electron desktop app would either require custom debug flags or focus-stealing UI keystrokes).

2. **Verified On-Demand Architecture (`--to dots`)**:
   - **1-Second Silent Background Doorbell**: `cloud-dispatch submit --to dots` first stores the task payload and input attachments on your private Tailscale relay, then calls [`opencli`](https://github.com/jackwener/opencli) (`open <dm_url> --window background`) to send a single first-person Slack Web message through your existing logged-in Chrome session (genuine browser WebSocket message with zero `bot_id`, zero popup, zero mouse/keyboard focus theft, and immediate `tab close` cleanup).
   - **Pure Tailscale HTTP Data Plane**: Dot wakes within seconds, performs the browsing/extraction using its persistent cloud browser, and runs `~/agent-data/cloud-agent-relay/dots_client.py` (`claim` / `complete`) on an always-on connected Mac (`Your dot's computers`) to pull attachments and upload `summary.md`, `result.json`, and CSV files back to your private relay.

## Setup Steps

1. **Connect Dot to Slack & At Least One Mac**:
   - In `ChatGPT.app` -> Dot settings, connect your Slack workspace (`1:1` DM with your Dot) and ensure at least one Mac on your Tailscale network has `ChatGPT.app` running (`Your dot's computers`).

2. **Install `dots_client.py` on Your Connected Mac(s)**:
   ```bash
   mkdir -p ~/agent-data/cloud-agent-relay
   cp bots/dots/client.py ~/agent-data/cloud-agent-relay/dots_client.py
   chmod 755 ~/agent-data/cloud-agent-relay/dots_client.py
   python3 ~/agent-data/cloud-agent-relay/dots_client.py ping
   ```

3. **Configure the Slack Web DM URL on Your Dispatching Mac**:
   Open your `1:1` DM with Dot in Chrome (`https://app.slack.com/client/T.../D...`), ensure the OpenCLI Browser Bridge extension is connected (`opencli doctor`), and save the DM URL:
   ```bash
   install -m 600 /dev/null ~/.config/cloud-agent-relay/dots_slack_dm_url
   printf '%s\n' 'https://app.slack.com/client/<TEAM_ID>/<DOT_DM_CHANNEL_ID>' > ~/.config/cloud-agent-relay/dots_slack_dm_url
   ```

4. **Verify End-to-End Dispatch**:
   ```bash
   cloud-dispatch submit --to dots \
     --attach ./input.txt \
     --format json --wait --wait-timeout 300 \
     --out ./out_dots \
     "Open Hacker News with your cloud browser, extract the top 5 stories, and write summary.md, result.json, and top5.csv into outbox_dir."
   ```

## Bonus: Stateless Cloud Browser Without Any Relay

When you do **not** need Dot's persistent login cookies or memory and only want a clean remote Linux VM with `Chromium` + `Playwright`, invoke the official CLI bundled inside `ChatGPT.app` directly:

```bash
/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex exec \
  --cloud --skip-git-repo-check --json "<prompt>"
```
