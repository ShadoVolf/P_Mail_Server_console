from __future__ import annotations

import pytest
from httpx import ASGITransport, AsyncClient

from mail_server.auth import make_session_token, verify_session_token
from mail_server.config import build_config, save_config_atomic
from mail_server.db_log import DbLogger
from mail_server.db_users import MAILBOXES_TABLE, sync_mailboxes_from_db
from sqlalchemy import inspect as sa_inspect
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
    # Import from `пользователи` runs only on request and adds missing rows;
    # a second call is a no-op (all rows already exist).
    first = db.import_from_users()
    assert len(first["added"]) == 2
    assert first["total_users"] == 2
    assert first["skipped_existing"] == 0
    second = db.import_from_users()
    assert second["added"] == []
    assert second["skipped_existing"] == 2

    boxes, skipped = db.fetch_mailboxes()
    assert skipped == 0
    by_login = {b["login"]: b for b in boxes}
    assert set(by_login) == {"petrov", "ivanov"}
    assert all(b["domain"] == "corp.local" for b in boxes)
    assert by_login["petrov"]["password"] == "pw1"
    assert by_login["ivanov"]["password"] == ""
    # Новые поля таблицы читаются и по умолчанию пусты.
    assert all(b["func"] == "" for b in boxes)
    assert all(b["description"] == "" for b in boxes)

    # Web-created mailboxes go into the same dedicated table — together
    # with their функция / описание.
    assert db.upsert_mailbox("newbox", "secret", "example.local", "приём отчётов", "робот-ящик") is True
    assert db.upsert_mailbox("newbox", "secret", "example.local") is False

    rows = db.fetch_table_rows()
    assert len(rows) == 3
    sources = {r["login"]: r["source"] for r in rows}
    assert sources["newbox"] == "web"
    assert sources["petrov"] == "import"
    assert all(r["enabled"] for r in rows)
    by_login_rows = {r["login"]: r for r in rows}
    assert by_login_rows["newbox"]["func"] == "приём отчётов"
    assert by_login_rows["newbox"]["description"] == "робот-ящик"
    # Repeated upsert with new func/description updates the existing row.
    assert db.upsert_mailbox("newbox", "secret", "example.local", "", "новое описание") is False
    rows_after = {r["login"]: r for r in db.fetch_table_rows()}
    assert rows_after["newbox"]["description"] == "новое описание"


def test_sync_never_seeds_from_users_but_import_does(tmp_path, monkeypatch):
    """Экспорт ящиков из «пользователи» — только по запросу.

    sync_mailboxes_from_db читает только mail_server_mailboxes и не
    заполняет её из «пользователи» автоматически; заполнение выполняет
    UsersDb.import_from_users по явному запросу. UsersDb подменяется на
    sqlite-экземпляр, чтобы обойти mysql-ограничение синхронизации.
    """
    import mail_server.db_users as dbu
    from mail_server.db_users import (
        UsersDb,
        mailboxes_metadata,
        metadata as users_metadata,
        users_table,
    )

    url = f"sqlite:///{tmp_path}/sync.db"
    db = UsersDb(url)
    engine = db._get_engine()
    users_metadata.create_all(engine)
    mailboxes_metadata.create_all(engine)
    with engine.begin() as conn:
        conn.execute(
            users_table.insert().values(
                Name="petrov", Email_pass="pw1", morion_email="petrov@corp.local", Role=1
            )
        )

    monkeypatch.setattr(dbu, "UsersDb", lambda _url, _timeout: db)
    cfg = build_config(
        {
            "mailboxes": [{"login": "alice", "password": "pw", "domain": "example.local"}],
            "database": {"enabled": True, "url": url},
        }
    )

    # Sync reads only the (empty) dedicated table: no auto-seeding.
    new_cfg, report = dbu.sync_mailboxes_from_db("mysql://fake", cfg)
    assert report["connected"] is True
    assert report["total_remote"] == 0
    assert report["added"] == []
    assert new_cfg is None
    assert "seeded_from_users" not in report

    # On-request import fills the table from `пользователи`.
    imported = db.import_from_users()
    assert [item["login"] for item in imported["added"]] == ["petrov"]

    # Now sync creates the imported mailbox locally.
    new_cfg, report = dbu.sync_mailboxes_from_db("mysql://fake", cfg)
    assert [item["login"] for item in report["added"]] == ["petrov"]
    assert new_cfg is not None
    assert [b.login for b in new_cfg.mailboxes] == ["alice", "petrov"]


def test_ensure_mailboxes_table_migrates_old_columns(tmp_path):
    """Старая таблица без func/description мигрируется автоматически."""
    from mail_server.db_users import (
        MAILBOXES_TABLE as TABLE,
        UsersDb,
        metadata as users_metadata,
    )

    url = f"sqlite:///{tmp_path}/old.db"
    db = UsersDb(url)
    engine = db._get_engine()
    users_metadata.create_all(engine)
    # Old-shape table (before func / description existed).
    with engine.begin() as conn:
        conn.exec_driver_sql(
            f"CREATE TABLE {TABLE} (id INTEGER PRIMARY KEY, login VARCHAR(64) UNIQUE, "
            "domain VARCHAR(100) NOT NULL DEFAULT 'example.local', password VARCHAR(64), "
            "email VARCHAR(150), enabled INTEGER DEFAULT 1, created_at DATETIME, "
            "source VARCHAR(16) DEFAULT 'web')"
        )

    assert db.ensure_mailboxes_table() is True
    with engine.connect() as conn:
        columns = {c["name"] for c in sa_inspect(conn).get_columns(TABLE)}
    assert {"func", "description"} <= columns
    # The migrated table is fully usable.
    assert db.upsert_mailbox("migrated", "pw", "example.local", "функция", "описание") is True
    rows = db.fetch_table_rows()
    assert rows[0]["func"] == "функция"
    assert rows[0]["description"] == "описание"
    assert db.check_connection() is True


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

            # Importing from `пользователи` also requires a DB connection.
            import_no_db = await client.post("/api/mailboxes/import-users")
            assert import_no_db.status_code == 503
    finally:
        logger.shutdown()
