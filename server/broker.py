#!/usr/bin/env python3
"""cloud-agent-relay: Zero-dependency private task relay broker (Python 3.8+).

Responsibilities:
- Bind strictly to a private Tailscale/LAN address (or 127.0.0.1 for local tests) with Bearer token auth;
- Persist task queues, statuses, and worker heartbeats across cloud agents (grokbot / muse / etc.) in SQLite (WAL);
- Store per-task input attachments and returned artifacts on disk outside cloud-sync directories.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import logging
import os
import re
import secrets
import shutil
import signal
import sqlite3
import sys
import threading
import time
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, unquote, urlparse

LOGGER = logging.getLogger("cloud_agent_relay.broker")

TASK_ID_RE = re.compile(r"^[A-Za-z0-9_-]{6,64}$")
TARGET_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,31}$")
JOB_TYPE_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,47}$")
UNSAFE_FILENAME_RE = re.compile(r"[\x00-\x1f\x7f/\\]")

MAX_JSON_BODY_BYTES = 16 * 1024 * 1024  # 16 MiB (including small inline attachments)
MAX_FILE_UPLOAD_BYTES = 50 * 1024 * 1024  # 50 MiB max per single file
DEFAULT_TIMEOUT_SECS = 900


def utc_now_iso() -> str:
    """Return ISO8601 UTC timestamp."""
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def utc_now_ts() -> float:
    """Return current UTC Unix timestamp."""
    return time.time()


def sanitize_filename(name: str) -> str:
    """Validate and return a safe filename (Unicode/CJK allowed; path traversal & dotfiles rejected)."""
    raw = name.strip()
    if not raw or "/" in raw or "\\" in raw or UNSAFE_FILENAME_RE.search(raw):
        raise ValueError(f"Invalid filename: {name!r}")
    if raw in (".", "..") or raw.startswith(".") or ".." in raw or len(raw) > 128:
        raise ValueError(f"Invalid filename: {name!r}")
    return raw


def generate_task_id() -> str:
    """Generate a time-sortable unique task ID."""
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    return f"{stamp}-{secrets.token_hex(4)}"


class TaskStore:
    """SQLite (WAL) + local directory store for tasks and file attachments."""

    def __init__(self, data_dir: Path) -> None:
        self.data_dir = data_dir
        self.files_dir = data_dir / "files"
        self.db_path = data_dir / "relay.db"
        self._lock = threading.RLock()

        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.files_dir.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=30.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    def _init_db(self) -> None:
        with self._lock, self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS tasks (
                    task_id TEXT PRIMARY KEY,
                    target TEXT NOT NULL,
                    status TEXT NOT NULL,
                    instruction TEXT NOT NULL DEFAULT '',
                    context TEXT NOT NULL DEFAULT '',
                    job_type TEXT NOT NULL DEFAULT '',
                    params_json TEXT NOT NULL DEFAULT '{}',
                    output_format TEXT NOT NULL DEFAULT 'markdown',
                    conversation_id TEXT NOT NULL DEFAULT '',
                    timeout_secs INTEGER NOT NULL DEFAULT 900,
                    metadata_json TEXT NOT NULL DEFAULT '{}',
                    input_files_json TEXT NOT NULL DEFAULT '[]',
                    result_summary TEXT NOT NULL DEFAULT '',
                    result_json TEXT,
                    output_files_json TEXT NOT NULL DEFAULT '[]',
                    error TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    created_ts REAL NOT NULL,
                    claimed_at TEXT,
                    claimed_ts REAL,
                    completed_at TEXT,
                    completed_ts REAL
                );

                CREATE INDEX IF NOT EXISTS idx_tasks_target_status_created
                    ON tasks(target, status, created_ts);

                CREATE TABLE IF NOT EXISTS bots (
                    target TEXT PRIMARY KEY,
                    last_seen_at TEXT NOT NULL,
                    last_seen_ts REAL NOT NULL,
                    client_info TEXT NOT NULL DEFAULT ''
                );
                """
            )
            existing_cols = {
                r["name"] for r in conn.execute("PRAGMA table_info(tasks)").fetchall()
            }
            if "job_type" not in existing_cols:
                conn.execute("ALTER TABLE tasks ADD COLUMN job_type TEXT NOT NULL DEFAULT ''")
            if "params_json" not in existing_cols:
                conn.execute("ALTER TABLE tasks ADD COLUMN params_json TEXT NOT NULL DEFAULT '{}'")

    def _task_dir(self, task_id: str, kind: str) -> Path:
        if not TASK_ID_RE.match(task_id):
            raise ValueError(f"Invalid task_id: {task_id!r}")
        if kind not in ("input", "output"):
            raise ValueError(f"Invalid directory kind: {kind!r}")
        return self.files_dir / task_id / kind

    def _expire_stale_tasks(self, conn: sqlite3.Connection, target: Optional[str] = None) -> int:
        """Mark stale claimed tasks as timed_out to avoid silent hangs."""
        now_ts = utc_now_ts()
        now_iso = utc_now_iso()
        if target:
            cur = conn.execute(
                """
                UPDATE tasks
                SET status = 'timed_out',
                    error = 'Task timed out (exceeded timeout_secs without completion receipt)',
                    completed_at = ?,
                    completed_ts = ?
                WHERE target = ? AND status = 'claimed'
                  AND claimed_ts IS NOT NULL
                  AND (? - claimed_ts) > timeout_secs
                """,
                (now_iso, now_ts, target, now_ts),
            )
        else:
            cur = conn.execute(
                """
                UPDATE tasks
                SET status = 'timed_out',
                    error = 'Task timed out (exceeded timeout_secs without completion receipt)',
                    completed_at = ?,
                    completed_ts = ?
                WHERE status = 'claimed'
                  AND claimed_ts IS NOT NULL
                  AND (? - claimed_ts) > timeout_secs
                """,
                (now_iso, now_ts, now_ts),
            )
        return cur.rowcount

    @staticmethod
    def _row_to_dict(row: sqlite3.Row) -> Dict[str, Any]:
        result_raw = row["result_json"]
        parsed_result: Any = None
        if result_raw:
            try:
                parsed_result = json.loads(result_raw)
            except json.JSONDecodeError:
                parsed_result = result_raw
        return {
            "task_id": row["task_id"],
            "target": row["target"],
            "status": row["status"],
            "job_type": row["job_type"],
            "params": json.loads(row["params_json"] or "{}"),
            "instruction": row["instruction"],
            "context": row["context"],
            "output_format": row["output_format"],
            "conversation_id": row["conversation_id"],
            "timeout_secs": row["timeout_secs"],
            "metadata": json.loads(row["metadata_json"] or "{}"),
            "input_files": json.loads(row["input_files_json"] or "[]"),
            "result_summary": row["result_summary"],
            "result": parsed_result,
            "output_files": json.loads(row["output_files_json"] or "[]"),
            "error": row["error"],
            "created_at": row["created_at"],
            "claimed_at": row["claimed_at"],
            "completed_at": row["completed_at"],
        }

    def create_task(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        target = str(payload.get("target", "")).strip().lower()
        if not TARGET_RE.match(target):
            raise ValueError("target must be 2-32 lowercase alphanumeric/hyphen chars (e.g. grokbot, muse)")

        instruction = str(payload.get("instruction", "") or "").strip()
        job_type = str(payload.get("job_type", "") or "").strip().lower()
        if job_type and not JOB_TYPE_RE.match(job_type):
            raise ValueError("job_type must be 2-48 lowercase alphanumeric/underscore/hyphen chars")
        params = payload.get("params") or {}
        if not isinstance(params, dict):
            raise ValueError("params must be a JSON object")
        if not instruction and not job_type:
            raise ValueError("instruction and job_type cannot both be empty")

        context = str(payload.get("context", "") or "")
        output_format = str(payload.get("output_format", "markdown") or "markdown").strip()
        conversation_id = str(payload.get("conversation_id", "") or "").strip()
        timeout_secs = int(payload.get("timeout_secs", DEFAULT_TIMEOUT_SECS))
        if timeout_secs < 30 or timeout_secs > 14400:
            raise ValueError("timeout_secs must be between 30 and 14400")

        metadata = payload.get("metadata") or {}
        if not isinstance(metadata, dict):
            raise ValueError("metadata must be a JSON object")

        task_id = generate_task_id()
        now_iso = utc_now_iso()
        now_ts = utc_now_ts()

        input_files: List[Dict[str, Any]] = []
        attachments = payload.get("attachments") or []
        if not isinstance(attachments, list):
            raise ValueError("attachments must be an array")

        if attachments:
            in_dir = self._task_dir(task_id, "input")
            in_dir.mkdir(parents=True, exist_ok=True)
            for item in attachments:
                if not isinstance(item, dict):
                    raise ValueError("each attachment must be an object")
                fname = sanitize_filename(str(item.get("name", "")))
                raw_b64 = item.get("content_b64")
                if not isinstance(raw_b64, str):
                    raise ValueError(f"attachment {fname} missing content_b64")
                raw = base64.b64decode(raw_b64)
                if len(raw) > MAX_FILE_UPLOAD_BYTES:
                    raise ValueError(f"attachment {fname} exceeds size limit")
                fpath = in_dir / fname
                fpath.write_bytes(raw)
                input_files.append(
                    {
                        "name": fname,
                        "size": len(raw),
                        "sha256": hashlib.sha256(raw).hexdigest(),
                    }
                )

        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO tasks (
                    task_id, target, status, instruction, context, job_type, params_json,
                    output_format, conversation_id, timeout_secs, metadata_json,
                    input_files_json, created_at, created_ts
                ) VALUES (?, ?, 'queued', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    task_id,
                    target,
                    instruction,
                    context,
                    job_type,
                    json.dumps(params, ensure_ascii=False),
                    output_format,
                    conversation_id,
                    timeout_secs,
                    json.dumps(metadata, ensure_ascii=False),
                    json.dumps(input_files, ensure_ascii=False),
                    now_iso,
                    now_ts,
                ),
            )
            row = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
            assert row is not None
            return self._row_to_dict(row)

    def record_heartbeat(self, target: str, client_info: str = "") -> None:
        if not TARGET_RE.match(target):
            raise ValueError(f"Invalid target: {target!r}")
        now_iso = utc_now_iso()
        now_ts = utc_now_ts()
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO bots (target, last_seen_at, last_seen_ts, client_info)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(target) DO UPDATE SET
                    last_seen_at = excluded.last_seen_at,
                    last_seen_ts = excluded.last_seen_ts,
                    client_info = CASE
                        WHEN excluded.client_info != '' THEN excluded.client_info
                        ELSE bots.client_info
                    END
                """,
                (target, now_iso, now_ts, client_info[:200]),
            )

    def claim_next_task(
        self,
        target: str,
        client_info: str = "",
        task_id: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        if not TARGET_RE.match(target):
            raise ValueError(f"Invalid target: {target!r}")
        if task_id and not TASK_ID_RE.match(task_id):
            raise ValueError(f"Invalid task_id: {task_id!r}")
        now_iso = utc_now_iso()
        now_ts = utc_now_ts()
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO bots (target, last_seen_at, last_seen_ts, client_info)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(target) DO UPDATE SET
                    last_seen_at = excluded.last_seen_at,
                    last_seen_ts = excluded.last_seen_ts,
                    client_info = CASE
                        WHEN excluded.client_info != '' THEN excluded.client_info
                        ELSE bots.client_info
                    END
                """,
                (target, now_iso, now_ts, client_info[:200]),
            )
            self._expire_stale_tasks(conn, target=target)
            if task_id:
                row = conn.execute(
                    """
                    SELECT task_id FROM tasks
                    WHERE task_id = ? AND target = ? AND status = 'queued'
                    """,
                    (task_id, target),
                ).fetchone()
            else:
                row = conn.execute(
                    """
                    SELECT task_id FROM tasks
                    WHERE target = ? AND status = 'queued'
                    ORDER BY created_ts ASC
                    LIMIT 1
                    """,
                    (target,),
                ).fetchone()
            if row is None:
                return None
            claimed_id = row["task_id"]
            conn.execute(
                """
                UPDATE tasks
                SET status = 'claimed', claimed_at = ?, claimed_ts = ?
                WHERE task_id = ? AND status = 'queued'
                """,
                (now_iso, now_ts, claimed_id),
            )
            claimed = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (claimed_id,)).fetchone()
            return self._row_to_dict(claimed) if claimed else None

    def get_task(self, task_id: str) -> Optional[Dict[str, Any]]:
        if not TASK_ID_RE.match(task_id):
            raise ValueError(f"Invalid task_id: {task_id!r}")
        with self._lock, self._connect() as conn:
            self._expire_stale_tasks(conn)
            row = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
            return self._row_to_dict(row) if row else None

    def list_tasks(
        self,
        target: Optional[str] = None,
        status: Optional[str] = None,
        limit: int = 20,
    ) -> List[Dict[str, Any]]:
        limit = max(1, min(limit, 200))
        clauses: List[str] = []
        params: List[Any] = []
        if target:
            if not TARGET_RE.match(target):
                raise ValueError(f"Invalid target: {target!r}")
            clauses.append("target = ?")
            params.append(target)
        if status:
            clauses.append("status = ?")
            params.append(status)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(limit)
        with self._lock, self._connect() as conn:
            self._expire_stale_tasks(conn, target=target)
            rows = conn.execute(
                f"SELECT * FROM tasks {where} ORDER BY created_ts DESC LIMIT ?",
                params,
            ).fetchall()
            return [self._row_to_dict(r) for r in rows]

    def save_output_file(self, task_id: str, filename: str, raw: bytes) -> Dict[str, Any]:
        if not TASK_ID_RE.match(task_id):
            raise ValueError(f"Invalid task_id: {task_id!r}")
        safe_name = sanitize_filename(filename)
        if len(raw) > MAX_FILE_UPLOAD_BYTES:
            raise ValueError("Uploaded file exceeds size limit")

        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT status, output_files_json FROM tasks WHERE task_id = ?", (task_id,)
            ).fetchone()
            if row is None:
                raise KeyError(f"Task not found: {task_id}")
            if row["status"] in ("cancelled",):
                raise RuntimeError("Task is cancelled; output upload rejected")

            out_dir = self._task_dir(task_id, "output")
            out_dir.mkdir(parents=True, exist_ok=True)
            tmp_path = out_dir / f".{safe_name}.tmp"
            final_path = out_dir / safe_name
            tmp_path.write_bytes(raw)
            os.replace(tmp_path, final_path)

            digest = hashlib.sha256(raw).hexdigest()
            meta = {"name": safe_name, "size": len(raw), "sha256": digest}
            existing = json.loads(row["output_files_json"] or "[]")
            updated = [f for f in existing if f.get("name") != safe_name]
            updated.append(meta)
            conn.execute(
                "UPDATE tasks SET output_files_json = ? WHERE task_id = ?",
                (json.dumps(updated, ensure_ascii=False), task_id),
            )
            return meta

    def get_file_path(self, task_id: str, kind: str, filename: str) -> Optional[Path]:
        safe_name = sanitize_filename(filename)
        fpath = self._task_dir(task_id, kind) / safe_name
        return fpath if fpath.is_file() else None

    def complete_task(self, task_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        if not TASK_ID_RE.match(task_id):
            raise ValueError(f"Invalid task_id: {task_id!r}")
        status = str(payload.get("status", "completed")).strip().lower()
        if status not in ("completed", "failed"):
            raise ValueError("status must be completed or failed")
        summary = str(payload.get("summary", "") or "")
        error = str(payload.get("error", "") or "")
        result_obj = payload.get("result")
        result_json = None if result_obj is None else json.dumps(result_obj, ensure_ascii=False)
        now_iso = utc_now_iso()
        now_ts = utc_now_ts()

        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT status FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
            if row is None:
                raise KeyError(f"Task not found: {task_id}")
            if row["status"] == "cancelled":
                raise RuntimeError("Task is cancelled; cannot mark completed")
            conn.execute(
                """
                UPDATE tasks
                SET status = ?,
                    result_summary = ?,
                    result_json = ?,
                    error = ?,
                    completed_at = ?,
                    completed_ts = ?
                WHERE task_id = ?
                """,
                (status, summary, result_json, error, now_iso, now_ts, task_id),
            )
            updated = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
            assert updated is not None
            return self._row_to_dict(updated)

    def cancel_task(self, task_id: str) -> Dict[str, Any]:
        if not TASK_ID_RE.match(task_id):
            raise ValueError(f"Invalid task_id: {task_id!r}")
        now_iso = utc_now_iso()
        now_ts = utc_now_ts()
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT status FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
            if row is None:
                raise KeyError(f"Task not found: {task_id}")
            if row["status"] in ("completed", "failed", "timed_out"):
                raise RuntimeError(f"Task already in terminal state {row['status']}")
            conn.execute(
                """
                UPDATE tasks
                SET status = 'cancelled',
                    error = 'Cancelled by caller',
                    completed_at = ?,
                    completed_ts = ?
                WHERE task_id = ?
                """,
                (now_iso, now_ts, task_id),
            )
            updated = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
            assert updated is not None
            return self._row_to_dict(updated)

    def status_summary(self) -> Dict[str, Any]:
        now_ts = utc_now_ts()
        with self._lock, self._connect() as conn:
            self._expire_stale_tasks(conn)
            counts_rows = conn.execute(
                "SELECT target, status, COUNT(*) AS cnt FROM tasks GROUP BY target, status"
            ).fetchall()
            counts: Dict[str, Dict[str, int]] = {}
            for r in counts_rows:
                counts.setdefault(r["target"], {})[r["status"]] = int(r["cnt"])

            bot_rows = conn.execute("SELECT * FROM bots ORDER BY target ASC").fetchall()
            bots: List[Dict[str, Any]] = []
            for b in bot_rows:
                age = max(0, int(now_ts - float(b["last_seen_ts"])))
                bots.append(
                    {
                        "target": b["target"],
                        "last_seen_at": b["last_seen_at"],
                        "seconds_ago": age,
                        "online": age <= 120,
                        "client_info": b["client_info"],
                    }
                )
            return {"ok": True, "server_time": utc_now_iso(), "bots": bots, "counts": counts}


class BridgeHTTPServer(ThreadingHTTPServer):
    """Multi-threaded HTTP server with shared SQLite store and Bearer token."""

    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, server_address: Tuple[str, int], store: TaskStore, token: str) -> None:
        self.store = store
        self.token = token
        super().__init__(server_address, BridgeHandler)


class BridgeHandler(BaseHTTPRequestHandler):
    """HTTP route handler for cloud-agent-relay."""

    server: BridgeHTTPServer

    def log_message(self, fmt: str, *args: Any) -> None:
        LOGGER.info("%s %s", self.address_string(), fmt % args)

    def _send_json(self, code: int, data: Any) -> None:
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_empty(self, code: int) -> None:
        self.send_response(code)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _check_auth(self) -> bool:
        header = self.headers.get("Authorization", "")
        if not header.startswith("Bearer "):
            self._send_json(HTTPStatus.UNAUTHORIZED, {"error": "Missing Bearer token"})
            return False
        provided = header[7:].strip()
        if not secrets.compare_digest(provided, self.server.token):
            self._send_json(HTTPStatus.FORBIDDEN, {"error": "Invalid token"})
            return False
        return True

    def _read_body(self, max_bytes: int) -> bytes:
        length_str = self.headers.get("Content-Length")
        if length_str is None:
            return b""
        try:
            length = int(length_str)
        except ValueError as exc:
            raise ValueError("Invalid Content-Length") from exc
        if length < 0 or length > max_bytes:
            raise ValueError(f"Request body exceeds limit ({max_bytes} bytes)")
        return self.rfile.read(length) if length > 0 else b""

    def _read_json(self) -> Dict[str, Any]:
        raw = self._read_body(MAX_JSON_BODY_BYTES)
        if not raw:
            return {}
        obj = json.loads(raw.decode("utf-8"))
        if not isinstance(obj, dict):
            raise ValueError("Request body must be a JSON object")
        return obj

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"

        if path == "/health":
            self._send_json(HTTPStatus.OK, {"ok": True, "service": "cloud-agent-relay"})
            return

        if not self._check_auth():
            return

        try:
            if path == "/api/status":
                self._send_json(HTTPStatus.OK, self.server.store.status_summary())
                return

            if path == "/api/tasks":
                qs = parse_qs(parsed.query)
                target = qs.get("target", [None])[0]
                status = qs.get("status", [None])[0]
                limit = int(qs.get("limit", ["20"])[0])
                tasks = self.server.store.list_tasks(target=target, status=status, limit=limit)
                self._send_json(HTTPStatus.OK, {"tasks": tasks})
                return

            m_task = re.match(r"^/api/tasks/([^/]+)$", path)
            if m_task:
                task_id = unquote(m_task.group(1))
                task = self.server.store.get_task(task_id)
                if task is None:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "Task not found"})
                else:
                    self._send_json(HTTPStatus.OK, task)
                return

            m_file = re.match(r"^/api/tasks/([^/]+)/(files|input)/([^/]+)$", path)
            if m_file:
                task_id = unquote(m_file.group(1))
                kind = "output" if m_file.group(2) == "files" else "input"
                filename = unquote(m_file.group(3))
                fpath = self.server.store.get_file_path(task_id, kind, filename)
                if fpath is None:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "File not found"})
                    return
                size = fpath.stat().st_size
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(size))
                self.end_headers()
                with fpath.open("rb") as fh:
                    shutil.copyfileobj(fh, self.wfile, length=64 * 1024)
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Unknown endpoint"})
        except ValueError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
        except Exception as exc:  # noqa: BLE001
            LOGGER.exception("GET %s failed", path)
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": f"Internal error: {exc}"})

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"

        if not self._check_auth():
            return

        try:
            if path == "/api/tasks":
                payload = self._read_json()
                task = self.server.store.create_task(payload)
                self._send_json(HTTPStatus.CREATED, task)
                return

            m_claim = re.match(r"^/api/bots/([^/]+)/claim$", path)
            if m_claim:
                target = unquote(m_claim.group(1)).lower()
                payload = self._read_json()
                client_info = str(payload.get("client_info", "") or "")
                wanted_id = str(payload.get("task_id", "") or "").strip() or None
                task = self.server.store.claim_next_task(
                    target, client_info=client_info, task_id=wanted_id
                )
                if task is None:
                    self._send_empty(HTTPStatus.NO_CONTENT)
                else:
                    self._send_json(HTTPStatus.OK, task)
                return

            m_hb = re.match(r"^/api/bots/([^/]+)/heartbeat$", path)
            if m_hb:
                target = unquote(m_hb.group(1)).lower()
                payload = self._read_json()
                client_info = str(payload.get("client_info", "") or "")
                self.server.store.record_heartbeat(target, client_info=client_info)
                self._send_json(HTTPStatus.OK, {"ok": True, "server_time": utc_now_iso()})
                return

            m_upload = re.match(r"^/api/tasks/([^/]+)/files$", path)
            if m_upload:
                task_id = unquote(m_upload.group(1))
                qs = parse_qs(parsed.query)
                filename = qs.get("name", [""])[0]
                if not filename:
                    raise ValueError("Missing query parameter 'name'")
                raw = self._read_body(MAX_FILE_UPLOAD_BYTES)
                meta = self.server.store.save_output_file(task_id, filename, raw)
                self._send_json(HTTPStatus.OK, meta)
                return

            m_complete = re.match(r"^/api/tasks/([^/]+)/complete$", path)
            if m_complete:
                task_id = unquote(m_complete.group(1))
                payload = self._read_json()
                task = self.server.store.complete_task(task_id, payload)
                self._send_json(HTTPStatus.OK, task)
                return

            m_cancel = re.match(r"^/api/tasks/([^/]+)/cancel$", path)
            if m_cancel:
                task_id = unquote(m_cancel.group(1))
                task = self.server.store.cancel_task(task_id)
                self._send_json(HTTPStatus.OK, task)
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Unknown endpoint"})
        except KeyError as exc:
            self._send_json(HTTPStatus.NOT_FOUND, {"error": str(exc)})
        except RuntimeError as exc:
            self._send_json(HTTPStatus.CONFLICT, {"error": str(exc)})
        except (ValueError, json.JSONDecodeError) as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
        except Exception as exc:  # noqa: BLE001
            LOGGER.exception("POST %s failed", path)
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": f"Internal error: {exc}"})


def load_token(token_file: Optional[str]) -> str:
    """Load Bearer token from file or RELAY_TOKEN / BRIDGE_TOKEN environment variable."""
    if token_file:
        text = Path(token_file).read_text(encoding="utf-8").strip()
        if len(text) < 16:
            raise ValueError("Token file content too short (minimum 16 chars)")
        return text
    env_token = (
        os.environ.get("RELAY_TOKEN", "").strip()
        or os.environ.get("BRIDGE_TOKEN", "").strip()
    )
    if len(env_token) < 16:
        raise ValueError("Missing valid --token-file or RELAY_TOKEN (minimum 16 chars)")
    return env_token


def start_server_with_bind_retry(
    host: str,
    port: int,
    store: TaskStore,
    token: str,
    retry_secs: int = 60,
) -> BridgeHTTPServer:
    """Retry binding to the target Tailscale IP during boot; never fall back to 0.0.0.0."""
    deadline = time.time() + max(0, retry_secs)
    while True:
        try:
            return BridgeHTTPServer((host, port), store, token)
        except OSError as exc:
            if time.time() >= deadline:
                raise
            LOGGER.warning("Bind %s:%s failed (%s), retrying in 2s...", host, port, exc)
            time.sleep(2)


def main() -> int:
    default_host = (
        os.environ.get("RELAY_HOST")
        or os.environ.get("BRIDGE_HOST")
        or "127.0.0.1"
    )
    default_port = int(
        os.environ.get("RELAY_PORT")
        or os.environ.get("BRIDGE_PORT")
        or "18900"
    )
    default_data = (
        os.environ.get("RELAY_DATA_DIR")
        or os.environ.get("BRIDGE_DATA_DIR")
        or "/data"
    )
    default_token_file = (
        os.environ.get("RELAY_TOKEN_FILE")
        or os.environ.get("BRIDGE_TOKEN_FILE")
    )

    parser = argparse.ArgumentParser(description="cloud-agent-relay private task broker")
    parser.add_argument("--host", default=default_host, help="Tailscale/private bind IP (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=default_port, help="Listen port (default: 18900)")
    parser.add_argument("--data-dir", default=default_data, help="SQLite & artifact storage directory")
    parser.add_argument("--token-file", default=default_token_file, help="Path to Bearer token file")
    parser.add_argument("--bind-retry-secs", type=int, default=60)
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )

    token = load_token(args.token_file)
    store = TaskStore(Path(args.data_dir))
    server = start_server_with_bind_retry(
        args.host, args.port, store, token, retry_secs=args.bind_retry_secs
    )

    def _handle_signal(signum: int, _frame: Any) -> None:
        LOGGER.info("Received signal %s, shutting down...", signum)
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    LOGGER.info("cloud-agent-relay listening on http://%s:%s (data_dir=%s)", args.host, args.port, args.data_dir)
    try:
        server.serve_forever()
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
