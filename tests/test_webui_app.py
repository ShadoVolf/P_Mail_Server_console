from __future__ import annotations

import pytest
from httpx import ASGITransport, AsyncClient

from mail_server.config import ConfigError, build_config
from mail_server.db_log import DbLogger
from mail_server.storage import MailStorage
from mail_server.supervisor import ServerSupervisor
from mail_server.webapp import create_app


def test_legacy_config_without_new_sections_loads_defaults():
    cfg = build_config({"mailboxes": [{"login": "alice", "password": "pw", "domain": "example.local"}]})
    assert cfg.webui.enabled is True
    assert cfg.webui.port == 8080
    assert cfg.llm.enabled is False
    assert cfg.archive.retention_days == 90


def test_invalid_webui_port_raises_config_error():
    with pytest.raises(ConfigError):
        build_config(
            {
                "mailboxes": [{"login": "alice", "password": "", "domain": "example.local"}],
                "webui": {"port": 70000},
            }
        )


@pytest.mark.asyncio
async def test_health_and_static_index(tmp_path):
    cfg = build_config(
        {
            "settings": {"storage_root": str(tmp_path / "mail")},
            "mailboxes": [{"login": "alice", "password": "pw", "domain": "example.local"}],
            "database": {"enabled": False, "url": ""},
        }
    )
    cfg_path = tmp_path / "config.json"
    cfg_path.write_text('{"mailboxes":[{"login":"alice","password":"pw","domain":"example.local"}]}')
    storage = MailStorage(cfg.settings.storage_root)
    logger = DbLogger(url="", enabled=False)
    sup = ServerSupervisor(cfg, storage, logger=logger)
    app = create_app(cfg_path, sup, storage, logger)
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            r = await client.get("/api/health")
            assert r.status_code == 200
            assert r.json()["status"] == "ok"
            idx = await client.get("/static/index.html")
            assert idx.status_code == 200
            assert "text/html" in idx.headers["content-type"]
    finally:
        logger.shutdown()
