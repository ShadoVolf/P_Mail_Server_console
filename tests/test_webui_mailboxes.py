from __future__ import annotations

import pytest
from httpx import ASGITransport, AsyncClient

from mail_server.config import build_config, save_config_atomic
from mail_server.db_log import DbLogger
from mail_server.storage import MailStorage
from mail_server.supervisor import ServerSupervisor
from mail_server.webapp import create_app


@pytest.mark.asyncio
async def test_mailboxes_crud_validation_messages_and_delete(tmp_path):
    cfg = build_config(
        {
            "settings": {"storage_root": str(tmp_path / "mail")},
            "mailboxes": [{"login": "alice", "password": "pw", "domain": "example.local"}],
            "archive": {"root": str(tmp_path / "archives")},
            "database": {"enabled": False, "url": ""},
        }
    )
    cfg_path = tmp_path / "config.json"
    save_config_atomic(cfg_path, cfg)
    storage = MailStorage(cfg.settings.storage_root)
    logger = DbLogger(url="", enabled=False)
    sup = ServerSupervisor(cfg, storage, logger=logger)
    app = create_app(cfg_path, sup, storage, logger)
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            r_add = await client.post("/api/mailboxes", json={"login": "bob", "password": "", "domain": "example.local"})
            assert r_add.status_code == 201

            assert (await client.post("/api/mailboxes", json={"login": "BOB"})).status_code == 400
            assert (await client.post("/api/mailboxes", json={"login": "a/b"})).status_code == 400
            assert (await client.post("/api/mailboxes", json={"login": ".."})).status_code == 400

            storage.save_message("bob", b"Subject: hi\r\n\r\nbody preview")
            msgs = await client.get("/api/mailboxes/bob/messages")
            assert msgs.status_code == 200
            assert len(msgs.json()["messages"]) == 1
            assert msgs.json()["messages"][0]["subject"] == "hi"

            no_confirm = await client.delete("/api/mailboxes/bob?archive=false")
            assert no_confirm.status_code == 400

            with_archive = await client.delete("/api/mailboxes/bob?archive=true")
            assert with_archive.status_code == 200
            assert len(list((tmp_path / "archives").glob("*.zip"))) == 1

            # Confirm delete without archiving
            assert (await client.post("/api/mailboxes", json={"login": "tempbox"})).status_code == 201
            del_confirm = await client.request(
                "DELETE",
                "/api/mailboxes/tempbox?archive=false",
                json={"confirm": "DELETE"},
            )
            assert del_confirm.status_code == 200
            assert del_confirm.json()["archived"] is False
    finally:
        logger.shutdown()
