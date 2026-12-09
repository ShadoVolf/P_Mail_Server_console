from __future__ import annotations

import json
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from fastapi.testclient import TestClient

from mail_server import clients
from mail_server.config import build_config, save_config_atomic
from mail_server.db_log import DbLogger
from mail_server.llm import LlmWorker
from mail_server.storage import MailStorage
from mail_server.supervisor import ServerSupervisor
from mail_server.webapp import create_app


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def test_webui_end_to_end_flow(tmp_path):
    class MockHandler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            return

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length).decode("utf-8", "replace")
            time.sleep(0.1)
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            body = json.loads(raw)
            user_txt = body["messages"][-1]["content"]
            payload = {
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "category": "error",
                                    "severity": 5,
                                    "signature": user_txt.splitlines()[0],
                                    "summary": "E2E error",
                                }
                            )
                        }
                    }
                ]
            }
            self.wfile.write(json.dumps(payload).encode("utf-8"))

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), MockHandler)
    llm_port = httpd.server_address[1]
    threading.Thread(target=httpd.serve_forever, daemon=True).start()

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
            "archive": {"root": str(tmp_path / "archives")},
            "database": {"enabled": True, "url": f"sqlite:///{tmp_path / 'e2e.db'}", "write_interval_seconds": 1},
            "llm": {"enabled": True, "base_url": f"http://127.0.0.1:{llm_port}/v1", "model": "mock-e2e"},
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
            assert client.get("/api/health").json()["status"] == "ok"
            with client.websocket_connect("/ws/logs") as ws:
                assert ws.receive_json()["type"] == "snapshot"
                assert client.post("/api/server/start").status_code == 200
                assert client.post("/api/mailboxes", json={"login": "carol", "password": "", "domain": "example.local"}).status_code == 201

                assert clients.send_message(
                    "127.0.0.1",
                    smtp_port,
                    "ops@example.local",
                    "carol@example.local",
                    "Ошибка 101 в /var/log/a: таймаут 10 с",
                    "Body 1",
                ) == {}
                assert clients.send_message(
                    "127.0.0.1",
                    smtp_port,
                    "ops@example.local",
                    "carol@example.local",
                    "Ошибка 202 в /var/log/b: таймаут 25 с",
                    "Body 2",
                ) == {}

                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline:
                    if client.get("/api/llm/stats").json()["total"] == 2:
                        break
                    time.sleep(0.05)

                groups = client.get("/api/llm/groups?category=error").json()["groups"]
                assert len(groups) == 1
                assert groups[0]["count"] == 2
                assert groups[0]["max_severity"] == 5

                boxes = client.get("/api/mailboxes").json()["mailboxes"]
                carol = next(b for b in boxes if b["login"] == "carol")
                assert carol["letters"] == 2

                arch = client.post("/api/archives", json={"mailbox": "carol"}).json()
                dl = client.get(f"/api/archives/{arch['name']}")
                assert dl.status_code == 200
                assert dl.content == (tmp_path / "archives" / arch["name"]).read_bytes()

                assert client.delete("/api/mailboxes/carol?archive=true").status_code == 200
                assert client.post("/api/server/stop").status_code == 200

                events = {item["event"] for item in client.get("/api/logs?limit=200").json()["items"]}
                for expected in ("started", "classify_ok", "archive_created", "mailbox_deleted", "stopped"):
                    assert expected in events
    finally:
        if sup.state == "RUNNING":
            sup.stop("web")
        logger.shutdown()
        httpd.shutdown()
        httpd.server_close()
