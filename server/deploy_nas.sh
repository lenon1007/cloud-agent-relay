#!/usr/bin/env bash
# Deploy or update cloud-agent-relay on a Synology NAS or Linux host over Tailscale.
# Security guarantees:
# - Binds strictly to your private Tailscale IP (${NAS_HOST}:${RELAY_PORT}), never 0.0.0.0;
# - Never overwrites existing remote config/token or data/relay.db;
# - Never echoes the Bearer token to terminal output.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"

if [ -f "$REPO_DIR/.env" ]; then
  # shellcheck disable=SC1091
  set -a && . "$REPO_DIR/.env" && set +a
fi

NAS_HOST="${NAS_HOST:-}"
NAS_USER="${NAS_USER:-}"
RELAY_PORT="${RELAY_PORT:-18900}"
NAS_BASE="${NAS_BASE:-/volume1/docker/cloud-agent-relay}"
CONTAINER_NAME="${CONTAINER_NAME:-cloud-agent-relay}"
IMAGE_NAME="${IMAGE_NAME:-python:3.11-slim-bookworm}"
DOCKER_BIN="${DOCKER_BIN:-/usr/local/bin/docker}"

if [ -z "$NAS_HOST" ] || [ -z "$NAS_USER" ]; then
  echo "Error: NAS_HOST and NAS_USER must be set (copy .env.example to .env and fill them in)." >&2
  exit 2
fi

LOCAL_CFG_DIR="${RELAY_CONFIG_DIR:-$HOME/.config/cloud-agent-relay}"
LOCAL_TOKEN_FILE="$LOCAL_CFG_DIR/token"
LOCAL_CFG_FILE="$LOCAL_CFG_DIR/config.json"

mkdir -p "$LOCAL_CFG_DIR"
chmod 700 "$LOCAL_CFG_DIR"

# 1. Generate a 32-byte random hex token locally if absent (never printed)
if [ ! -f "$LOCAL_TOKEN_FILE" ]; then
  python3 -c 'import secrets; print(secrets.token_hex(32))' > "$LOCAL_TOKEN_FILE"
  chmod 600 "$LOCAL_TOKEN_FILE"
  echo "[1/5] Generated new Bearer token (hidden, path: ${LOCAL_TOKEN_FILE})"
else
  chmod 600 "$LOCAL_TOKEN_FILE"
  echo "[1/5] Reusing existing local Bearer token (path: ${LOCAL_TOKEN_FILE})"
fi

# 2. Write local CLI config.json
cat > "$LOCAL_CFG_FILE" <<EOF
{
  "broker_url": "http://${NAS_HOST}:${RELAY_PORT}",
  "token_file": "${LOCAL_TOKEN_FILE}"
}
EOF
chmod 600 "$LOCAL_CFG_FILE"

# 3. Prepare NAS directories and upload broker.py (scp -O works even when Synology SFTP is disabled)
echo "[2/5] Preparing remote directories and uploading broker.py..."
ssh -o BatchMode=yes "${NAS_USER}@${NAS_HOST}" \
  "mkdir -p '${NAS_BASE}/app' '${NAS_BASE}/config' '${NAS_BASE}/data' && chmod 700 '${NAS_BASE}/config'"

scp -O -q "$REPO_DIR/server/broker.py" "${NAS_USER}@${NAS_HOST}:${NAS_BASE}/app/broker.py"

# 4. Provision token over stdin if remote token does not exist yet
echo "[3/5] Verifying remote token..."
HAS_REMOTE_TOKEN="$(ssh -o BatchMode=yes "${NAS_USER}@${NAS_HOST}" "[ -s '${NAS_BASE}/config/token' ] && echo yes || echo no")"
if [ "$HAS_REMOTE_TOKEN" = "no" ]; then
  ssh -o BatchMode=yes "${NAS_USER}@${NAS_HOST}" \
    "umask 077 && cat > '${NAS_BASE}/config/token' && chmod 600 '${NAS_BASE}/config/token'" < "$LOCAL_TOKEN_FILE"
  echo "      Installed remote token (chmod 600)"
else
  LOCAL_SHA="$(shasum -a 256 "$LOCAL_TOKEN_FILE" | awk '{print $1}')"
  REMOTE_SHA="$(ssh -o BatchMode=yes "${NAS_USER}@${NAS_HOST}" "sha256sum '${NAS_BASE}/config/token' | awk '{print \$1}'")"
  if [ "$LOCAL_SHA" != "$REMOTE_SHA" ]; then
    echo "Error: Local token SHA-256 does not match remote token; aborting without overwriting either." >&2
    exit 1
  fi
  echo "      Remote token exists and SHA-256 matches local token"
fi

# 5. Start persistent Docker container bound strictly to ${NAS_HOST}:${RELAY_PORT}
echo "[4/5] Starting container ${CONTAINER_NAME} on ${NAS_HOST}:${RELAY_PORT}..."
ssh -o BatchMode=yes "${NAS_USER}@${NAS_HOST}" "
set -euo pipefail
UID_VAL=\$(id -u)
GID_VAL=\$(id -g)
sudo -n '${DOCKER_BIN}' rm -f '${CONTAINER_NAME}' >/dev/null 2>&1 || true
sudo -n '${DOCKER_BIN}' run -d \
  --name '${CONTAINER_NAME}' \
  --restart unless-stopped \
  --network host \
  --user \"\${UID_VAL}:\${GID_VAL}\" \
  -e PYTHONUNBUFFERED=1 \
  -v '${NAS_BASE}/app:/app:ro' \
  -v '${NAS_BASE}/config:/config:ro' \
  -v '${NAS_BASE}/data:/data' \
  '${IMAGE_NAME}' \
  python3 /app/broker.py \
    --host '${NAS_HOST}' \
    --port '${RELAY_PORT}' \
    --data-dir /data \
    --token-file /config/token >/dev/null
sleep 2
sudo -n '${DOCKER_BIN}' ps --filter 'name=^/${CONTAINER_NAME}\$' --format '{{.Names}} {{.Status}}'
"

# 6. Verify health & auth over Tailscale (wait up to 15s for container startup)
echo "[5/5] Verifying Tailscale connectivity and authentication..."
READY=0
for _ in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15; do
  if python3 "$REPO_DIR/cli/cloud_dispatch.py" --config-dir "$LOCAL_CFG_DIR" health >/dev/null 2>&1; then
    READY=1
    break
  fi
  sleep 1
done
if [ "$READY" != "1" ]; then
  echo "Error: Could not reach http://${NAS_HOST}:${RELAY_PORT} within 15s. Check container logs." >&2
  exit 1
fi
python3 "$REPO_DIR/cli/cloud_dispatch.py" --config-dir "$LOCAL_CFG_DIR" health
echo "Deployment complete."
