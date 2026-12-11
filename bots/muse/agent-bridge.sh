#!/usr/bin/env bash
# Scheduled every 30s by Muse's native Hook runtime:
# - Polls the private Tailscale relay for whitelisted parameterized jobs;
# - Exits via `silent` when the queue is empty (consumes zero LLM quota!).
set -euo pipefail
source "$HATCH_HOOK_RUNTIME"

BASE="$HOME/workspace/goals/muse/hidden_files/agent-bridge"
CLIENT="$BASE/client.py"
INBOX="$BASE/inbox"
PROC="$BASE/processing"
DONE="$BASE/done"
DRY="${HATCH_HOOK_DRY_RUN:-0}"

mkdir -p "$INBOX" "$PROC" "$DONE"

now=$(date +%s)

# Archive stale processing tasks older than 25 minutes and notify relay
for f in "$PROC"/*.json; do
  [ -e "$f" ] || continue
  age=$(( now - $(stat -c %Y "$f") ))
  if [ "$age" -gt 1500 ]; then
    tid="$(basename "$f" .json)"
    if [ "$DRY" = "1" ]; then
      log "would fail stale task $tid"
    else
      python3 "$CLIENT" complete --task-id "$tid" --status failed \
        --error "Muse local processing timed out (>25 minutes)" >/dev/null 2>&1 || true
      mv "$f" "$DONE/${tid}.stale.json" && log "archived stale task $tid"
    fi
  fi
done

# Serialize execution so concurrent jobs do not fight over the cloud browser; send heartbeat while busy
for f in "$PROC"/*.json; do
  if [ -e "$f" ]; then
    if [ "$DRY" != "1" ]; then
      python3 "$CLIENT" heartbeat >/dev/null 2>&1 || true
    fi
    silent "a relay task is already processing"
    exit 0
  fi
done

oldest="$(find "$INBOX" -maxdepth 1 -name '*.json' -printf '%T@ %p\n' 2>/dev/null | sort -n | head -1 | cut -d' ' -f2-)"

if [ -z "$oldest" ]; then
  if [ "$DRY" = "1" ]; then
    set +e
    out="$(python3 "$CLIENT" poll --dry-run 2>&1)"
    rc=$?
    set -e
    if [ "$rc" -eq 0 ]; then
      wake "agent_bridge_pending" "$out"
      exit 0
    elif [ "$rc" -eq 10 ]; then
      silent "no new relay tasks"
      exit 0
    else
      log "relay dry-run poll error (rc=$rc): $out"
      silent "relay poll temporarily unavailable"
      exit 0
    fi
  fi

  set +e
  out="$(python3 "$CLIENT" poll 2>&1)"
  rc=$?
  set -e
  if [ "$rc" -eq 10 ]; then
    silent "no new relay tasks"
    exit 0
  elif [ "$rc" -ne 0 ]; then
    log "relay poll error (rc=$rc): $out"
    silent "relay poll temporarily unavailable"
    exit 0
  fi
  oldest="$(find "$INBOX" -maxdepth 1 -name '*.json' -printf '%T@ %p\n' 2>/dev/null | sort -n | head -1 | cut -d' ' -f2-)"
fi

if [ -n "$oldest" ] && [ -e "$oldest" ]; then
  base="$(basename "$oldest")"
  tid="${base%.json}"
  outbox="$BASE/outbox/$tid"
  mkdir -p "$outbox"
  if [ "$DRY" = "1" ]; then
    wake "agent_bridge_pending" "{\"task_id\":\"$tid\",\"task_file\":\"$oldest\",\"outbox_dir\":\"$outbox\"}"
    exit 0
  fi
  if mv "$oldest" "$PROC/$base" 2>/dev/null; then
    wake "agent_bridge_task" "{\"task_id\":\"$tid\",\"task_file\":\"$PROC/$base\",\"outbox_dir\":\"$outbox\"}"
    exit 0
  fi
fi

silent "no new relay tasks"
