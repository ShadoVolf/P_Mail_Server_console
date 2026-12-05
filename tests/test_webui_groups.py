from __future__ import annotations

from datetime import datetime, timezone
import pytest
from httpx import ASGITransport, AsyncClient

from mail_server.config import build_config, save_config_atomic
from mail_server.db_log import DbLogger, mail_llm_class
from mail_server.llm import normalize_signature
from mail_server.storage import MailStorage
from mail_server.supervisor import ServerSupervisor
from mail_server.webapp import create_app


@pytest.mark.asyncio
async def test_llm_groups_and_severity_filter(tmp_path):
    cfg = build_config(
        {
            "settings": {"storage_root": str(tmp_path / "mail")},
            "mailboxes": [{"login": "alice", "password": "pw", "domain": "example.local"}],
            "database": {"enabled": True, "url": f"sqlite:///{tmp_path / 'llm.db'}"},
        }
    )
    cfg_path = tmp_path / "config.json"
    save_config_atomic(cfg_path, cfg)
    storage = MailStorage(cfg.settings.storage_root)
    logger = DbLogger(url=cfg.database.url, enabled=True, write_interval=0.1)
    sup = ServerSupervisor(cfg, storage, logger=logger)
    app = create_app(cfg_path, sup, storage, logger)
    try:
        sig_a = normalize_signature("Ошибка 123 в /var/log/x: таймаут 30 с")
        sig_b = normalize_signature("Ошибка 456 в /var/log/y: таймаут 20 с")
        assert sig_a == sig_b

        with logger.engine.begin() as conn:
            conn.execute(
                mail_llm_class.insert(),
                [
                    {
                        "ts": datetime.now(timezone.utc).replace(tzinfo=None),
                        "uid": "10",
                        "mailbox": "alice",
                        "category": "error",
                        "severity": 4,
                        "signature": sig_a,
                        "summary": "err 1",
                        "model": "mock",
                    },
                    {
                        "ts": datetime.now(timezone.utc).replace(tzinfo=None),
                        "uid": "11",
                        "mailbox": "alice",
                        "category": "error",
                        "severity": 5,
                        "signature": sig_b,
                        "summary": "err 2",
                        "model": "mock",
                    },
                    {
                        "ts": datetime.now(timezone.utc).replace(tzinfo=None),
                        "uid": "12",
                        "mailbox": "alice",
                        "category": "report",
                        "severity": 1,
                        "signature": "daily report ok",
                        "summary": "ok",
                        "model": "mock",
                    },
                ],
            )

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            groups = (await client.get("/api/llm/groups?category=error")).json()["groups"]
            assert len(groups) == 1
            assert groups[0]["count"] == 2
            assert groups[0]["max_severity"] == 5

            important = (await client.get("/api/llm/messages?severity_min=4")).json()["messages"]
            assert len(important) == 2
    finally:
        logger.shutdown()
