from __future__ import annotations

import socket
import pytest
from httpx import ASGITransport, AsyncClient

from mail_server import clients
from mail_server.config import build_config, save_config_atomic
from mail_server.db_log import DbLogger
from mail_server.storage import MailStorage
from mail_server.supervisor import ServerSupervisor
from mail_server.webapp import create_app


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@pytest.mark.asyncio
async def test_webui_end_to_end_flow(tmp_path):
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
        }
    )
    cfg_path = tmp_path / "config.json"
    save_config_atomic(cfg_path, cfg)
    storage = MailStorage(cfg.settings.storage_root)
    logger = DbLogger(url=cfg.database.url, enabled=True, write_interval=0.1)
    sup = ServerSupervisor(cfg, storage, logger=logger)
    app = create_app(cfg_path, sup, storage, logger)
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            assert (await client.get("/api/health")).json()["status"] == "ok"
            assert (await client.post("/api/server/start")).status_code == 200
            assert (await client.post("/api/mailboxes", json={"login": "carol", "password": "", "domain": "example.local"})).status_code == 201

            refused = clients.send_message(
                "127.0.0.1",
                smtp_port,
                "ops@example.local",
                "carol@example.local",
                "E2E Alert",
                "Test body",
            )
            assert refused == {}

            boxes = (await client.get("/api/mailboxes")).json()["mailboxes"]
            carol = next(b for b in boxes if b["login"] == "carol")
            assert carol["letters"] == 1

            arch = (await client.post("/api/archives", json={"mailbox": "carol"})).json()
            dl = await client.get(f"/api/archives/{arch['name']}")
            assert dl.status_code == 200
            assert dl.content == (tmp_path / "archives" / arch["name"]).read_bytes()

            assert (await client.delete("/api/mailboxes/carol?archive=true")).status_code == 200
            assert (await client.post("/api/server/stop")).status_code == 200
    finally:
        if sup.state == "RUNNING":
            sup.stop("web")
        logger.shutdown()
