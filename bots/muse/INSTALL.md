# Meta Muse Integration Guide (30s Native Hook + Port 3130 CONNECT Tunnel + Read-Only Whitelist)

## Architectural Notes

1. **Outbound-Only Tailnet Tunnel (`3130`)**:
   - Inside Muse's Linux cloud VM, `/opt/hatch/bin/tailscale` joins your tailnet in client-only mode: inbound TCP/ping from your LAN will not reach it, **but** outbound TCP from the Muse VM to your tailnet works by opening an `HTTP CONNECT` tunnel through Muse's egress proxy host on port **`3130`** (reusing the credentials in `$https_proxy`).
2. **Working Harmoniously with Muse's Prompt-Injection Sentinel**:
   - Muse's runtime rightly blocks unattended background Hooks from executing free-form imperative `instruction` strings pulled from external HTTP endpoints.
   - Therefore, `bots/muse/client.py` enforces a **strict pure-parameter read-only whitelist** (`fetch_urls`, `web_search`, `page_monitor`) and strips `instruction`/`context` fields before waking the worker. Send arbitrary free-form jobs to `--to grokbot` instead.

## Setup Steps (Executed Inside Muse)

1. Connect Muse's cloud VM to your Tailscale tailnet (`tailscale status` in Muse should show your relay node).
2. Install the worker scripts inside Muse's cloud VM:
   - `client.py` -> `~/workspace/goals/muse/hidden_files/agent-bridge/client.py` (`chmod 755`)
   - `agent-bridge.sh` -> `~/hooks/scripts/agent-bridge.sh` (`chmod 755`)
   - **Important**: Do **not** manually drop `agent-bridge.json` into `~/hooks/definitions/` by hand (manually written files without runtime-generated `created_at_ms` are silently ignored by the Hook daemon). Instead, ask Muse in chat to register/update the `agent-bridge` Hook using its **native Hook registration tool** with the `prompt`, `poll_interval_secs: 30`, and `script_timeout_secs: 600` from [`agent-bridge.json`](./agent-bridge.json).
3. Configure relay credentials inside Muse (`chmod 600`, never paste raw tokens in chat):
   - `~/.config/cloud-agent-relay/token` (same Bearer token as your relay)
   - `~/.config/cloud-agent-relay/config.json`:
     ```json
     {
       "broker_url": "http://100.64.0.10:18900",
       "target": "muse",
       "tailnet_proxy_port": 3130,
       "use_proxy": true
     }
     ```
4. Verify connectivity:
   ```bash
   python3 ~/workspace/goals/muse/hidden_files/agent-bridge/client.py ping
   ```
   Once `{"ok": true, ...}` returns, `cloud-dispatch health` on your Mac will display `muse: ONLINE`.
