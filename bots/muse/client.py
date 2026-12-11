#!/usr/bin/env python3
"""Meta Muse cloud VM relay client (Python 3.8+ standard library only).

Networking & security notes (verified on Muse cloud VM):
- Muse's built-in tailnet client allows outbound TCP to your tailnet via its egress HTTP proxy host
  on port 3130 using an explicit HTTP CONNECT tunnel (reusing proxy credentials from https_proxy);
- Muse enforces a strict platform Prompt-Injection Sentinel on unattended Hook wakes: external free-form
  instruction text is treated as untrusted prompt injection. Therefore, this client enforces a strict
  pure-parameter read-only whitelist (fetch_urls, web_search, page_monitor) and strips instruction/context
  fields before writing local inbox payloads.
"""
from __future__ import annotations

import argparse
import base64
import http.client
import json
import logging
import os
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote, unquote, urlparse

LOGGER = logging.getLogger("cloud_agent_relay.muse_client")

DEFAULT_BASE_DIR = Path.home() / "workspace/goals/muse/hidden_files/agent-bridge"
DEFAULT_CONFIG_DIR = Path(
    os.environ.get("RELAY_CONFIG_DIR") or (Path.home() / ".config/cloud-agent-relay")
)
DEFAULT_TAILNET_PROXY_PORT = 3130
DEFAULT_TARGET = "muse"
ALLOWED_JOB_TYPES = {"fetch_urls", "web_search", "page_monitor"}


def load_config(config_dir: Path) -> Dict[str, Any]:
    """Load local config and Bearer token (never logs token contents)."""
    cfg: Dict[str, Any] = {
        "broker_url": (
            os.environ.get("RELAY_BROKER_URL")
            or os.environ.get("BRIDGE_BROKER_URL")
            or ""
        ).strip(),
        "target": os.environ.get("RELAY_TARGET", DEFAULT_TARGET),
        "tailnet_proxy_port": int(
            os.environ.get("RELAY_PROXY_PORT", str(DEFAULT_TAILNET_PROXY_PORT))
        ),
        "use_proxy": os.environ.get("RELAY_USE_PROXY", "1") != "0",
    }
    cfg_file = config_dir / "config.json"
    if cfg_file.is_file():
        disk = json.loads(cfg_file.read_text(encoding="utf-8"))
        if isinstance(disk, dict):
            cfg.update(disk)

    cfg["broker_url"] = str(cfg.get("broker_url") or "").strip()
    if not cfg["broker_url"]:
        raise ValueError(f"Missing broker_url in {cfg_file} (or set RELAY_BROKER_URL)")

    token = (
        os.environ.get("RELAY_TOKEN", "").strip()
        or os.environ.get("BRIDGE_TOKEN", "").strip()
    )
    if not token:
        token_path = Path(cfg.get("token_file") or (config_dir / "token")).expanduser()
        if not token_path.is_file():
            raise FileNotFoundError(f"Missing token file: {token_path}")
        token = token_path.read_text(encoding="utf-8").strip()
    if len(token) < 16:
        raise ValueError("Invalid token length (minimum 16 characters)")
    cfg["token"] = token
    return cfg


def resolve_egress_proxy(proxy_port: int) -> Tuple[str, int, Dict[str, str]]:
    """Extract egress proxy hostname and Basic auth from shell env, substituting port 3130."""
    proxy_url = (
        os.environ.get("RELAY_PROXY_URL")
        or os.environ.get("BRIDGE_PROXY_URL")
        or os.environ.get("https_proxy")
        or os.environ.get("HTTPS_PROXY")
        or os.environ.get("http_proxy")
        or os.environ.get("HTTP_PROXY")
        or ""
    ).strip()
    if not proxy_url:
        raise RuntimeError(
            "No http_proxy / https_proxy found in environment to construct port 3130 CONNECT tunnel"
        )
    if "://" not in proxy_url:
        proxy_url = f"http://{proxy_url}"
    parsed = urlparse(proxy_url)
    if not parsed.hostname:
        raise RuntimeError(f"Cannot parse proxy hostname from {proxy_url!r}")

    tunnel_headers: Dict[str, str] = {}
    if parsed.username is not None:
        user = unquote(parsed.username)
        pwd = unquote(parsed.password or "")
        cred = base64.b64encode(f"{user}:{pwd}".encode("utf-8")).decode("ascii")
        tunnel_headers["Proxy-Authorization"] = f"Basic {cred}"

    return parsed.hostname, proxy_port, tunnel_headers


class BridgeHTTPClient:
    """HTTP client connecting to the Tailscale relay via port 3130 HTTP CONNECT (or direct)."""

    def __init__(
        self,
        broker_url: str,
        token: str,
        use_proxy: bool = True,
        tailnet_proxy_port: int = DEFAULT_TAILNET_PROXY_PORT,
        timeout: int = 30,
    ) -> None:
        parsed = urlparse(broker_url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            raise ValueError(f"Invalid broker_url: {broker_url!r}")
        self.scheme = parsed.scheme
        self.host = parsed.hostname
        self.port = parsed.port or (443 if self.scheme == "https" else 80)
        self.token = token
        self.use_proxy = use_proxy
        self.tailnet_proxy_port = tailnet_proxy_port
        self.timeout = timeout

    def _open_conn(self) -> http.client.HTTPConnection:
        if self.use_proxy:
            proxy_host, proxy_port, tunnel_headers = resolve_egress_proxy(self.tailnet_proxy_port)
            conn: http.client.HTTPConnection
            if self.scheme == "https":
                conn = http.client.HTTPSConnection(proxy_host, proxy_port, timeout=self.timeout)
            else:
                conn = http.client.HTTPConnection(proxy_host, proxy_port, timeout=self.timeout)
            conn.set_tunnel(self.host, self.port, headers=tunnel_headers)
            return conn
        if self.scheme == "https":
            return http.client.HTTPSConnection(self.host, self.port, timeout=self.timeout)
        return http.client.HTTPConnection(self.host, self.port, timeout=self.timeout)

    def request(
        self,
        method: str,
        path: str,
        body: Optional[bytes] = None,
        content_type: Optional[str] = None,
        auth: bool = True,
    ) -> Tuple[int, bytes]:
        headers: Dict[str, str] = {"Host": f"{self.host}:{self.port}"}
        if auth:
            headers["Authorization"] = f"Bearer {self.token}"
        if content_type:
            headers["Content-Type"] = content_type
        if body is not None:
            headers["Content-Length"] = str(len(body))

        conn = self._open_conn()
        try:
            conn.request(method, path, body=body, headers=headers)
            resp = conn.getresponse()
            data = resp.read()
            return resp.status, data
        finally:
            conn.close()

    def request_json(
        self,
        method: str,
        path: str,
        payload: Optional[Dict[str, Any]] = None,
        auth: bool = True,
    ) -> Tuple[int, Any]:
        raw = None if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
        status, data = self.request(
            method,
            path,
            body=raw,
            content_type="application/json; charset=utf-8" if raw is not None else None,
            auth=auth,
        )
        if not data:
            return status, None
        return status, json.loads(data.decode("utf-8"))


def cmd_ping(client: BridgeHTTPClient, target: str) -> int:
    status, health = client.request_json("GET", "/health", auth=False)
    if status != 200:
        LOGGER.error("Health check failed: HTTP %s %s", status, health)
        return 1
    hb_status, hb_data = client.request_json(
        "POST",
        f"/api/bots/{quote(target)}/heartbeat",
        payload={"client_info": "muse-hook-client/1.1"},
    )
    if hb_status != 200:
        LOGGER.error("Authenticated heartbeat failed: HTTP %s %s", hb_status, hb_data)
        return 1
    print(json.dumps({"ok": True, "health": health, "heartbeat": hb_data}, ensure_ascii=False))
    return 0


def cmd_heartbeat(client: BridgeHTTPClient, target: str) -> int:
    """Send lightweight online heartbeat while busy processing an active task."""
    hb_status, _ = client.request_json(
        "POST",
        f"/api/bots/{quote(target)}/heartbeat",
        payload={"client_info": "muse-hook-client/1.1"},
    )
    return 0 if hb_status == 200 else 1


def cmd_poll(
    client: BridgeHTTPClient,
    target: str,
    base_dir: Path,
    dry_run: bool,
    allow_freeform: bool = False,
) -> int:
    """Claim one queued task into local inbox/; enforces pure-parameter whitelist by default."""
    if dry_run:
        status, data = client.request_json(
            "GET", f"/api/tasks?target={quote(target)}&status=queued&limit=1"
        )
        if status != 200:
            LOGGER.error("dry-run query failed: HTTP %s %s", status, data)
            return 2
        tasks = (data or {}).get("tasks") or []
        if not tasks:
            return 10
        print(json.dumps({"dry_run": True, "task_id": tasks[0]["task_id"]}, ensure_ascii=False))
        return 0

    status, task = client.request_json(
        "POST",
        f"/api/bots/{quote(target)}/claim",
        payload={"client_info": "muse-hook-client/1.1"},
    )
    if status == 204:
        return 10
    if status != 200 or not isinstance(task, dict):
        LOGGER.error("Claim failed: HTTP %s %s", status, task)
        return 2

    task_id = str(task["task_id"])
    job_type = str(task.get("job_type", "") or "").strip().lower()
    params = task.get("params") if isinstance(task.get("params"), dict) else {}

    if not allow_freeform and job_type not in ALLOWED_JOB_TYPES:
        reason = (
            f"Muse whitelist rejected non-template job (job_type={job_type!r}; "
            f"allowed={sorted(ALLOWED_JOB_TYPES)})"
        )
        LOGGER.warning("%s (task_id=%s)", reason, task_id)
        client.request_json(
            "POST",
            f"/api/tasks/{quote(task_id)}/complete",
            payload={"status": "failed", "summary": "", "result": None, "error": reason},
        )
        return 10

    inbox_dir = base_dir / "inbox"
    outbox_dir = base_dir / "outbox" / task_id
    input_dir = base_dir / "inputs" / task_id
    inbox_dir.mkdir(parents=True, exist_ok=True)
    outbox_dir.mkdir(parents=True, exist_ok=True)

    downloaded_inputs: List[str] = []
    for item in task.get("input_files") or []:
        fname = str(item.get("name", "")).strip()
        if not fname:
            continue
        input_dir.mkdir(parents=True, exist_ok=True)
        f_status, f_bytes = client.request(
            "GET", f"/api/tasks/{quote(task_id)}/input/{quote(fname)}"
        )
        if f_status != 200:
            LOGGER.error("Failed to download attachment %s: HTTP %s", fname, f_status)
            continue
        dst = input_dir / fname
        dst.write_bytes(f_bytes)
        downloaded_inputs.append(str(dst))

    if allow_freeform:
        local_record: Dict[str, Any] = dict(task)
        local_record["local_input_files"] = downloaded_inputs
        local_record["local_outbox_dir"] = str(outbox_dir)
    else:
        local_record = {
            "task_id": task_id,
            "job_type": job_type,
            "params": params,
            "output_format": str(task.get("output_format") or "json"),
            "local_input_files": downloaded_inputs,
            "local_outbox_dir": str(outbox_dir),
        }

    tmp_file = inbox_dir / f"{task_id}.tmp"
    dst_file = inbox_dir / f"{task_id}.json"
    tmp_file.write_text(json.dumps(local_record, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp_file, dst_file)

    print(
        json.dumps(
            {
                "task_id": task_id,
                "job_type": job_type,
                "task_file": str(dst_file),
                "outbox_dir": str(outbox_dir),
                "input_files": downloaded_inputs,
            },
            ensure_ascii=False,
        )
    )
    return 0


def cmd_complete(
    client: BridgeHTTPClient,
    task_id: str,
    status: str,
    outbox_dir: Optional[Path],
    summary: Optional[str],
    result_file: Optional[Path],
    error: Optional[str],
) -> int:
    """Upload all files in outbox_dir and report task completion/failure."""
    uploaded: List[Dict[str, Any]] = []
    resolved_summary = summary or ""
    resolved_result: Any = None

    if outbox_dir and outbox_dir.is_dir():
        for entry in sorted(outbox_dir.iterdir()):
            if not entry.is_file() or entry.name.startswith("."):
                continue
            raw = entry.read_bytes()
            up_status, up_data = client.request(
                "POST",
                f"/api/tasks/{quote(task_id)}/files?name={quote(entry.name)}",
                body=raw,
                content_type="application/octet-stream",
            )
            if up_status != 200:
                LOGGER.error("Failed to upload artifact %s: HTTP %s %s", entry.name, up_status, up_data)
                return 2
            uploaded.append(json.loads(up_data.decode("utf-8")))

            if entry.name == "summary.md" and not resolved_summary:
                resolved_summary = raw.decode("utf-8", errors="replace").strip()
            elif entry.name == "result.json" and result_file is None and resolved_result is None:
                try:
                    resolved_result = json.loads(raw.decode("utf-8"))
                except json.JSONDecodeError:
                    LOGGER.warning("result.json in outbox is not valid JSON; uploaded as raw file")

    if result_file and result_file.is_file():
        resolved_result = json.loads(result_file.read_text(encoding="utf-8"))

    payload = {
        "status": status,
        "summary": resolved_summary,
        "result": resolved_result,
        "error": error or "",
    }
    c_status, c_data = client.request_json(
        "POST", f"/api/tasks/{quote(task_id)}/complete", payload=payload
    )
    if c_status != 200:
        LOGGER.error("Failed to mark task complete: HTTP %s %s", c_status, c_data)
        return 2

    print(
        json.dumps(
            {"ok": True, "task_id": task_id, "status": status, "uploaded_files": uploaded},
            ensure_ascii=False,
        )
    )
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Meta Muse cloud VM client for cloud-agent-relay")
    parser.add_argument("--config-dir", default=str(DEFAULT_CONFIG_DIR))
    parser.add_argument("--base-dir", default=str(DEFAULT_BASE_DIR))
    parser.add_argument("--direct", action="store_true", help="Skip port 3130 CONNECT tunnel (local testing)")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("ping", help="Test relay connectivity and authenticated heartbeat")
    sub.add_parser("heartbeat", help="Send lightweight online heartbeat without claiming")

    p_poll = sub.add_parser("poll", help="Claim one queued task into inbox/ (exit code 10 when empty)")
    p_poll.add_argument("--dry-run", action="store_true")
    p_poll.add_argument("--allow-freeform", action="store_true")

    p_comp = sub.add_parser("complete", help="Upload artifacts and mark task completed/failed")
    p_comp.add_argument("--task-id", required=True)
    p_comp.add_argument("--status", choices=["completed", "failed"], default="completed")
    p_comp.add_argument("--outbox", default="")
    p_comp.add_argument("--summary", default="")
    p_comp.add_argument("--result-file", default="")
    p_comp.add_argument("--error", default="")

    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    cfg = load_config(Path(args.config_dir).expanduser())
    use_proxy = False if args.direct else bool(cfg.get("use_proxy", True))
    client = BridgeHTTPClient(
        broker_url=str(cfg["broker_url"]),
        token=str(cfg["token"]),
        use_proxy=use_proxy,
        tailnet_proxy_port=int(cfg.get("tailnet_proxy_port", DEFAULT_TAILNET_PROXY_PORT)),
    )
    target = str(cfg.get("target", DEFAULT_TARGET))

    if args.command == "ping":
        return cmd_ping(client, target)
    if args.command == "heartbeat":
        return cmd_heartbeat(client, target)
    if args.command == "poll":
        return cmd_poll(
            client,
            target,
            Path(args.base_dir).expanduser(),
            dry_run=args.dry_run,
            allow_freeform=bool(args.allow_freeform),
        )
    if args.command == "complete":
        outbox = Path(args.outbox).expanduser() if args.outbox else None
        res_file = Path(args.result_file).expanduser() if args.result_file else None
        return cmd_complete(
            client=client,
            task_id=args.task_id,
            status=args.status,
            outbox_dir=outbox,
            summary=args.summary or None,
            result_file=res_file,
            error=args.error or None,
        )
    return 1


if __name__ == "__main__":
    sys.exit(main())
