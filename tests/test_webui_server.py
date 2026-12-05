from __future__ import annotations

import socket
import pytest
from httpx import ASGITransport, AsyncClient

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
async def test_server_start_stop_and_conflict(tmp_path):
    smtp_port = _free_port()
    pop3_port = _free_port()
    cfg = build_config(
        {
            "settings": {"smtp_port": smtp_port, "pop3_port": pop3_port, "storage_root": str(tmp_path / "mail")},
            "mailboxes": [{"login": "alice", "password": "pw", "domain": "example.local"}],
            "database": {"enabled": True, "url": f"sqlite:///{tmp_path / 'test.db'}"},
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
            st = (await client.get("/api/status")).json()
            assert st["smtp"]["running"] is False

            r_start = await client.post("/api/server/start")
            assert r_start.status_code == 200
            assert r_start.json()["smtp"]["running"] is True

            r_dup = await client.post("/api/server/start")
            assert r_dup.status_code == 409

            r_stop = await client.post("/api/server/stop")
            assert r_stop.status_code == 200
            assert r_stop.json()["smtp"]["running"] is False

            logs = (await client.get("/api/logs")).json()
            assert logs["total"] >= 2
    finally:
        if sup.state == "RUNNING":
            sup.stop("web")
        logger.shutdown()
