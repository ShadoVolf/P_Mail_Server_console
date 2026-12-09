from __future__ import annotations

import json
import os
import time
import zipfile
import pytest
from httpx import ASGITransport, AsyncClient

from mail_server import archiver
from mail_server.config import build_config, save_config_atomic
from mail_server.db_log import DbLogger
from mail_server.storage import MailStorage
from mail_server.supervisor import ServerSupervisor
from mail_server.webapp import create_app


@pytest.mark.asyncio
async def test_archives_create_manifest_download_retention_and_delete_source(tmp_path):
    arch_dir = tmp_path / "archives"
    cfg = build_config(
        {
            "settings": {"storage_root": str(tmp_path / "mail")},
            "mailboxes": [{"login": "alice", "password": "pw", "domain": "example.local"}],
            "archive": {"root": str(arch_dir), "retention_days": 7},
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
            with zipfile.ZipFile(zip_path, "r") as zf:
                assert "manifest.json" in zf.namelist()
                manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
                assert manifest["letters"] == 1
                assert manifest["items"][0]["subject"] == "test"

            dl = await client.get(f"/api/archives/{created['name']}")
            assert dl.status_code == 200
            assert dl.content == zip_path.read_bytes()

            bad = await client.get("/api/archives/..%2Fx.zip")
            assert bad.status_code == 404

            # Retention cleanup deletes archives older than retention_days
            old_ts = time.time() - (10 * 86400)
            os.utime(zip_path, (old_ts, old_ts))
            removed = archiver.cleanup_retention(arch_dir, 7)
            assert removed == 1
            assert not zip_path.exists()
    finally:
        logger.shutdown()
