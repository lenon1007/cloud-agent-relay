#!/usr/bin/env python3
"""ChatGPT Dot (dots) connected-Mac relay client (Python 3.8+ standard library only, standalone).

Design:
- Copy as a single standalone file onto an always-on Mac connected to ChatGPT Dot (`Your dot's computers`):
  `~/agent-data/cloud-agent-relay/dots_client.py`;
- `cloud-dispatch submit --to dots` queues the task and attachments on the private Tailscale relay,
  then sends a 1-second background Chrome Slack Web DM doorbell via OpenCLI (`--window background`,
  genuine browser WebSocket message with zero `bot_id`, zero focus theft, closing the background tab);
- Dot wakes within seconds, uses its persistent cloud browser to perform the web research/extraction,
  and runs this standalone script on the connected Mac (`claim` / `complete`) to upload all `outbox/`
  artifacts back to the private Tailscale relay.
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote

LOGGER = logging.getLogger("cloud_agent_relay.dots_client")

DEFAULT_BASE_DIR = Path.home() / "agent-data/cloud-agent-relay/dots"
DEFAULT_CONFIG_DIR = Path(
    os.environ.get("RELAY_CONFIG_DIR") or (Path.home() / ".config/cloud-agent-relay")
)
DEFAULT_TARGET = "dots"


def load_config(config_dir: Path) -> Dict[str, Any]:
    """Load local config and Bearer token (never logs token contents)."""
    cfg: Dict[str, Any] = {
        "broker_url": (
            os.environ.get("RELAY_BROKER_URL")
            or os.environ.get("BRIDGE_BROKER_URL")
            or ""
        ).strip().rstrip("/"),
        "target": os.environ.get("RELAY_TARGET", DEFAULT_TARGET),
        "use_proxy": os.environ.get("RELAY_USE_PROXY", "0") == "1",
        "proxy_url": os.environ.get("RELAY_PROXY_URL", "").strip(),
    }
    cfg_file = config_dir / "config.json"
    if cfg_file.is_file():
        disk = json.loads(cfg_file.read_text(encoding="utf-8"))
        if isinstance(disk, dict):
            if disk.get("broker_url"):
                cfg["broker_url"] = str(disk["broker_url"]).strip().rstrip("/")
            if disk.get("token_file"):
                cfg["token_file"] = disk["token_file"]
            if "use_proxy" in disk:
                cfg["use_proxy"] = bool(disk["use_proxy"])
            if disk.get("proxy_url"):
                cfg["proxy_url"] = str(disk["proxy_url"]).strip()

    cfg["broker_url"] = str(cfg.get("broker_url") or "").strip().rstrip("/")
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


class DirectBridgeClient:
    """HTTP client talking directly to the Tailscale relay (explicitly bypasses local HTTP_PROXY by default)."""

    def __init__(
        self,
        broker_url: str,
        token: str,
        use_proxy: bool = False,
        proxy_url: str = "",
        timeout: int = 30,
    ) -> None:
        self.broker_url = broker_url.rstrip("/")
        self.token = token
        self.timeout = timeout
        if proxy_url:
            self._opener = urllib.request.build_opener(
                urllib.request.ProxyHandler({"http": proxy_url, "https": proxy_url})
            )
        elif use_proxy:
            self._opener = urllib.request.build_opener()
        else:
            self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def request_bytes(
        self,
        method: str,
        path: str,
        body: Optional[bytes] = None,
        content_type: Optional[str] = None,
        auth: bool = True,
    ) -> Tuple[int, bytes]:
        url = f"{self.broker_url}{path}"
        headers: Dict[str, str] = {}
        if auth:
            headers["Authorization"] = f"Bearer {self.token}"
        if content_type:
            headers["Content-Type"] = content_type
        req = urllib.request.Request(url, data=body, headers=headers, method=method)
        try:
            with self._opener.open(req, timeout=self.timeout) as resp:
                return resp.status, resp.read()
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read()

    def request_json(
        self,
        method: str,
        path: str,
        payload: Optional[Dict[str, Any]] = None,
        auth: bool = True,
    ) -> Tuple[int, Any]:
        raw = None if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
        code, data = self.request_bytes(
            method,
            path,
            body=raw,
            content_type="application/json; charset=utf-8" if raw is not None else None,
            auth=auth,
        )
        if not data:
            return code, None
        return code, json.loads(data.decode("utf-8"))


def cmd_ping(client: DirectBridgeClient, target: str) -> int:
    code, health = client.request_json("GET", "/health", auth=False)
    if code != 200:
        LOGGER.error("Health check failed: HTTP %s %s", code, health)
        return 1
    hb_code, hb_data = client.request_json(
        "POST",
        f"/api/bots/{quote(target)}/heartbeat",
        payload={"client_info": "dots-client/1.0"},
    )
    if hb_code != 200:
        LOGGER.error("Authenticated heartbeat failed: HTTP %s %s", hb_code, hb_data)
        return 1
    print(json.dumps({"ok": True, "health": health, "heartbeat": hb_data}, ensure_ascii=False))
    return 0


def cmd_claim(
    client: DirectBridgeClient,
    target: str,
    base_dir: Path,
    task_id: Optional[str],
) -> int:
    """Claim task_id (or oldest queued task), download attachments, and write task.json; exit 10 if empty."""
    payload: Dict[str, Any] = {"client_info": "dots-client/1.0"}
    if task_id:
        payload["task_id"] = task_id
    code, task = client.request_json("POST", f"/api/bots/{quote(target)}/claim", payload=payload)
    if code == 204:
        return 10
    if code != 200 or not isinstance(task, dict):
        LOGGER.error("Claim failed: HTTP %s %s", code, task)
        return 2

    tid = str(task["task_id"])
    work_dir = base_dir / "work" / tid
    input_dir = work_dir / "inputs"
    outbox_dir = work_dir / "outbox"
    work_dir.mkdir(parents=True, exist_ok=True)
    outbox_dir.mkdir(parents=True, exist_ok=True)

    downloaded: List[str] = []
    for item in task.get("input_files") or []:
        fname = str(item.get("name", "")).strip()
        if not fname:
            continue
        input_dir.mkdir(parents=True, exist_ok=True)
        f_code, f_bytes = client.request_bytes(
            "GET", f"/api/tasks/{quote(tid)}/input/{quote(fname)}"
        )
        if f_code != 200:
            LOGGER.error("Failed to download attachment %s: HTTP %s", fname, f_code)
            continue
        dst = input_dir / fname
        dst.write_bytes(f_bytes)
        downloaded.append(str(dst))

    task["local_input_files"] = downloaded
    task["local_outbox_dir"] = str(outbox_dir)
    task_file = work_dir / "task.json"
    task_file.write_text(json.dumps(task, ensure_ascii=False, indent=2), encoding="utf-8")

    print(
        json.dumps(
            {
                "task_id": tid,
                "task_file": str(task_file),
                "outbox_dir": str(outbox_dir),
                "input_files": downloaded,
                "instruction": task.get("instruction", ""),
                "context": task.get("context", ""),
                "output_format": task.get("output_format", "markdown"),
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def cmd_complete(
    client: DirectBridgeClient,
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
            up_code, up_data = client.request_bytes(
                "POST",
                f"/api/tasks/{quote(task_id)}/files?name={quote(entry.name)}",
                body=raw,
                content_type="application/octet-stream",
            )
            if up_code != 200:
                LOGGER.error("Failed to upload artifact %s: HTTP %s %s", entry.name, up_code, up_data)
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
    c_code, c_data = client.request_json(
        "POST", f"/api/tasks/{quote(task_id)}/complete", payload=payload
    )
    if c_code != 200:
        LOGGER.error("Failed to mark task complete: HTTP %s %s", c_code, c_data)
        return 2

    print(
        json.dumps(
            {"ok": True, "task_id": task_id, "status": status, "uploaded_files": uploaded},
            ensure_ascii=False,
        )
    )
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="ChatGPT Dot connected-Mac client for cloud-agent-relay")
    parser.add_argument("--config-dir", default=str(DEFAULT_CONFIG_DIR))
    parser.add_argument("--base-dir", default=str(DEFAULT_BASE_DIR))
    parser.add_argument("--use-proxy", action="store_true", help="Use ambient HTTP_PROXY if set")
    parser.add_argument("--proxy-url", default="", help="Explicit HTTP proxy")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("ping", help="Test relay connectivity and authenticated heartbeat")

    p_claim = sub.add_parser("claim", help="Claim next task (exit code 10 when queue is empty)")
    p_claim.add_argument("--task-id", default="", help="Optional specific task_id from doorbell")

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
    use_proxy = True if args.use_proxy else bool(cfg.get("use_proxy", False))
    proxy_url = (args.proxy_url or str(cfg.get("proxy_url", "") or "")).strip()
    client = DirectBridgeClient(
        broker_url=str(cfg["broker_url"]),
        token=str(cfg["token"]),
        use_proxy=use_proxy,
        proxy_url=proxy_url,
    )
    target = str(cfg.get("target", DEFAULT_TARGET))

    if args.command == "ping":
        return cmd_ping(client, target)
    if args.command == "claim":
        return cmd_claim(
            client, target, Path(args.base_dir).expanduser(), task_id=args.task_id or None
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
