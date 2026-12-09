from __future__ import annotations

import pytest
from httpx import ASGITransport, AsyncClient

from mail_server.config import ConfigError, build_config, save_config_atomic
from mail_server.db_log import DbLogger
from mail_server.storage import MailStorage
from mail_server.supervisor import ServerSupervisor
from mail_server.webapp import create_app


def _make_app(tmp_path, webui: dict):
    cfg = build_config(
        {
            "settings": {"storage_root": str(tmp_path / "mail")},
            "mailboxes": [{"login": "alice", "password": "pw", "domain": "example.local"}],
            "webui": webui,
            "database": {"enabled": False, "url": ""},
        }
    )
    cfg_path = tmp_path / "config.json"
    save_config_atomic(cfg_path, cfg)
    storage = MailStorage(cfg.settings.storage_root)
    logger = DbLogger(url="", enabled=False)
    sup = ServerSupervisor(cfg, storage, logger=logger)
    app = create_app(cfg_path, sup, storage, logger)
    return app, logger


@pytest.mark.asyncio
async def test_login_local_admin_and_session_token(tmp_path):
    app, logger = _make_app(tmp_path, {"admin_password": "sekret"})
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            bad = await client.post("/api/auth/login", json={"username": "admin", "password": "wrong"})
            assert bad.status_code == 401

            ok = await client.post("/api/auth/login", json={"username": "admin", "password": "sekret"})
            assert ok.status_code == 200
            body = ok.json()
            assert body["mode"] == "local"
            assert body["token"]

            # Protected endpoint rejects missing/invalid tokens...
            assert (await client.get("/api/mailboxes")).status_code == 401
            assert (
                await client.get("/api/mailboxes", headers={"X-Admin-Token": "forged|a|b|c"})
            ).status_code == 401
            # ...and accepts the session token as well as the legacy admin password.
            assert (
                await client.get("/api/mailboxes", headers={"X-Admin-Token": body["token"]})
            ).status_code == 200
            assert (
                await client.get("/api/mailboxes", headers={"X-Admin-Token": "sekret"})
            ).status_code == 200

            me = await client.get("/api/auth/me", headers={"X-Admin-Token": body["token"]})
            assert me.status_code == 200
            assert me.json()["mode"] == "local"

            health = await client.get("/api/health")
            assert health.json()["auth_mode"] == "local"
            assert health.json()["auth_required"] is True
    finally:
        logger.shutdown()


@pytest.mark.asyncio
async def test_login_uses_admin_login_from_config(tmp_path):
    app, logger = _make_app(tmp_path, {"admin_password": "sekret", "admin_login": "supervisor"})
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            wrong_user = await client.post(
                "/api/auth/login", json={"username": "admin", "password": "sekret"}
            )
            assert wrong_user.status_code == 401

            ok = await client.post(
                "/api/auth/login", json={"username": "SUPERVISOR", "password": "sekret"}
            )
            assert ok.status_code == 200
            body = ok.json()
            assert body["mode"] == "local"
            assert body["username"] == "supervisor"
            assert (
                await client.get("/api/mailboxes", headers={"X-Admin-Token": body["token"]})
            ).status_code == 200
    finally:
        logger.shutdown()


@pytest.mark.asyncio
async def test_auth_disabled_without_password_and_db(tmp_path):
    app, logger = _make_app(tmp_path, {})
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            login = await client.post("/api/auth/login", json={"username": "x", "password": "y"})
            assert login.status_code == 200
            assert login.json()["mode"] == "none"

            assert (await client.get("/api/mailboxes")).status_code == 200
            health = await client.get("/api/health")
            assert health.json()["auth_mode"] == "none"
            assert health.json()["auth_required"] is False
    finally:
        logger.shutdown()


def test_admin_login_config_still_supported():
    cfg = build_config(
        {
            "mailboxes": [{"login": "alice", "password": "pw", "domain": "example.local"}],
            "webui": {"admin_login": "supervisor", "admin_password": "pw2"},
        }
    )
    assert cfg.webui.admin_login == "supervisor"


def test_webui_auth_enabled_config():
    # По умолчанию авторизация включена.
    cfg = build_config(
        {
            "mailboxes": [{"login": "alice", "password": "pw", "domain": "example.local"}],
            "webui": {},
        }
    )
    assert cfg.webui.auth_enabled is True

    cfg_off = build_config(
        {
            "mailboxes": [{"login": "alice", "password": "pw", "domain": "example.local"}],
            "webui": {"auth_enabled": False},
        }
    )
    assert cfg_off.webui.auth_enabled is False

    with pytest.raises(ConfigError):
        build_config({"webui": {"auth_enabled": "yes"}})


@pytest.mark.asyncio
async def test_auth_enabled_false_opens_all_endpoints(tmp_path):
    """webui.auth_enabled = false — вкл/откл авторизации при входе."""
    app, logger = _make_app(tmp_path, {"auth_enabled": False, "admin_password": "sekret"})
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            # Login reports the disabled mode even though a password is set.
            login = await client.post("/api/auth/login", json={"username": "admin", "password": "whatever"})
            assert login.status_code == 200
            assert login.json()["mode"] == "none"
            assert login.json()["auth_disabled"] is True

            # Protected endpoints are open without any token.
            assert (await client.get("/api/mailboxes")).status_code == 200
            me = await client.get("/api/auth/me")
            assert me.status_code == 200
            assert me.json()["auth_enabled"] is False

            health = await client.get("/api/health")
            assert health.json()["auth_mode"] == "none"
            assert health.json()["auth_required"] is False
            assert health.json()["auth_enabled"] is False
    finally:
        logger.shutdown()


@pytest.mark.asyncio
async def test_login_rate_limited_after_8_attempts(tmp_path):
    app, logger = _make_app(tmp_path, {"admin_password": "sekret"})
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            for _ in range(8):
                bad = await client.post("/api/auth/login", json={"username": "admin", "password": "wrong"})
                assert bad.status_code == 401
            # 9th attempt is blocked even with valid credentials (429).
            limited = await client.post("/api/auth/login", json={"username": "admin", "password": "sekret"})
            assert limited.status_code == 429
            # The public status endpoint keeps working while login is limited.
            assert (await client.get("/api/status")).status_code == 200
    finally:
        logger.shutdown()


@pytest.mark.asyncio
async def test_login_local_admin_with_non_ascii_password(tmp_path):
    app, logger = _make_app(tmp_path, {"admin_password": "пароль-секрет"})
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            ok = await client.post("/api/auth/login", json={"username": "admin", "password": "пароль-секрет"})
            assert ok.status_code == 200
            body = ok.json()
            assert body["mode"] == "local"
            # Session token works with the non-ASCII admin password config.
            assert (
                await client.get("/api/mailboxes", headers={"X-Admin-Token": body["token"]})
            ).status_code == 200
            # Wrong non-ASCII password is still rejected.
            bad = await client.post("/api/auth/login", json={"username": "admin", "password": "пароль-неверный"})
            assert bad.status_code == 401
    finally:
        logger.shutdown()
