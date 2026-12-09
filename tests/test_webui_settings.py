from __future__ import annotations

import pytest
from httpx import ASGITransport, AsyncClient

from mail_server.config import build_config, save_config_atomic
from mail_server.db_log import DbLogger
from mail_server.storage import MailStorage
from mail_server.supervisor import ServerSupervisor
from mail_server.webapp import create_app


@pytest.mark.asyncio
async def test_settings_masking_validation_and_reload(tmp_path):
    cfg = build_config(
        {
            "settings": {"storage_root": str(tmp_path / "mail")},
            "mailboxes": [{"login": "alice", "password": "secret", "domain": "example.local"}],
            "webui": {"admin_password": "topsecret"},
            "llm": {"api_key": "sk-secret"},
            "database": {
                "enabled": True,
                "url": f"sqlite:///{tmp_path / 'db.sqlite'}",
            },
        }
    )
    cfg_path = tmp_path / "config.json"
    save_config_atomic(cfg_path, cfg)
    storage = MailStorage(cfg.settings.storage_root)
    logger = DbLogger(url=cfg.database.url, enabled=True, write_interval=0.1)
    sup = ServerSupervisor(cfg, storage, logger=logger)
    app = create_app(cfg_path, sup, storage, logger)
    headers = {"X-Admin-Token": "topsecret"}
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            assert (await client.get("/api/settings")).status_code == 401
            got = (await client.get("/api/settings", headers=headers)).json()
            assert got["webui"]["admin_password"] == "***"
            assert got["webui"]["has_admin_password"] is True
            assert got["llm"]["api_key"] == "***"
            assert got["llm"]["has_api_key"] is True

            bad = await client.put("/api/settings", headers=headers, json={"settings": {"smtp_port": 70000}})
            assert bad.status_code == 400

            # Live change does not trigger requires_restart and preserves '***' secrets
            ok_live = await client.put(
                "/api/settings",
                headers=headers,
                json={
                    "settings": {"pop3_auth_required": False},
                    "webui": {"admin_password": "***"},
                    "llm": {"api_key": "***"},
                },
            )
            assert ok_live.status_code == 200
            assert ok_live.json()["settings"]["pop3_auth_required"] is False
            assert ok_live.json()["requires_restart"] == []
            assert sup.config.webui.admin_password == "topsecret"
            assert sup.config.llm.api_key == "sk-secret"

            # Port change triggers requires_restart
            ok_port = await client.put(
                "/api/settings",
                headers=headers,
                json={"settings": {"smtp_port": 9025}},
            )
            assert ok_port.status_code == 200
            assert "settings.smtp_port" in ok_port.json()["requires_restart"]

            reloaded = await client.post("/api/config/reload", headers=headers)
            assert reloaded.status_code == 200
    finally:
        logger.shutdown()


def _make_app(tmp_path):
    """Small app fixture reused by the bind-host validation tests."""
    cfg = build_config(
        {
            "settings": {"storage_root": str(tmp_path / "mail")},
            "mailboxes": [{"login": "alice", "password": "secret", "domain": "example.local"}],
            "webui": {"admin_password": "topsecret"},
            "database": {"enabled": True, "url": f"sqlite:///{tmp_path / 'db.sqlite'}"},
        }
    )
    cfg_path = tmp_path / "config.json"
    save_config_atomic(cfg_path, cfg)
    storage = MailStorage(cfg.settings.storage_root)
    logger = DbLogger(url=cfg.database.url, enabled=True, write_interval=0.1)
    sup = ServerSupervisor(cfg, storage, logger=logger)
    app = create_app(cfg_path, sup, storage, logger)
    return app, sup, logger, {"X-Admin-Token": "topsecret"}


@pytest.mark.asyncio
async def test_settings_reject_malformed_bind_hosts(tmp_path):
    """PUT /api/settings refuses hosts that would crash getaddrinfo."""
    app, _sup, logger, headers = _make_app(tmp_path)
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            bad_smtp = await client.put(
                "/api/settings", headers=headers, json={"settings": {"smtp_host": "0.0.0."}}
            )
            assert bad_smtp.status_code == 400
            assert "settings.smtp_host" in bad_smtp.json()["detail"]

            bad_pop3 = await client.put(
                "/api/settings", headers=headers, json={"settings": {"pop3_host": "192.168..1"}}
            )
            assert bad_pop3.status_code == 400
            assert "settings.pop3_host" in bad_pop3.json()["detail"]

            # The wildcard itself stays valid: nothing is saved after the
            # rejected attempts, but a proper 0.0.0.0 goes through.
            ok = await client.put(
                "/api/settings", headers=headers, json={"settings": {"smtp_host": "0.0.0.0"}}
            )
            assert ok.status_code == 200
    finally:
        logger.shutdown()
