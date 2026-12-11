# Grok Bot Integration Guide (Official Webhook + Tailscale Relay)

## How It Works

1. Your local CLI or coding agent runs `cloud-dispatch submit --to grokbot "..." --wait --out ./out/`:
   - Enqueues the full task instruction + attachments on your private Tailscale relay (`http://100.64.0.10:18900`);
   - Automatically rings Grok Bot's official HTTPS Webhook (`Authorization: Bearer <key>`) with `{"event": "task_ready", "task_id": "..."}` for sub-second wakeup.
2. Grok Bot's cloud VM wakes up, runs `ensure-tailscale.sh` (revives `tailscaled` if the VM hibernated while idle), claims the task over Tailscale, runs its cloud browser, and uploads `summary.md`, `result.json`, and any CSV/attachments back to your relay.
3. Your local machine pulls all artifacts from the relay (even if your laptop closed while the job ran).
   - *Multi-Mac Bonus*: If you keep `Grok Bot.app` open on an always-on Mac (e.g. a Mac mini with `localToolPermission: "always"`), Grok Bot can also write output files directly onto that Mac's filesystem when asked!

## Setup Steps

### Step 1: Install `client.py`, `ensure-tailscale.sh`, and Token on the Grok Bot Cloud VM

Ensure Tailscale is installed and authenticated inside the Grok Bot cloud VM (`/home/box`), then place:

- `ensure-tailscale.sh` -> `~/.local/bin/ensure-tailscale.sh` (`chmod 755`)
- `client.py` -> `~/agent-data/cloud-agent-relay/client.py` (`chmod 755`)
- `~/.config/cloud-agent-relay/token` (same Bearer token as your relay, `chmod 600`)
- `~/.config/cloud-agent-relay/config.json` (`chmod 600`):
  ```json
  {
    "broker_url": "http://100.64.0.10:18900",
    "target": "grokbot",
    "use_proxy": false
  }
  ```

Verify connectivity inside the cloud VM:
```bash
~/.local/bin/ensure-tailscale.sh
python3 ~/agent-data/cloud-agent-relay/client.py ping
```
You should see `{"ok": true, ...}` and `cloud-dispatch health` on your Mac will report `grokbot: ONLINE`.

### Step 2: Create the Webhook Routine in Grok Bot

1. Open `Grok Bot.app` -> **Routines** -> **New Routine** -> Trigger: **When a webhook fires**.
2. Paste the prompt from [`ROUTINE_PROMPT.md`](./ROUTINE_PROMPT.md).
3. Copy the Routine's **Webhook URL** and **Webhook Key** into your local machine (`chmod 600`, never paste secrets into chat logs):
   - `~/.config/cloud-agent-relay/grokbot_webhook_url`
   - `~/.config/cloud-agent-relay/grokbot_webhook_key`
4. Test end-to-end:
   ```bash
   python3 cli/cloud_dispatch.py submit --to grokbot \
     "Open https://news.ycombinator.com/ and extract the top 5 stories into result.json and top5.csv" \
     --format json --wait --out /tmp/grokbot_test
   ```
