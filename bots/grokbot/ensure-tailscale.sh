#!/usr/bin/env bash
# Fast Tailscale wake guard for Grok Bot cloud VM (~50ms when already online).
# Why this is needed:
# - Grok Bot's cloud VM hibernates when idle; on wake, tailscaled may still be running as a PID
#   while its tailnet session is offline, and non-interactive Routine shells do not source ~/.bashrc.
set -euo pipefail

is_online() {
  tailscale status --json 2>/dev/null | python3 -c '
import json, sys
try:
    d = json.load(sys.stdin)
    ok = d.get("BackendState") == "Running" and bool((d.get("Self") or {}).get("Online"))
    sys.exit(0 if ok else 1)
except Exception:
    sys.exit(1)
'
}

if is_online; then
  exit 0
fi

# Restart or start tailscaled (supports systemd or direct daemon environments)
if command -v systemctl >/dev/null 2>&1 && systemctl list-unit-files tailscaled.service >/dev/null 2>&1; then
  sudo -n systemctl restart tailscaled || true
else
  sudo -n pkill -x tailscaled >/dev/null 2>&1 || true
  sleep 0.5
  sudo -n nohup tailscaled --state=/var/lib/tailscale/tailscaled.state >/tmp/tailscaled.log 2>&1 &
fi

sudo -n tailscale up --accept-routes=false >/dev/null 2>&1 || true

for _ in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15; do
  if is_online; then
    exit 0
  fi
  sleep 1
done

echo "Error: Tailscale failed to come online within 15s" >&2
exit 1
