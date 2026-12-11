#!/usr/bin/env python3
"""cloud-dispatch: Local CLI to dispatch tasks to cloud agents and pull back artifacts.

Reads ~/.config/cloud-agent-relay/config.json by default:
{
  "broker_url": "http://100.64.0.10:18900",
  "token_file": "~/.config/cloud-agent-relay/token"
}
Note: Explicitly bypasses local HTTP_PROXY when talking to the Tailscale relay so local proxy tools
do not hijack 100.x.y.z private mesh traffic.
"""
from __future__ import annotations

import argparse
import base64
import json
import logging
import os
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote

LOGGER = logging.getLogger("cloud_agent_relay.cli")

DEFAULT_CONFIG_DIR = Path(
    os.environ.get("RELAY_CONFIG_DIR") or (Path.home() / ".config/cloud-agent-relay")
)
TERMINAL_STATUSES = {"completed", "failed", "timed_out", "cancelled"}


def load_cli_config(config_dir: Path) -> Tuple[str, str, Dict[str, Any]]:
    """Load broker_url, Bearer token, and full config dictionary."""
    broker_url = (
        os.environ.get("RELAY_BROKER_URL")
        or os.environ.get("BRIDGE_BROKER_URL")
        or ""
    ).strip().rstrip("/")
    token_file = config_dir / "token"
    cfg_obj: Dict[str, Any] = {}

    cfg_file = config_dir / "config.json"
    if cfg_file.is_file():
        disk = json.loads(cfg_file.read_text(encoding="utf-8"))
        if isinstance(disk, dict):
            cfg_obj = disk
            if disk.get("broker_url"):
                broker_url = str(disk["broker_url"]).strip().rstrip("/")
            if disk.get("token_file"):
                token_file = Path(str(disk["token_file"])).expanduser()

    if not broker_url:
        raise ValueError(
            f"Missing broker_url in {cfg_file} (or set RELAY_BROKER_URL=http://<tailscale-ip>:18900)"
        )

    token = (
        os.environ.get("RELAY_TOKEN", "").strip()
        or os.environ.get("BRIDGE_TOKEN", "").strip()
    )
    if not token:
        if not token_file.is_file():
            raise FileNotFoundError(
                f"Token file not found: {token_file} (run server/deploy_nas.sh or place token file)"
            )
        token = token_file.read_text(encoding="utf-8").strip()
    if len(token) < 16:
        raise ValueError("Invalid token (minimum 16 characters)")
    return broker_url, token, cfg_obj


def resolve_webhook_config(
    config_dir: Path, cfg_obj: Dict[str, Any], target: str
) -> Optional[Tuple[str, str]]:
    """Resolve optional Webhook doorbell URL and Bearer key for a target cloud agent."""
    webhooks = cfg_obj.get("webhooks") if isinstance(cfg_obj.get("webhooks"), dict) else {}
    entry = webhooks.get(target) if isinstance(webhooks.get(target), dict) else {}

    url_file = Path(
        str(entry.get("url_file") or (config_dir / f"{target}_webhook_url"))
    ).expanduser()
    key_file = Path(
        str(entry.get("key_file") or (config_dir / f"{target}_webhook_key"))
    ).expanduser()

    url = str(entry.get("url", "") or "").strip()
    if not url and url_file.is_file():
        url = url_file.read_text(encoding="utf-8").strip()
    key = str(entry.get("key", "") or "").strip()
    if not key and key_file.is_file():
        key = key_file.read_text(encoding="utf-8").strip()

    if url and key:
        return url, key
    return None


def resolve_opencli_slack_config(
    config_dir: Path, cfg_obj: Dict[str, Any], target: str
) -> Optional[Tuple[str, str, str]]:
    """Resolve optional OpenCLI background Slack Web doorbell config (dm_url, opencli_bin, client_script)."""
    oc_cfg = (
        cfg_obj.get("opencli_slack")
        if isinstance(cfg_obj.get("opencli_slack"), dict)
        else {}
    )
    entry = oc_cfg.get(target) if isinstance(oc_cfg.get(target), dict) else {}

    url_file = Path(
        str(entry.get("dm_url_file") or (config_dir / f"{target}_slack_dm_url"))
    ).expanduser()
    dm_url = str(entry.get("dm_url", "") or "").strip()
    if not dm_url and url_file.is_file():
        dm_url = url_file.read_text(encoding="utf-8").strip()

    if not dm_url:
        return None
    opencli_bin = str(entry.get("opencli_bin") or shutil.which("opencli") or "opencli")
    client_script = str(
        entry.get("client_script") or "~/agent-data/cloud-agent-relay/dots_client.py"
    )
    return dm_url, opencli_bin, client_script


def build_opencli_doorbell_text(
    task_id: str,
    instruction: str,
    has_attachments: bool,
    output_format: str,
    client_script: str,
) -> str:
    """Build a single-paragraph first-person Slack Web doorbell message (no newlines so Quill will not submit early)."""
    flat_inst = " ".join(instruction.strip().split())
    if len(flat_inst) > 1200:
        flat_inst = flat_inst[:1200] + "... (see full task_file created by claim)"
    attach_note = " (with input attachments downloaded by claim)" if has_attachments else ""
    fmt_note = (
        "summary.md and valid UTF-8 result.json"
        if output_format == "json"
        else "summary.md"
    )
    return (
        f"Please execute relay task {task_id}{attach_note}: {flat_inst} . "
        f"For task claim and artifact upload, run on my connected Mac terminal: "
        f"Step 1: `python3 {client_script} claim --task-id {task_id}` to fetch outbox_dir and any local_input_files; "
        f"Step 2: use your cloud browser/tools to complete the request and write deliverables (including {fmt_note}; never fabricate data) into outbox_dir; "
        f"Step 3: run `python3 {client_script} complete --task-id {task_id} --status completed --outbox <outbox_dir>` on the same Mac to upload back to my private relay, then reply briefly here that it is done."
    )


def trigger_opencli_slack_doorbell(
    dm_url: str,
    text: str,
    opencli_bin: str = "opencli",
    session_name: str = "dots-doorbell",
) -> Tuple[bool, str]:
    """Send a genuine browser-session Slack Web DM via an OpenCLI background Chrome tab (no bot_id tag), then close the tab."""

    def _run(sub_args: List[str], timeout_s: int = 25) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [opencli_bin, "browser", session_name, *sub_args],
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )

    try:
        r_open = _run(["open", dm_url, "--window", "background"], timeout_s=25)
        if r_open.returncode != 0:
            return False, f"open failed: {(r_open.stderr or r_open.stdout).strip()[:200]}"

        r_wait = _run(["wait", "selector", 'div.ql-editor[role="textbox"]'], timeout_s=20)
        if r_wait.returncode != 0:
            return False, f"wait textbox failed: {(r_wait.stderr or r_wait.stdout).strip()[:200]}"

        r_fill = _run(["fill", 'div.ql-editor[role="textbox"]', text], timeout_s=15)
        if r_fill.returncode != 0:
            return False, f"fill failed: {(r_fill.stderr or r_fill.stdout).strip()[:200]}"

        time.sleep(0.25)
        r_click = _run(["click", '[data-qa="texty_send_button"]'], timeout_s=15)
        if r_click.returncode != 0:
            _run(["keys", "Enter"], timeout_s=10)

        sent_ok = False
        for _ in range(6):
            time.sleep(0.4)
            r_chk = _run(
                [
                    "eval",
                    'Boolean(document.querySelector("div.ql-editor[role=textbox]")?.classList.contains("ql-blank"))',
                ],
                timeout_s=10,
            )
            if "true" in (r_chk.stdout or "").lower():
                sent_ok = True
                break

        if not sent_ok:
            _run(["keys", "Enter"], timeout_s=10)
            time.sleep(0.6)
            r_chk2 = _run(
                [
                    "eval",
                    'Boolean(document.querySelector("div.ql-editor[role=textbox]")?.classList.contains("ql-blank"))',
                ],
                timeout_s=10,
            )
            sent_ok = "true" in (r_chk2.stdout or "").lower()

        return (True, "sent_via_opencli_background_tab") if sent_ok else (False, "textbox_not_cleared")
    except Exception as exc:  # noqa: BLE001
        return False, str(exc)[:200]
    finally:
        try:
            r_tabs = _run(["tab", "list"], timeout_s=10)
            raw_out = (r_tabs.stdout or "").strip()
            lb = raw_out.find("[")
            rb = raw_out.rfind("]")
            if lb != -1 and rb > lb:
                for item in json.loads(raw_out[lb : rb + 1]):
                    page_id = str(item.get("page", "")).strip() if isinstance(item, dict) else ""
                    if page_id:
                        _run(["tab", "close", page_id], timeout_s=10)
            _run(["close"], timeout_s=10)
        except Exception:  # noqa: BLE001
            pass


def trigger_webhook(url: str, key: str, task_id: str, target: str) -> Tuple[int, str]:
    """Ring the cloud agent's official HTTPS Webhook doorbell to wake its worker immediately."""
    payload = json.dumps(
        {"event": "task_ready", "task_id": task_id, "target": target},
        ensure_ascii=False,
    ).encode("utf-8")
    headers = {
        "Authorization": f"Bearer {key}",
        "Content-Type": "application/json; charset=utf-8",
    }
    req = urllib.request.Request(url, data=payload, headers=headers, method="POST")
    use_direct = url.startswith("http://127.0.0.1") or url.startswith("http://localhost")
    opener = (
        urllib.request.build_opener(urllib.request.ProxyHandler({}))
        if use_direct
        else urllib.request.build_opener()
    )
    try:
        with opener.open(req, timeout=20) as resp:
            return resp.status, resp.read().decode("utf-8", errors="replace")[:300]
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", errors="replace")[:300]


class DispatchClient:
    """Direct HTTP client for the private Tailscale relay (bypasses HTTP_PROXY)."""

    def __init__(self, broker_url: str, token: str, timeout: int = 30) -> None:
        self.broker_url = broker_url.rstrip("/")
        self.token = token
        self.timeout = timeout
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

    def pull_outputs(self, task: Dict[str, Any], out_dir: Path) -> List[Path]:
        """Download all output files for a task into out_dir, plus task_receipt.json."""
        out_dir.mkdir(parents=True, exist_ok=True)
        task_id = str(task["task_id"])
        saved: List[Path] = []

        receipt_path = out_dir / "task_receipt.json"
        receipt_path.write_text(json.dumps(task, ensure_ascii=False, indent=2), encoding="utf-8")
        saved.append(receipt_path)

        for item in task.get("output_files") or []:
            fname = str(item.get("name", "")).strip()
            if not fname:
                continue
            code, raw = self.request_bytes(
                "GET", f"/api/tasks/{quote(task_id)}/files/{quote(fname)}"
            )
            if code != 200:
                raise RuntimeError(f"Failed to download artifact {fname}: HTTP {code}")
            dst = out_dir / fname
            dst.write_bytes(raw)
            saved.append(dst)

        summary_file = out_dir / "summary.md"
        if not summary_file.exists() and task.get("result_summary"):
            summary_file.write_text(str(task["result_summary"]), encoding="utf-8")
            saved.append(summary_file)
        return saved


def cmd_health(client: DispatchClient, as_json: bool) -> int:
    code, data = client.request_json("GET", "/api/status")
    if code != 200:
        print(f"Relay error: HTTP {code} {data}", file=sys.stderr)
        return 1
    if as_json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return 0
    print(f"Broker: OK ({client.broker_url})  server_time={data.get('server_time')}")
    bots = data.get("bots") or []
    if not bots:
        print("Bots: none seen yet (waiting for first worker heartbeat)")
    else:
        for b in bots:
            state = "ONLINE" if b.get("online") else "OFFLINE"
            print(
                f"  - {b['target']}: {state} (last_seen={b['seconds_ago']}s ago, "
                f"at={b['last_seen_at']}, info={b.get('client_info') or '-'})"
            )
    counts = data.get("counts") or {}
    if counts:
        print("Queues:")
        for target, stat in sorted(counts.items()):
            summary = ", ".join(f"{k}={v}" for k, v in sorted(stat.items()))
            print(f"  - {target}: {summary}")
    return 0


def cmd_submit(
    client: DispatchClient,
    args: argparse.Namespace,
    config_dir: Path,
    cfg_obj: Dict[str, Any],
) -> int:
    instruction = args.instruction
    if args.instruction_file:
        instruction = Path(args.instruction_file).expanduser().read_text(encoding="utf-8")
    job_type = (args.job_type or "").strip().lower()

    params: Dict[str, Any] = {}
    if args.params:
        parsed = json.loads(args.params)
        if not isinstance(parsed, dict):
            print("--params must be a JSON object", file=sys.stderr)
            return 2
        params.update(parsed)
    for kv in args.param or []:
        if "=" not in kv:
            print(f"--param must be key=value, got: {kv!r}", file=sys.stderr)
            return 2
        k, v = kv.split("=", 1)
        params[k.strip()] = v.strip()

    if (not instruction or not instruction.strip()) and not job_type:
        print("Provide an instruction, --instruction-file, or --job-type", file=sys.stderr)
        return 2

    context = args.context or ""
    if args.context_file:
        ctx_text = Path(args.context_file).expanduser().read_text(encoding="utf-8")
        context = f"{context}\n\n{ctx_text}".strip() if context else ctx_text

    attachments: List[Dict[str, str]] = []
    for fpath_str in args.attach or []:
        fpath = Path(fpath_str).expanduser()
        if not fpath.is_file():
            print(f"Attachment not found: {fpath}", file=sys.stderr)
            return 2
        attachments.append(
            {
                "name": fpath.name,
                "content_b64": base64.b64encode(fpath.read_bytes()).decode("ascii"),
            }
        )

    payload: Dict[str, Any] = {
        "target": args.to,
        "instruction": (instruction or "").strip(),
        "job_type": job_type,
        "params": params,
        "context": context,
        "output_format": args.format,
        "timeout_secs": args.timeout,
        "conversation_id": args.conversation_id or "",
        "metadata": {},
        "attachments": attachments,
    }
    code, task = client.request_json("POST", "/api/tasks", payload=payload)
    if code != 201 or not isinstance(task, dict):
        print(f"Submit failed: HTTP {code} {task}", file=sys.stderr)
        return 1

    task_id = str(task["task_id"])

    webhook_result: Optional[Dict[str, Any]] = None
    opencli_result: Optional[Dict[str, Any]] = None
    if not args.no_webhook:
        wh = resolve_webhook_config(config_dir, cfg_obj, args.to)
        if wh is not None:
            wh_url, wh_key = wh
            wh_code, wh_body = trigger_webhook(wh_url, wh_key, task_id, args.to)
            webhook_result = {"http_status": wh_code, "ok": 200 <= wh_code < 300}
            if not (200 <= wh_code < 300):
                print(
                    f"Warning: task {task_id} queued, but {args.to} Webhook returned HTTP {wh_code}: {wh_body}",
                    file=sys.stderr,
                )
            elif not args.json:
                print(f"[{task_id}] Triggered {args.to} Webhook wakeup (HTTP {wh_code})", file=sys.stderr)

        oc = resolve_opencli_slack_config(config_dir, cfg_obj, args.to)
        if oc is not None:
            dm_url, opencli_bin, client_script = oc
            doorbell_text = build_opencli_doorbell_text(
                task_id=task_id,
                instruction=(instruction or "").strip(),
                has_attachments=bool(attachments),
                output_format=args.format,
                client_script=client_script,
            )
            oc_ok, oc_detail = trigger_opencli_slack_doorbell(
                dm_url=dm_url,
                text=doorbell_text,
                opencli_bin=opencli_bin,
            )
            opencli_result = {"ok": oc_ok, "detail": oc_detail}
            if not oc_ok:
                print(
                    f"Warning: task {task_id} queued, but {args.to} OpenCLI doorbell failed: {oc_detail}",
                    file=sys.stderr,
                )
            elif not args.json:
                print(f"[{task_id}] Triggered {args.to} OpenCLI background doorbell ({oc_detail})", file=sys.stderr)

    if not args.wait:
        if args.json:
            out_task = dict(task)
            if webhook_result is not None:
                out_task["webhook"] = webhook_result
            if opencli_result is not None:
                out_task["opencli_doorbell"] = opencli_result
            print(json.dumps(out_task, ensure_ascii=False, indent=2))
        else:
            label = f"job_type={job_type}" if job_type else "freeform"
            print(f"Submitted task {task_id} -> {task['target']} ({label}, status={task['status']})")
        return 0

    deadline = time.time() + args.wait_timeout
    last_status = task["status"]
    if not args.json:
        print(f"Submitted task {task_id} -> {task['target']}, waiting for completion...", file=sys.stderr)

    while True:
        code, cur = client.request_json("GET", f"/api/tasks/{quote(task_id)}")
        if code != 200 or not isinstance(cur, dict):
            print(f"Status poll failed: HTTP {code} {cur}", file=sys.stderr)
            return 1
        st = str(cur["status"])
        if st != last_status and not args.json:
            print(f"[{task_id}] Status: {last_status} -> {st}", file=sys.stderr)
            last_status = st
        if st in TERMINAL_STATUSES:
            saved_paths: List[str] = []
            if args.out:
                saved = client.pull_outputs(cur, Path(args.out).expanduser())
                saved_paths = [str(p) for p in saved]
            if args.json:
                out_obj = dict(cur)
                if saved_paths:
                    out_obj["saved_files"] = saved_paths
                print(json.dumps(out_obj, ensure_ascii=False, indent=2))
            else:
                print(f"\n=== Task {task_id} ({st}) ===")
                if cur.get("error"):
                    print(f"Error: {cur['error']}")
                if cur.get("result_summary"):
                    print(cur["result_summary"])
                if saved_paths:
                    print("\nSaved files:")
                    for sp in saved_paths:
                        print(f"  - {sp}")
            return 0 if st == "completed" else 1
        if time.time() >= deadline:
            print(
                f"Wait timed out ({args.wait_timeout}s), current status={st}. Use status/pull later: {task_id}",
                file=sys.stderr,
            )
            return 3
        time.sleep(args.poll_interval)


def cmd_status(client: DispatchClient, task_id: str, as_json: bool) -> int:
    code, task = client.request_json("GET", f"/api/tasks/{quote(task_id)}")
    if code != 200 or not isinstance(task, dict):
        print(f"Query failed: HTTP {code} {task}", file=sys.stderr)
        return 1
    if as_json:
        print(json.dumps(task, ensure_ascii=False, indent=2))
        return 0
    print(f"task_id:      {task['task_id']}")
    print(f"target:       {task['target']}")
    print(f"status:       {task['status']}")
    print(f"created_at:   {task['created_at']}")
    print(f"claimed_at:   {task.get('claimed_at') or '-'}")
    print(f"completed_at: {task.get('completed_at') or '-'}")
    if task.get("error"):
        print(f"error:        {task['error']}")
    files = task.get("output_files") or []
    print(f"output_files: {', '.join(f['name'] for f in files) if files else '-'}")
    if task.get("result_summary"):
        print("\n--- Summary ---")
        print(task["result_summary"])
    return 0


def cmd_list(client: DispatchClient, args: argparse.Namespace) -> int:
    qs_parts = [f"limit={args.limit}"]
    if args.to:
        qs_parts.append(f"target={quote(args.to)}")
    if args.status:
        qs_parts.append(f"status={quote(args.status)}")
    code, data = client.request_json("GET", f"/api/tasks?{'&'.join(qs_parts)}")
    if code != 200 or not isinstance(data, dict):
        print(f"List failed: HTTP {code} {data}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return 0
    tasks = data.get("tasks") or []
    if not tasks:
        print("No tasks found")
        return 0
    for t in tasks:
        if t.get("job_type"):
            brief = f"[{t['job_type']}] {json.dumps(t.get('params') or {}, ensure_ascii=False)}"[:60]
        else:
            brief = str(t["instruction"]).replace("\n", " ")[:60]
        print(f"{t['task_id']}  {t['target']:8}  {t['status']:10}  {t['created_at']}  {brief}")
    return 0


def cmd_pull(client: DispatchClient, task_id: str, out_dir: Path, as_json: bool) -> int:
    code, task = client.request_json("GET", f"/api/tasks/{quote(task_id)}")
    if code != 200 or not isinstance(task, dict):
        print(f"Query failed: HTTP {code} {task}", file=sys.stderr)
        return 1
    saved = client.pull_outputs(task, out_dir)
    if as_json:
        print(json.dumps({"task_id": task_id, "saved_files": [str(p) for p in saved]}, ensure_ascii=False))
    else:
        print(f"Pulled artifacts for {task_id} into {out_dir}:")
        for p in saved:
            print(f"  - {p}")
    return 0


def cmd_cancel(client: DispatchClient, task_id: str, as_json: bool) -> int:
    code, task = client.request_json("POST", f"/api/tasks/{quote(task_id)}/cancel", payload={})
    if code != 200:
        print(f"Cancel failed: HTTP {code} {task}", file=sys.stderr)
        return 1
    if as_json:
        print(json.dumps(task, ensure_ascii=False, indent=2))
    else:
        print(f"Cancelled task {task_id}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="cloud-agent-relay local dispatch CLI")
    parser.add_argument("--config-dir", default=str(DEFAULT_CONFIG_DIR))
    parser.add_argument("--json", action="store_true", help="Emit JSON output")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("health", help="Check relay broker and connected cloud agents")

    p_sub = sub.add_parser("submit", help="Submit a task to a cloud agent")
    p_sub.add_argument("instruction", nargs="?", default="", help="Free-form task instruction (e.g. for grokbot)")
    p_sub.add_argument("--to", default="grokbot", help="Target cloud agent name (default: grokbot)")
    p_sub.add_argument("--job-type", default="", help="Whitelisted job type (for muse: fetch_urls / web_search / page_monitor)")
    p_sub.add_argument("--params", default="", help="JSON object string of template parameters")
    p_sub.add_argument("--param", action="append", default=[], help="Single key=value parameter (repeatable)")
    p_sub.add_argument("--instruction-file", default="", help="Read free-form instruction from file")
    p_sub.add_argument("--context", default="", help="Additional context string")
    p_sub.add_argument("--context-file", default="", help="Append context from file")
    p_sub.add_argument("--attach", action="append", default=[], help="Attach input file (repeatable)")
    p_sub.add_argument("--format", default="markdown", choices=["markdown", "json", "files"])
    p_sub.add_argument("--timeout", type=int, default=900, help="Server-side claim timeout seconds (default: 900)")
    p_sub.add_argument("--conversation-id", default="", help="Optional logical thread ID")
    p_sub.add_argument("--no-webhook", action="store_true", help="Queue only; skip automatic Webhook wakeup")
    p_sub.add_argument("--wait", action="store_true", help="Wait synchronously until completion")
    p_sub.add_argument("--wait-timeout", type=int, default=960, help="Local wait timeout seconds (default: 960)")
    p_sub.add_argument("--poll-interval", type=float, default=5.0, help="Status poll interval seconds (default: 5)")
    p_sub.add_argument("--out", default="", help="Directory to automatically pull artifacts into upon completion")

    p_st = sub.add_parser("status", help="Inspect a single task status and summary")
    p_st.add_argument("task_id")

    p_ls = sub.add_parser("list", help="List recent tasks")
    p_ls.add_argument("--to", default="")
    p_ls.add_argument("--status", default="")
    p_ls.add_argument("--limit", type=int, default=20)

    p_pull = sub.add_parser("pull", help="Pull all artifacts and receipt JSON for a task")
    p_pull.add_argument("task_id")
    p_pull.add_argument("--out", required=True, help="Local output directory")

    p_can = sub.add_parser("cancel", help="Cancel a queued or claimed task")
    p_can.add_argument("task_id")

    args = parser.parse_args()
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(message)s")

    cfg_dir = Path(args.config_dir).expanduser()
    broker_url, token, cfg_obj = load_cli_config(cfg_dir)
    client = DispatchClient(broker_url=broker_url, token=token)

    if args.command == "health":
        return cmd_health(client, as_json=args.json)
    if args.command == "submit":
        return cmd_submit(client, args, cfg_dir, cfg_obj)
    if args.command == "status":
        return cmd_status(client, args.task_id, as_json=args.json)
    if args.command == "list":
        return cmd_list(client, args)
    if args.command == "pull":
        return cmd_pull(client, args.task_id, Path(args.out).expanduser(), as_json=args.json)
    if args.command == "cancel":
        return cmd_cancel(client, args.task_id, as_json=args.json)
    return 1


if __name__ == "__main__":
    sys.exit(main())
