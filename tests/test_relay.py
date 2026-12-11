#!/usr/bin/env python3
"""Unit and end-to-end integration tests for cloud-agent-relay.

Covers:
1. Bearer token authentication & filename path-traversal guards;
2. Meta Muse port-3130 HTTP CONNECT proxy + pure-parameter whitelist + instruction stripping;
3. Grok Bot official Webhook doorbell + direct Tailscale claim, Unicode attachment download, and upload;
4. Cancellation and stale-claim timeout expiration.
"""
from __future__ import annotations

import base64
import json
import os
import select
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "server"))
sys.path.insert(0, str(REPO_ROOT / "bots" / "muse"))
sys.path.insert(0, str(REPO_ROOT / "cli"))

import broker  # noqa: E402
import cloud_dispatch  # noqa: E402


class MockConnectProxy:
    """Simulates Muse's egress proxy on port 3130 (HTTP CONNECT + Basic Proxy-Authorization)."""

    def __init__(self, expected_auth: Optional[str] = None) -> None:
        self.expected_auth = expected_auth
        self.connect_count = 0
        self.last_target: Optional[str] = None
        self._stop = threading.Event()
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", 0))
        self.port = self._sock.getsockname()[1]
        self._sock.listen(16)
        self._sock.settimeout(0.2)
        self._thread = threading.Thread(target=self._accept_loop, daemon=True)
        self._thread.start()

    def _accept_loop(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(target=self._handle, args=(conn,), daemon=True).start()

    def _handle(self, client_sock: socket.socket) -> None:
        upstream: Optional[socket.socket] = None
        try:
            client_sock.settimeout(5.0)
            buf = b""
            while b"\r\n\r\n" not in buf:
                chunk = client_sock.recv(4096)
                if not chunk:
                    return
                buf += chunk
            head, rest = buf.split(b"\r\n\r\n", 1)
            lines = head.decode("iso-8859-1").split("\r\n")
            req_line = lines[0].split()
            if len(req_line) < 2 or req_line[0].upper() != "CONNECT":
                client_sock.sendall(b"HTTP/1.1 405 Method Not Allowed\r\n\r\n")
                return
            headers = {}
            for ln in lines[1:]:
                if ":" in ln:
                    k, v = ln.split(":", 1)
                    headers[k.strip().lower()] = v.strip()
            if self.expected_auth:
                expected_hdr = "Basic " + base64.b64encode(self.expected_auth.encode()).decode()
                if headers.get("proxy-authorization") != expected_hdr:
                    client_sock.sendall(b"HTTP/1.1 407 Proxy Authentication Required\r\n\r\n")
                    return

            target = req_line[1]
            host, port_s = target.rsplit(":", 1)
            upstream = socket.create_connection((host, int(port_s)), timeout=5.0)
            self.connect_count += 1
            self.last_target = target
            client_sock.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            if rest:
                upstream.sendall(rest)

            sockets = [client_sock, upstream]
            while True:
                readable, _, _ = select.select(sockets, [], [], 5.0)
                if not readable:
                    break
                for s in readable:
                    data = s.recv(65536)
                    if not data:
                        return
                    dst = upstream if s is client_sock else client_sock
                    dst.sendall(data)
        except OSError:
            pass
        finally:
            if upstream is not None:
                upstream.close()
            client_sock.close()

    def close(self) -> None:
        self._stop.set()
        self._sock.close()
        self._thread.join(timeout=2.0)


class MockWebhookServer:
    """Simulates Grok Bot's official Webhook endpoint (Bearer key check + payload capture)."""

    def __init__(self, expected_key: str) -> None:
        self.expected_key = expected_key
        self.received: List[Dict[str, Any]] = []
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt: str, *args: Any) -> None:
                return

            def do_POST(self) -> None:
                auth = self.headers.get("Authorization", "")
                if auth != f"Bearer {parent.expected_key}":
                    self.send_response(401)
                    self.end_headers()
                    return
                length = int(self.headers.get("Content-Length", "0"))
                body = self.rfile.read(length).decode("utf-8") if length > 0 else "{}"
                parent.received.append(json.loads(body))
                resp = json.dumps({"ok": True, "runId": "run_mock_01"}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(resp)))
                self.end_headers()
                self.wfile.write(resp)

        self._httpd = HTTPServer(("127.0.0.1", 0), Handler)
        self.port = self._httpd.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}/webhooks/grokbot-test"
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()
        self._thread.join(timeout=2.0)


class CloudAgentRelayTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp.name)
        self.token = "test_token_0123456789abcdef0123456789abcdef"
        self.store = broker.TaskStore(self.tmp_path / "server_data")
        self.server = broker.BridgeHTTPServer(("127.0.0.1", 0), self.store, self.token)
        self.port = self.server.server_address[1]
        self.broker_url = f"http://127.0.0.1:{self.port}"
        self.server_thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.server_thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.server_thread.join(timeout=2.0)
        self.tmp.cleanup()

    def test_auth_and_security_guards(self) -> None:
        bad_cli = cloud_dispatch.DispatchClient(self.broker_url, "wrong_token_0000000000000000")
        code, health = bad_cli.request_json("GET", "/health", auth=False)
        self.assertEqual(code, 200)
        self.assertTrue(health["ok"])

        code, _ = bad_cli.request_json("GET", "/api/status", auth=False)
        self.assertEqual(code, 401)
        code, _ = bad_cli.request_json("GET", "/api/status", auth=True)
        self.assertEqual(code, 403)

        good_cli = cloud_dispatch.DispatchClient(self.broker_url, self.token)
        code, created = good_cli.request_json(
            "POST",
            "/api/tasks",
            payload={"target": "muse", "job_type": "web_search", "params": {"query": "AI"}},
        )
        self.assertEqual(code, 201)
        tid = created["task_id"]
        for bad_name in ("../escape.txt", ".hidden", "a/b.txt", "foo..bar"):
            c_up, _ = good_cli.request_bytes(
                "POST", f"/api/tasks/{tid}/files?name={bad_name}", body=b"x"
            )
            self.assertEqual(c_up, 400, f"Should reject unsafe filename {bad_name}")

    def test_muse_whitelist_via_http_connect_proxy(self) -> None:
        proxy = MockConnectProxy(expected_auth="u_muse:p@ss:word")
        self.addCleanup(proxy.close)

        cli_cfg_dir = self.tmp_path / "cli_cfg"
        cli_cfg_dir.mkdir()
        (cli_cfg_dir / "token").write_text(self.token, encoding="utf-8")
        (cli_cfg_dir / "config.json").write_text(
            json.dumps({"broker_url": self.broker_url}), encoding="utf-8"
        )

        muse_cfg_dir = self.tmp_path / "muse_cfg"
        muse_cfg_dir.mkdir()
        (muse_cfg_dir / "token").write_text(self.token, encoding="utf-8")
        (muse_cfg_dir / "config.json").write_text(
            json.dumps(
                {
                    "broker_url": self.broker_url,
                    "target": "muse",
                    "tailnet_proxy_port": proxy.port,
                    "use_proxy": True,
                }
            ),
            encoding="utf-8",
        )
        muse_base_dir = self.tmp_path / "muse_work"

        muse_env = dict(os.environ)
        muse_env["PYTHONDONTWRITEBYTECODE"] = "1"
        muse_env["https_proxy"] = "http://u_muse:p%40ss%3Aword@127.0.0.1:8080"
        muse_env.pop("RELAY_PROXY_URL", None)
        muse_env.pop("BRIDGE_PROXY_URL", None)

        cli_env = dict(os.environ)
        cli_env["PYTHONDONTWRITEBYTECODE"] = "1"
        cli_env["HTTP_PROXY"] = "http://127.0.0.1:1"
        cli_env["HTTPS_PROXY"] = "http://127.0.0.1:1"

        # 1. ping + heartbeat over CONNECT proxy
        for cmd in ("ping", "heartbeat"):
            p = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    str(REPO_ROOT / "bots/muse/client.py"),
                    "--config-dir",
                    str(muse_cfg_dir),
                    "--base-dir",
                    str(muse_base_dir),
                    cmd,
                ],
                env=muse_env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(p.returncode, 0, p.stderr)

        # 2. Free-form instruction without job_type is rejected immediately by Muse whitelist
        p_free = subprocess.run(
            [
                sys.executable,
                "-B",
                str(REPO_ROOT / "cli/cloud_dispatch.py"),
                "--config-dir",
                str(cli_cfg_dir),
                "--json",
                "submit",
                "--to",
                "muse",
                "Execute arbitrary free-form command",
            ],
            env=cli_env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(p_free.returncode, 0, p_free.stderr)
        free_tid = json.loads(p_free.stdout)["task_id"]

        p_rej = subprocess.run(
            [
                sys.executable,
                "-B",
                str(REPO_ROOT / "bots/muse/client.py"),
                "--config-dir",
                str(muse_cfg_dir),
                "--base-dir",
                str(muse_base_dir),
                "poll",
            ],
            env=muse_env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(p_rej.returncode, 10)
        rej_task = self.store.get_task(free_tid)
        self.assertIsNotNone(rej_task)
        self.assertEqual(rej_task["status"], "failed")
        self.assertIn("whitelist", rej_task["error"].lower())

        # 3. Valid whitelisted job_type (fetch_urls) claims cleanly and strips instruction/context
        p_sub = subprocess.run(
            [
                sys.executable,
                "-B",
                str(REPO_ROOT / "cli/cloud_dispatch.py"),
                "--config-dir",
                str(cli_cfg_dir),
                "--json",
                "submit",
                "--to",
                "muse",
                "--job-type",
                "fetch_urls",
                "--params",
                json.dumps({"urls": ["https://news.ycombinator.com/"], "max_items": 5}),
                "--format",
                "json",
            ],
            env=cli_env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(p_sub.returncode, 0, p_sub.stderr)
        task_id = json.loads(p_sub.stdout)["task_id"]

        p_poll = subprocess.run(
            [
                sys.executable,
                "-B",
                str(REPO_ROOT / "bots/muse/client.py"),
                "--config-dir",
                str(muse_cfg_dir),
                "--base-dir",
                str(muse_base_dir),
                "poll",
            ],
            env=muse_env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(p_poll.returncode, 0, p_poll.stderr)
        poll_info = json.loads(p_poll.stdout)
        inbox_payload = json.loads(Path(poll_info["task_file"]).read_text(encoding="utf-8"))
        self.assertEqual(inbox_payload["job_type"], "fetch_urls")
        self.assertNotIn("instruction", inbox_payload)
        self.assertNotIn("context", inbox_payload)

        outbox = Path(poll_info["outbox_dir"])
        (outbox / "summary.md").write_text("Fetch completed.", encoding="utf-8")
        (outbox / "result.json").write_text(json.dumps({"count": 5}), encoding="utf-8")
        (outbox / "榜单_20261211.csv").write_text("rank,title\n1,Demo\n", encoding="utf-8")

        p_comp = subprocess.run(
            [
                sys.executable,
                "-B",
                str(REPO_ROOT / "bots/muse/client.py"),
                "--config-dir",
                str(muse_cfg_dir),
                "--base-dir",
                str(muse_base_dir),
                "complete",
                "--task-id",
                task_id,
                "--status",
                "completed",
                "--outbox",
                str(outbox),
            ],
            env=muse_env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(p_comp.returncode, 0, p_comp.stderr)

        pull_dir = self.tmp_path / "muse_pulled"
        p_pull = subprocess.run(
            [
                sys.executable,
                "-B",
                str(REPO_ROOT / "cli/cloud_dispatch.py"),
                "--config-dir",
                str(cli_cfg_dir),
                "pull",
                task_id,
                "--out",
                str(pull_dir),
            ],
            env=cli_env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(p_pull.returncode, 0, p_pull.stderr)
        self.assertIn("Demo", (pull_dir / "榜单_20261211.csv").read_text(encoding="utf-8"))

    def test_grokbot_webhook_doorbell_and_direct_relay(self) -> None:
        webhook_key = "grok_wh_key_abcdef0123456789"
        wh_server = MockWebhookServer(expected_key=webhook_key)
        self.addCleanup(wh_server.close)

        cli_cfg_dir = self.tmp_path / "cli_cfg_gb"
        cli_cfg_dir.mkdir()
        (cli_cfg_dir / "token").write_text(self.token, encoding="utf-8")
        (cli_cfg_dir / "config.json").write_text(
            json.dumps({"broker_url": self.broker_url}), encoding="utf-8"
        )
        (cli_cfg_dir / "grokbot_webhook_url").write_text(wh_server.url, encoding="utf-8")
        (cli_cfg_dir / "grokbot_webhook_key").write_text(webhook_key, encoding="utf-8")

        gb_cfg_dir = self.tmp_path / "gb_cfg"
        gb_cfg_dir.mkdir()
        (gb_cfg_dir / "token").write_text(self.token, encoding="utf-8")
        (gb_cfg_dir / "config.json").write_text(
            json.dumps({"broker_url": self.broker_url, "target": "grokbot", "use_proxy": False}),
            encoding="utf-8",
        )
        gb_base_dir = self.tmp_path / "gb_work"

        sub_env = dict(os.environ)
        sub_env["PYTHONDONTWRITEBYTECODE"] = "1"

        attach_path = self.tmp_path / "研究清单.txt"
        attach_path.write_text("NVDA\nTSM\n", encoding="utf-8")
        p_sub = subprocess.run(
            [
                sys.executable,
                "-B",
                str(REPO_ROOT / "cli/cloud_dispatch.py"),
                "--config-dir",
                str(cli_cfg_dir),
                "--json",
                "submit",
                "--to",
                "grokbot",
                "--attach",
                str(attach_path),
                "Check latest official supply-chain updates for both tickers",
            ],
            env=sub_env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(p_sub.returncode, 0, p_sub.stderr)
        sub_obj = json.loads(p_sub.stdout)
        task_id = sub_obj["task_id"]
        self.assertTrue(sub_obj["webhook"]["ok"])
        self.assertEqual(len(wh_server.received), 1)
        self.assertEqual(wh_server.received[0]["task_id"], task_id)

        p_claim = subprocess.run(
            [
                sys.executable,
                "-B",
                str(REPO_ROOT / "bots/grokbot/client.py"),
                "--config-dir",
                str(gb_cfg_dir),
                "--base-dir",
                str(gb_base_dir),
                "claim",
                "--task-id",
                task_id,
            ],
            env=sub_env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(p_claim.returncode, 0, p_claim.stderr)
        claim_info = json.loads(p_claim.stdout)
        self.assertEqual(claim_info["task_id"], task_id)
        self.assertIn("TSM", Path(claim_info["input_files"][0]).read_text(encoding="utf-8"))

        outbox = Path(claim_info["outbox_dir"])
        (outbox / "summary.md").write_text("Verified supply-chain updates.", encoding="utf-8")
        (outbox / "result.json").write_text(
            json.dumps({"tickers": ["NVDA", "TSM"]}), encoding="utf-8"
        )

        p_comp = subprocess.run(
            [
                sys.executable,
                "-B",
                str(REPO_ROOT / "bots/grokbot/client.py"),
                "--config-dir",
                str(gb_cfg_dir),
                "--base-dir",
                str(gb_base_dir),
                "complete",
                "--task-id",
                task_id,
                "--status",
                "completed",
                "--outbox",
                str(outbox),
            ],
            env=sub_env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(p_comp.returncode, 0, p_comp.stderr)

        pull_dir = self.tmp_path / "gb_pulled"
        p_pull = subprocess.run(
            [
                sys.executable,
                "-B",
                str(REPO_ROOT / "cli/cloud_dispatch.py"),
                "--config-dir",
                str(cli_cfg_dir),
                "pull",
                task_id,
                "--out",
                str(pull_dir),
            ],
            env=sub_env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(p_pull.returncode, 0, p_pull.stderr)
        self.assertIn("supply-chain", (pull_dir / "summary.md").read_text(encoding="utf-8"))

    def test_timeout_and_cancel(self) -> None:
        t1 = self.store.create_task({"target": "grokbot", "instruction": "Will be cancelled"})
        cancelled = self.store.cancel_task(t1["task_id"])
        self.assertEqual(cancelled["status"], "cancelled")
        with self.assertRaises(RuntimeError):
            self.store.complete_task(t1["task_id"], {"status": "completed"})

        t2 = self.store.create_task(
            {"target": "grokbot", "instruction": "Will time out", "timeout_secs": 30}
        )
        claimed = self.store.claim_next_task("grokbot")
        self.assertIsNotNone(claimed)
        with self.store._connect() as conn:  # noqa: SLF001
            conn.execute(
                "UPDATE tasks SET claimed_ts = ? WHERE task_id = ?",
                (time.time() - 60, t2["task_id"]),
            )
        checked = self.store.get_task(t2["task_id"])
        self.assertIsNotNone(checked)
        self.assertEqual(checked["status"], "timed_out")

    def test_dots_connected_mac_and_opencli_background_doorbell(self) -> None:
        cli_cfg_dir = self.tmp_path / "cli_cfg_dots"
        cli_cfg_dir.mkdir()
        (cli_cfg_dir / "token").write_text(self.token, encoding="utf-8")
        log_file = self.tmp_path / "mock_opencli.log"
        stub_bin = self.tmp_path / "mock_opencli.py"
        stub_bin.write_text(
            "#!/usr/bin/env python3\n"
            "import json, pathlib, sys\n"
            f"log = pathlib.Path({str(log_file)!r})\n"
            "with log.open('a', encoding='utf-8') as fh:\n"
            "    fh.write(json.dumps(sys.argv[1:], ensure_ascii=False) + '\\n')\n"
            "cmd = sys.argv[3] if len(sys.argv) > 3 else ''\n"
            "if cmd == 'eval':\n"
            "    print('true')\n"
            "elif cmd == 'tab' and len(sys.argv) > 4 and sys.argv[4] == 'list':\n"
            "    print(json.dumps([{'index': 0, 'page': 'MOCK_TAB_01'}]))\n"
            "else:\n"
            "    print(json.dumps({'ok': True}))\n",
            encoding="utf-8",
        )
        stub_bin.chmod(0o755)

        (cli_cfg_dir / "dots_slack_dm_url").write_text(
            "https://app.slack.com/client/T00000000/D00000000", encoding="utf-8"
        )
        (cli_cfg_dir / "config.json").write_text(
            json.dumps(
                {
                    "broker_url": self.broker_url,
                    "opencli_slack": {"dots": {"opencli_bin": str(stub_bin)}},
                }
            ),
            encoding="utf-8",
        )
        dots_base_dir = self.tmp_path / "dots_work"

        p_sub = subprocess.run(
            [
                sys.executable,
                "-B",
                str(REPO_ROOT / "cli/cloud_dispatch.py"),
                "--config-dir",
                str(cli_cfg_dir),
                "--json",
                "submit",
                "--to",
                "dots",
                "--format",
                "json",
                "Collect top stories and upload artifacts",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(p_sub.returncode, 0, p_sub.stderr)
        sub_obj = json.loads(p_sub.stdout)
        task_id = sub_obj["task_id"]
        self.assertTrue(sub_obj["opencli_doorbell"]["ok"])

        calls = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines()]
        self.assertIn(["browser", "dots-doorbell", "tab", "close", "MOCK_TAB_01"], calls)

        p_claim = subprocess.run(
            [
                sys.executable,
                "-B",
                str(REPO_ROOT / "bots/dots/client.py"),
                "--config-dir",
                str(cli_cfg_dir),
                "--base-dir",
                str(dots_base_dir),
                "claim",
                "--task-id",
                task_id,
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(p_claim.returncode, 0, p_claim.stderr)
        claim_info = json.loads(p_claim.stdout)
        outbox = Path(claim_info["outbox_dir"])
        (outbox / "summary.md").write_text("Dot collection complete.", encoding="utf-8")

        p_comp = subprocess.run(
            [
                sys.executable,
                "-B",
                str(REPO_ROOT / "bots/dots/client.py"),
                "--config-dir",
                str(cli_cfg_dir),
                "--base-dir",
                str(dots_base_dir),
                "complete",
                "--task-id",
                task_id,
                "--status",
                "completed",
                "--outbox",
                str(outbox),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(p_comp.returncode, 0, p_comp.stderr)
        done = self.store.get_task(task_id)
        self.assertIsNotNone(done)
        self.assertEqual(done["status"], "completed")


if __name__ == "__main__":
    unittest.main(verbosity=2)
