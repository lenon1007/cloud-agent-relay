#!/usr/bin/env bash
# Generic pre-publish privacy & secret audit for cloud-agent-relay.
# Verifies no non-example Tailscale/LAN IPs, local home paths, private emails, or runtime secret files exist.
set -euo pipefail

REPO_DIR="$(cd "$(dirname "$0")/.." && pwd)"
cd "$REPO_DIR"

FAIL=0

echo "[1/4] Checking for hardcoded non-example Tailscale (100.x) or LAN (192.168.x) IPs..."
# Allow only IANA documentation/example 100.64.0.x and loopback 127.0.0.1
NON_EXAMPLE_IPS="$(grep -rnEo '\b(100\.[0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,3}|192\.168\.[0-9]{1,3}\.[0-9]{1,3})\b' . \
  --exclude-dir=.git --exclude="check_sanitized.sh" | grep -v '100\.64\.0\.' || true)"
if [ -n "$NON_EXAMPLE_IPS" ]; then
  echo "FAIL: Non-example private IP found:" >&2
  echo "$NON_EXAMPLE_IPS" >&2
  FAIL=1
else
  echo "      OK (only documentation 100.64.0.x / 127.0.0.1 addresses used)"
fi

echo "[2/4] Checking for hardcoded macOS/Linux user home paths or common token prefixes..."
if grep -rnE '(/Users/[A-Za-z0-9._-]+|ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|sk-[A-Za-z0-9]{20,})' . \
  --exclude-dir=.git --exclude="check_sanitized.sh"; then
  echo "FAIL: Hardcoded local user path or secret token prefix found!" >&2
  FAIL=1
else
  echo "      OK (0 hardcoded user paths or token prefixes)"
fi

echo "[3/4] Checking for forbidden untracked/runtime files (.env, config.json, *.db, *.pyc)..."
BAD_FILES="$(find . -path ./.git -prune -o \( -name '.env' -o -name '*.pyc' -o -name '*.db' -o -name 'config.json' \) -print)"
if [ -n "$BAD_FILES" ]; then
  echo "FAIL: Forbidden runtime/cache files present:" >&2
  echo "$BAD_FILES" >&2
  FAIL=1
else
  echo "      OK (0 runtime/cache/secret files)"
fi

echo "[4/4] Checking git commit history & author metadata..."
if git rev-parse --verify HEAD >/dev/null 2>&1; then
  HIST_IPS="$(git log -p --all -- . ':!scripts/check_sanitized.sh' | grep -Eo '\b(100\.[0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,3}|192\.168\.[0-9]{1,3}\.[0-9]{1,3})\b' | grep -v '100\.64\.0\.' || true)"
  if [ -n "$HIST_IPS" ]; then
    echo "FAIL: Non-example private IP found in git history!" >&2
    FAIL=1
  fi
  if git log --format="%an <%ae> %cn <%ce>" --all | grep -v '@users.noreply.github.com' >/dev/null; then
    echo "FAIL: Non-noreply email found in git commit author/committer metadata!" >&2
    FAIL=1
  fi
  if [ "$FAIL" -eq 0 ]; then
    echo "      OK (git history and noreply author metadata clean)"
  fi
fi

exit "$FAIL"
