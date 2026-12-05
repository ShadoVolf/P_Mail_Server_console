from __future__ import annotations

import zipfile
import pytest
from httpx import ASGITransport, AsyncClient

from mail_server.config import build_config, save_config_atomic
from mail_server.db_log import DbLogger
from mail_server.storage import MailStorage
from mail_server.supervisor import ServerSupervisor
from mail_server.webapp import create_app


@pytest.mark.asyncio
async def test_archives_create_download_delete_source(tmp_path):
    arch_dir = tmp_path / "archives"
    cfg = build_config(
        {
            "settings": {"storage_root": str(tmp_path / "mail")},
            "mailboxes": [{"login": "alice", "password": "pw", "domain": "example.local"}],
            "archive": {"root": str(arch_dir), "retention_days": 30},
            "database": {"enabled": False, "url": ""},
        }
    )
    cfg_path = tmp_path / "config.json"
    save_config_atomic(cfg_path, cfg)
    storage = MailStorage(cfg.settings.storage_root)
    storage.save_message("alice", b"From: a@b\r\nSubject: test\r\n\r\nhello")
    logger = DbLogger(url="", enabled=False)
    sup = ServerSupervisor(cfg, storage, logger=logger)
    app = create_app(cfg_path, sup, storage, logger)
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            created = (await client.post("/api/archives", json={"mailbox": "alice", "delete_source": True})).json()
            assert created["letters"] == 1
            assert storage.list_messages("alice") == []

            zip_path = arch_dir / created["name"]
            assert zipfile.is_zipfile(zip_path)

            dl = await client.get(f"/api/archives/{created['name']}")
            assert dl.status_code == 200
            assert dl.content == zip_path.read_bytes()

            bad = await client.get("/api/archives/..%2Fx.zip")
            assert bad.status_code == 404

            deleted = await client.delete(f"/api/archives/{created['name']}")
            assert deleted.status_code == 200
    finally:
        logger.shutdown()
