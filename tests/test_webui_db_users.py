from __future__ import annotations

import pytest
from httpx import ASGITransport, AsyncClient

from mail_server.auth import make_session_token, verify_session_token
from mail_server.config import build_config, save_config_atomic
from mail_server.db_log import DbLogger
from mail_server.db_users import MAILBOXES_TABLE, sync_mailboxes_from_db
from mail_server.storage import MailStorage
from mail_server.supervisor import ServerSupervisor
from mail_server.webapp import create_app


def test_session_token_roundtrip():
    token = make_session_token("ivanov", "администратор", "secret-1", ttl=3600)
    assert verify_session_token(token, "secret-1") == {"username": "ivanov", "role": "администратор"}
    assert verify_session_token(token, "secret-2") is None
    expired = make_session_token("ivanov", "администратор", "secret-1", ttl=-10)
    assert verify_session_token(expired, "secret-1") is None
    assert verify_session_token("garbage", "secret-1") is None


def test_sync_without_connection_keeps_local_config():
    cfg = build_config(
        {
            "mailboxes": [{"login": "alice", "password": "pw", "domain": "example.local"}],
            "database": {"enabled": False, "url": ""},
        }
    )
    new_cfg, report = sync_mailboxes_from_db("", cfg)
    assert new_cfg is None
    assert report["connected"] is False
    assert report["added"] == []

    # Non-mysql URLs (sqlite in tests) degrade to local mode as well.
    cfg2 = build_config(
        {
            "mailboxes": [{"login": "alice", "password": "pw", "domain": "example.local"}],
            "database": {"enabled": True, "url": "sqlite://"},
        }
    )
    new_cfg2, report2 = sync_mailboxes_from_db("sqlite://", cfg2)
    assert new_cfg2 is None
    assert report2["connected"] is False
    assert report2["source_table"] == MAILBOXES_TABLE


def test_auth_role_rules(tmp_path):
    from mail_server.db_users import (
        UsersDb,
        metadata as users_metadata,
        roles_data_table,
        roles_id_table,
        users_table,
    )

    db = UsersDb(f"sqlite:///{tmp_path}/auth.db")
    engine = db._get_engine()
    users_metadata.create_all(engine)
    with engine.begin() as conn:
        conn.execute(roles_id_table.insert().values(ID=1, Name="Администратор"))
        conn.execute(roles_id_table.insert().values(ID=2, Name="Оператор"))
        conn.execute(roles_data_table.insert().values(Role_ID=2, Name="P_Mail_Server", Status=1))
        conn.execute(roles_data_table.insert().values(Role_ID=3, Name="P_Mail_Server", Status=0))
        conn.execute(users_table.insert().values(Name="adminuser", Password="pw", Role=1))
        conn.execute(users_table.insert().values(Name="opuser", Password="pw", Role=2))
        conn.execute(users_table.insert().values(Name="offuser", Password="pw", Role=3))
        conn.execute(users_table.insert().values(Name="norole", Password="pw"))

    admin = db.authenticate("adminuser", "pw")
    assert admin is not None
    assert admin["role"] == "Администратор"

    # Role without admin name but with P_Mail_Server / Status = 1 row.
    operator = db.authenticate("opuser", "pw")
    assert operator is not None
    assert operator["role"] == "Оператор"

    # Same permission name but Status = 0 -> denied, no role -> denied.
    assert db.authenticate("offuser", "pw") is None
    assert db.authenticate("norole", "pw") is None
    assert db.authenticate("adminuser", "bad") is None


def test_mailboxes_table_roundtrip(tmp_path):
    from mail_server.db_users import (
        UsersDb,
        mailboxes_metadata,
        mailboxes_table,
        metadata as users_metadata,
        users_table,
    )

    url = f"sqlite:///{tmp_path}/users.db"
    db = UsersDb(url)
    engine = db._get_engine()
    users_metadata.create_all(engine)
    mailboxes_metadata.create_all(engine)
    with engine.begin() as conn:
        conn.execute(
            users_table.insert().values(
                Name="petrov", Password="x", Email_pass="pw1",
                morion_email="petrov@corp.local", Role=1,
            )
        )
        conn.execute(
            users_table.insert().values(Name="Иванов", morion_email="ivanov@corp.local")
        )

    assert db.check_connection() is True
    # First seed fills the dedicated table from `пользователи`, second is a no-op.
    assert db.seed_from_users_if_empty() == 2
    assert db.seed_from_users_if_empty() == 0

    boxes, skipped = db.fetch_mailboxes()
    assert skipped == 0
    by_login = {b["login"]: b for b in boxes}
    assert set(by_login) == {"petrov", "ivanov"}
    assert all(b["domain"] == "corp.local" for b in boxes)
    assert by_login["petrov"]["password"] == "pw1"
    assert by_login["ivanov"]["password"] == ""

    # Web-created mailboxes go into the same dedicated table.
    assert db.upsert_mailbox("newbox", "secret", "example.local") is True
    assert db.upsert_mailbox("newbox", "secret", "example.local") is False

    rows = db.fetch_table_rows()
    assert len(rows) == 3
    sources = {r["login"]: r["source"] for r in rows}
    assert sources["newbox"] == "web"
    assert sources["petrov"] == "import"
    assert all(r["enabled"] for r in rows)


@pytest.mark.asyncio
async def test_sync_endpoint_reports_no_connection(tmp_path):
    cfg = build_config(
        {
            "settings": {"storage_root": str(tmp_path / "mail")},
            "mailboxes": [{"login": "alice", "password": "pw", "domain": "example.local"}],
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
            res = await client.post("/api/mailboxes/sync")
            assert res.status_code == 200
            body = res.json()
            assert body["connected"] is False
            assert body["source_table"] == MAILBOXES_TABLE
            assert body["mailboxes_total"] == 1

            # Viewing the source table requires a DB connection.
            unavailable = await client.get("/api/mailboxes/db-table")
            assert unavailable.status_code == 503
    finally:
        logger.shutdown()
