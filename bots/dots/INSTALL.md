# ChatGPT Dot (`dots`) Integration & Empirical Boundaries

## Empirical Findings (`ChatGPT.app` v26.1209+)

1. **Two Separate OpenAI Cloud Runtimes**:
   - **On-Demand Cloud Container (`codex exec --cloud`)**: Bundled inside `/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex`. Supports direct, synchronous headless CLI execution (`codex exec --cloud --skip-git-repo-check --json "<prompt>"` and `resume <thread_id>`) on an OpenAI Linux VM (`chromium` + `playwright` + `python3`), **requiring no relay at all** when you do not need persistent third-party login cookies.
   - **Persistent ChatGPT Dot (`orbit / aeon`)**: Runs on an isolated backend (`codex exec --cloud resume <dot_thread_id>` returns `gRPC NOT_FOUND`).

2. **Why Persistent Dot Cannot Be Woken On-Demand via Slack API**:
   - Dot offers no generic HTTP Webhook and no zero-quota shell polling Hook;
   - Slack OAuth API calls (`chat.postMessage`, even with a `User OAuth Token xoxp-...`) attach `bot_id` and `app_id` metadata to the message event, which OpenAI's Slack gateway drops at ingress to prevent bot-to-bot loops;
   - `Dot's email` (`botmail`) is restricted to eligible accounts/workspaces and only accepts owner instructions from the verified account email.

3. **Supported Relay Pattern for Persistent Dot (Scheduled Batch Queue via Connected Mac)**:
   - When `ChatGPT.app` is running on an always-on Mac (e.g., a Mac mini), it maintains a `codex exec-server --remote` link (`Your dot's computers`).
   - Reuse `bots/grokbot/client.py` on that connected Mac with `--target dots` (`config.json`: `{"broker_url": "http://100.64.0.10:18900", "target": "dots"}`), and configure a low-frequency `Scheduled` task inside Dot to run `client.py claim`, browse authenticated sites with Dot's persistent cloud browser, and upload results back via `client.py complete`.
