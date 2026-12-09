from __future__ import annotations

import json
import socket
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from fastapi.testclient import TestClient

from mail_server import clients
from mail_server.config import build_config, save_config_atomic
from mail_server.db_log import DbLogger, mail_llm_class
from mail_server.llm import LlmWorker, get_llm_stats, normalize_signature
from mail_server.storage import MailStorage
from mail_server.supervisor import ServerSupervisor
from mail_server.webapp import create_app


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def test_normalize_signature_placeholders():
    s1 = normalize_signature("Ошибка 123 в /var/log/x: таймаут 30 с 10.0.0.5 2026-12-05")
    s2 = normalize_signature("Ошибка 456 в /var/log/y: таймаут 20 с 192.168.1.9 2026-12-06")
    assert s1 == s2
    assert "{num}" in s1
    assert "{path}" in s1
    assert "{ip}" in s1
    assert "{date}" in s1


def test_llm_stats_counts():
    logger = DbLogger(url="sqlite:///:memory:", enabled=True, write_interval=0.1)
    try:
        with logger.engine.begin() as conn:
            conn.execute(
                mail_llm_class.insert(),
                [
                    {
                        "ts": datetime.now(timezone.utc).replace(tzinfo=None),
                        "uid": "1",
                        "mailbox": "alice",
                        "category": "error",
                        "severity": 5,
                        "signature": "db timeout {num}",
                        "summary": "err",
                        "model": "mock",
                    },
                    {
                        "ts": datetime.now(timezone.utc).replace(tzinfo=None),
                        "uid": "2",
                        "mailbox": "alice",
                        "category": "unknown",
                        "severity": 0,
                        "signature": "raw line",
                        "summary": "fail",
                        "model": "regex-fallback",
                    },
                ],
            )
        stats = get_llm_stats(logger)
        assert stats["total"] == 2
        assert stats["counts"]["error"] == 1
        assert stats["unknown"] == 1
        assert stats["max_severity"] == 5
    finally:
        logger.shutdown()


def test_llm_mock_server_non_blocking_retry_fallback_and_reclassify(tmp_path):
    state = {"mode": "ok", "delay": 0.15, "llm_done_at": 0.0}

    class MockLlmHandler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            return

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length).decode("utf-8", "replace")
            time.sleep(state["delay"])
            if state["mode"] == "down":
                self.send_response(500)
                self.end_headers()
                self.wfile.write(b"error")
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            if state["mode"] == "bad_json":
                payload = {"choices": [{"message": {"content": "not json at all"}}]}
            else:
                payload = {
                    "choices": [
                        {
                            "message": {
                                "content": json.dumps(
                                    {
                                        "category": "error",
                                        "severity": 5,
                                        "signature": "Ошибка 123 в /var/log/x: таймаут 30 с",
                                        "summary": "Timeout detected",
                                    }
                                )
                            }
                        }
                    ]
                }
            state["llm_done_at"] = time.monotonic()
            self.wfile.write(json.dumps(payload).encode("utf-8"))

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), MockLlmHandler)
    llm_port = httpd.server_address[1]
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()

    smtp_port = _free_port()
    pop3_port = _free_port()
    cfg = build_config(
        {
            "settings": {
                "smtp_port": smtp_port,
                "pop3_port": pop3_port,
                "smtp_auth_required": False,
                "pop3_auth_required": False,
                "storage_root": str(tmp_path / "mail"),
            },
            "mailboxes": [{"login": "alice", "password": "", "domain": "example.local"}],
            "database": {"enabled": True, "url": f"sqlite:///{tmp_path / 'llm_mock.db'}", "write_interval_seconds": 1},
            "llm": {
                "enabled": True,
                "base_url": f"http://127.0.0.1:{llm_port}/v1",
                "model": "mock-qwen",
                "timeout_seconds": 5,
            },
        }
    )
    cfg_path = tmp_path / "config.json"
    save_config_atomic(cfg_path, cfg)
    storage = MailStorage(cfg.settings.storage_root)
    logger = DbLogger(url=cfg.database.url, enabled=True, write_interval=0.1)
    worker = LlmWorker(cfg.llm, storage, logger)
    sup = ServerSupervisor(cfg, storage, logger=logger, on_message=worker.enqueue)
    app = create_app(cfg_path, sup, storage, logger, llm_worker=worker)
    try:
        with TestClient(app) as client:
            assert client.post("/api/server/start").status_code == 200

            # 1. SMTP 250 finishes BEFORE delayed mock LLM finishes
            state["llm_done_at"] = 0.0
            refused = clients.send_message(
                "127.0.0.1",
                smtp_port,
                "ops@example.local",
                "alice@example.local",
                "Ошибка 123 в /var/log/x: таймаут 30 с",
                "body",
            )
            smtp_done_at = time.monotonic()
            assert refused == {}
            assert state["llm_done_at"] == 0.0 or smtp_done_at <= state["llm_done_at"]

            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                if client.get("/api/llm/stats").json()["total"] >= 1:
                    break
                time.sleep(0.05)
            stats = client.get("/api/llm/stats").json()
            assert stats["counts"]["error"] == 1

            # 2. Invalid JSON -> retries and stores unknown
            state["delay"] = 0.01
            state["mode"] = "bad_json"
            clients.send_message(
                "127.0.0.1",
                smtp_port,
                "ops@example.local",
                "alice@example.local",
                "Bad JSON Fallback 77",
                "body",
            )
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                if client.get("/api/llm/stats").json()["unknown"] >= 1:
                    break
                time.sleep(0.05)
            assert client.get("/api/llm/stats").json()["unknown"] == 1

            # 3. Reclassify unknown after LLM recovers
            state["mode"] = "ok"
            reclass = client.post("/api/llm/reclassify", json={"mailbox": "alice"})
            assert reclass.status_code == 200
            assert reclass.json()["updated"] == 1
            assert client.get("/api/llm/stats").json()["unknown"] == 0

            # 4. Unavailable LLM logs classify_fail and still delivers
            state["mode"] = "down"
            clients.send_message(
                "127.0.0.1",
                smtp_port,
                "ops@example.local",
                "alice@example.local",
                "Down fallback test",
                "body",
            )
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                logs = client.get("/api/logs?component=llm&search=classify_fail").json()
                if logs["total"] >= 1:
                    break
                time.sleep(0.05)
            assert client.get("/api/logs?component=llm&search=classify_fail").json()["total"] >= 1
    finally:
        if sup.state == "RUNNING":
            sup.stop("web")
        logger.shutdown()
        httpd.shutdown()
        httpd.server_close()
