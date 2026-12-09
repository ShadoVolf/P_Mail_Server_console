from __future__ import annotations

import socket
import pytest
from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient
from starlette.websockets import WebSocketDisconnect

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

            logs = (await client.get("/api/logs?component=web&search=stopped")).json()
            assert logs["total"] >= 1
    finally:
        if sup.state == "RUNNING":
            sup.stop("web")
        logger.shutdown()


def test_busy_port_rolls_back_and_websocket_logs_stream(tmp_path):
    smtp_port = _free_port()
    pop3_port = _free_port()
    cfg = build_config(
        {
            "settings": {"smtp_port": smtp_port, "pop3_port": pop3_port, "storage_root": str(tmp_path / "mail")},
            "mailboxes": [{"login": "alice", "password": "pw", "domain": "example.local"}],
            "webui": {"admin_password": "ws-secret"},
            "database": {"enabled": True, "url": f"sqlite:///{tmp_path / 'ws.db'}"},
        }
    )
    cfg_path = tmp_path / "config.json"
    save_config_atomic(cfg_path, cfg)
    storage = MailStorage(cfg.settings.storage_root)
    logger = DbLogger(url=cfg.database.url, enabled=True, write_interval=0.1)
    sup = ServerSupervisor(cfg, storage, logger=logger)
    app = create_app(cfg_path, sup, storage, logger)
    headers = {"X-Admin-Token": "ws-secret"}
    try:
        with TestClient(app) as client:
            # Unauthorized WS is closed with 1008
            with pytest.raises(WebSocketDisconnect):
                with client.websocket_connect("/ws/logs"):
                    pass

            # Occupy POP3 port: the server keeps running with SMTP only
            # (partial start) and reports the failure in start_errors
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as blocker:
                blocker.bind(("127.0.0.1", pop3_port))
                blocker.listen(1)
                r_conflict = client.post("/api/server/start", headers=headers)
                assert r_conflict.status_code == 200
                assert sup.state == "RUNNING"
                assert sup.smtp_running is True
                assert sup.pop3_running is False
                assert any("POP3" in item for item in sup.start_errors)
                # both services are stopped together afterwards
                assert client.post("/api/server/stop", headers=headers).status_code == 200
                assert sup.state == "STOPPED"
                assert sup.smtp_running is False and sup.pop3_running is False

            # Authorized WS receives snapshot and real-time events
            with client.websocket_connect("/ws/logs?token=ws-secret") as ws:
                snap = ws.receive_json()
                assert snap["type"] == "snapshot"
                assert client.post("/api/server/start", headers=headers).status_code == 200
                events = []
                for _ in range(5):
                    msg = ws.receive_json()
                    if msg.get("type") == "log":
                        events.append(msg["record"]["event"])
                        if "started" in events:
                            break
                assert "started" in events
                assert client.post("/api/server/stop", headers=headers).status_code == 200
    finally:
        if sup.state == "RUNNING":
            sup.stop("web")
        logger.shutdown()


@pytest.mark.asyncio
async def test_healthcheck_probes_loopback_for_wildcard_hosts(tmp_path):
    """Wildcard and malformed listen hosts are probed via 127.0.0.1.

    Before the fix the healthcheck dialed the configured host itself, so a
    malformed "0.0.0." failed getaddrinfo even while the server was up.
    """
    smtp_port = _free_port()
    pop3_port = _free_port()
    cfg = build_config(
        {
            "settings": {
                "smtp_host": "0.0.0.",
                "smtp_port": smtp_port,
                "pop3_host": "0.0.0.0",
                "pop3_port": pop3_port,
                "storage_root": str(tmp_path / "mail"),
            },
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
            probe = (await client.post("/api/server/healthcheck")).json()
            assert probe["smtp"]["probe"] == "127.0.0.1"
            assert probe["pop3"]["probe"] == "127.0.0.1"
            # Nothing is listening yet: the check must fail honestly.
            assert probe["smtp"]["ok"] is False
            assert probe["pop3"]["ok"] is False

            started = await client.post("/api/server/start")
            assert started.status_code == 200

            # The servers bound the wildcard: status shows 0.0.0.0 and the
            # probes over the loopback now succeed.
            st = (await client.get("/api/status")).json()
            assert st["smtp"]["host"] == "0.0.0.0"
            assert st["pop3"]["host"] == "0.0.0.0"

            probe2 = (await client.post("/api/server/healthcheck")).json()
            assert probe2["smtp"]["ok"] is True
            assert probe2["smtp"]["probe"] == "127.0.0.1"
            assert probe2["pop3"]["ok"] is True
    finally:
        if sup.state == "RUNNING":
            sup.stop("web")
        logger.shutdown()


@pytest.mark.asyncio
async def test_healthcheck_validates_protocol_greeting(tmp_path):
    """The healthcheck must read the banner and flag wrong-protocol ports.

    Regression for the production incident: the mail client's SMTP setting
    pointed at the POP3 port, so "sending a test letter" reported
    "+OK POP3 server ready" coming from the SMTP server. The probe now
    reads the greeting and fails with an explicit mismatch message.
    """
    smtp_port = _free_port()
    pop3_port = _free_port()
    imap_port = _free_port()
    cfg = build_config(
        {
            "settings": {
                "smtp_port": smtp_port,
                "pop3_port": pop3_port,
                "imap_port": imap_port,
                "storage_root": str(tmp_path / "mail"),
            },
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
            started = await client.post("/api/server/start")
            assert started.status_code == 200

            # All three services answer with their own protocol greeting.
            probe = (await client.post("/api/server/healthcheck")).json()
            assert probe["smtp"]["ok"] is True
            assert probe["pop3"]["ok"] is True
            assert probe["imap"]["ok"] is True

            # SMTP pointed at the POP3 port: TCP succeeds but the banner
            # is POP3, so the check must fail with a precise message.
            probe = (
                await client.post(
                    "/api/server/healthcheck",
                    json={"smtp_port": pop3_port},
                )
            ).json()
            assert probe["smtp"]["ok"] is False
            assert "не SMTP" in probe["smtp"]["detail"]
            assert "+OK" in probe["smtp"]["detail"]

            # POP3 pointed at the IMAP port: same idea, opposite direction.
            probe = (
                await client.post(
                    "/api/server/healthcheck",
                    json={"pop3_port": imap_port},
                )
            ).json()
            assert probe["pop3"]["ok"] is False
            assert "не POP3" in probe["pop3"]["detail"]

            # A closed port still reports a connection failure honestly.
            probe = (
                await client.post(
                    "/api/server/healthcheck",
                    json={"imap_port": _free_port()},
                )
            ).json()
            assert probe["imap"]["ok"] is False
    finally:
        if sup.state == "RUNNING":
            sup.stop("web")
        logger.shutdown()
