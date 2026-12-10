"""Tests for the RoketBot alert client (mail_server.alerts) and its wiring:

- alert section of config.json: parsing, validation, masking;
- AlertClient: level filtering, dedup, rate limit, loop protection,
  LLM notifications, delivery with retries;
- DbLogger listener integration (own warnings/errors of the server);
- web console endpoints /api/alert/test and /api/alert/stats plus live
  reload of the alert settings via PUT /api/settings.
"""

from __future__ import annotations

import time

import httpx
import pytest
from httpx import ASGITransport, AsyncClient

from mail_server.alerts import AlertClient
from mail_server.config import AlertSettings, build_config, mask_config, save_config_atomic
from mail_server.db_log import DbLogger
from mail_server.storage import MailStorage
from mail_server.supervisor import ServerSupervisor
from mail_server.webapp import create_app


# ----------------------------------------------------------------- config


def test_alert_defaults():
    # The alert section is optional: everything falls back to defaults
    # and the client stays disabled until explicitly enabled.
    cfg = build_config({"mailboxes": [{"login": "alice", "password": ""}]})
    assert cfg.alert == AlertSettings()
    assert cfg.alert.enabled is False
    assert cfg.alert.url == "http://127.0.0.1:8085/alert"
    assert cfg.alert.min_level == "warning"
    assert cfg.alert.llm_categories == ("error", "warning")
    assert cfg.alert.source == "P Mail Server"


def test_alert_custom_section_and_masking():
    cfg = build_config(
        {
            "mailboxes": [{"login": "alice", "password": ""}],
            "alert": {
                "enabled": True,
                "url": "http://bot.local:8085/alert",
                "token": "s3cret",
                "source": "MES1",
                "min_level": "error",
                "llm_categories": ["warning", "error"],
                "llm_min_severity": 3,
                "retries": 0,
            },
        }
    )
    masked = mask_config(cfg)["alert"]
    assert masked["token"] == "***"
    assert masked["has_token"] is True
    assert masked["url"] == "http://bot.local:8085/alert"
    assert masked["llm_categories"] == ["warning", "error"]


def test_alert_empty_token_is_reported_without_mask():
    cfg = build_config({"mailboxes": [], "alert": {"enabled": True}})
    masked = mask_config(cfg)["alert"]
    assert masked["token"] == ""
    assert masked["has_token"] is False


@pytest.mark.parametrize(
    "patch",
    [
        {"url": "ftp://bot.local/alert"},
        {"url": "not-a-url"},
        {"min_level": "critical"},
        {"min_level": "ВНИМАНИЕ"},
        {"llm_categories": "error"},
        {"llm_categories": ["junk"]},
        {"llm_min_severity": 6},
        {"timeout_seconds": 0},
        {"retries": -1},
        {"rate_limit_per_minute": 0},
        {"enabled": "yes"},
        {"token": 123},
    ],
)
def test_alert_invalid_values_rejected(patch):
    with pytest.raises(Exception) as excinfo:
        build_config({"mailboxes": [], "alert": patch})
    assert "alert." in str(excinfo.value)


def test_alert_valid_persisted_roundtrip(tmp_path):
    cfg = build_config(
        {
            "mailboxes": [{"login": "alice", "password": ""}],
            "alert": {"enabled": True, "dedup_seconds": 0},
        }
    )
    path = tmp_path / "config.json"
    save_config_atomic(path, cfg)
    reloaded = build_config(__import__("json").loads(path.read_text(encoding="utf-8")))
    assert reloaded.alert.enabled is True
    assert reloaded.alert.dedup_seconds == 0


# ------------------------------------------------------------ AlertClient


def _client(**overrides) -> AlertClient:
    settings = {"enabled": True, "dedup_seconds": 300}
    settings.update(overrides)
    client = AlertClient(AlertSettings(**settings))
    # Unit tests inspect the internal queue, so the background sender must
    # not start and drain it; delivery is tested separately (_deliver /
    # end-to-end test below).
    client._ensure_thread = lambda: None  # type: ignore[method-assign]
    return client


def test_send_disabled_is_noop():
    client = AlertClient(AlertSettings(enabled=False))
    assert client.send("error", "boom") is False
    assert client._queue.qsize() == 0


def test_send_normalizes_level_and_truncates_text():
    client = _client()
    assert client.send("CRITICAL", "x" * 5000) is True
    level, source, body = client._queue.get_nowait()
    assert level == "critical"
    assert len(body) < 5000 and body.endswith("(текст обрезан)")
    assert source == "P Mail Server"


def test_send_empty_text_ignored():
    client = _client()
    assert client.send("error", "   ") is False


def test_handle_log_event_forwards_warnings_and_errors():
    client = _client()
    client.handle_log_event({"level": "ERROR", "component": "smtp", "event": "bind_failed", "details": "port busy"})
    client.handle_log_event({"level": "WARN", "component": "db", "event": "degraded", "details": "no engine"})
    assert client._queue.qsize() == 2
    level, _source, body = client._queue.get_nowait()
    assert level == "error" and body == "port busy"
    level, _source, body = client._queue.get_nowait()
    assert level == "warning" and body == "no engine"


def test_handle_log_event_respects_min_level():
    client = _client(min_level="error")
    client.handle_log_event({"level": "INFO", "component": "web", "event": "login", "details": "ok"})
    client.handle_log_event({"level": "WARN", "component": "web", "event": "slow", "details": "2s"})
    client.handle_log_event({"level": "ERROR", "component": "smtp", "event": "down", "details": "x"})
    assert client._queue.qsize() == 1
    assert client._queue.get_nowait()[2] == "x"


def test_handle_log_event_skips_own_component_no_loop():
    # Failures of the alert client itself are logged with component
    # "alerts"; forwarding them back would produce an infinite loop when
    # the bot is down.
    client = _client()
    client.handle_log_event({"level": "ERROR", "component": "alerts", "event": "send failed", "details": "timeout"})
    assert client._queue.qsize() == 0


def test_handle_log_event_skips_llm_classify_ok():
    # notify_llm sends the rich version; the INFO echo must not duplicate it.
    client = _client(min_level="info")
    client.handle_log_event({"level": "INFO", "component": "llm", "event": "classify_ok", "details": "uid=1 category=error"})
    assert client._queue.qsize() == 0


def test_handle_log_event_dedupes_supervisor_double_logging():
    # The supervisor logs the same failure twice: a structured event and a
    # console echo ("serve: <text>" -> component serve, event = text,
    # details = full line). After stripping the "component: " prefix both
    # carry the same text and dedup collapses them into one alert.
    client = _client()
    client.handle_log_event({"level": "ERROR", "component": "serve", "event": "smtp_start_failed", "details": "SMTP server did not start: Errno 10048"})
    client.handle_log_event({"level": "ERROR", "component": "serve", "event": "SMTP server did not start: Errno 10048", "details": "serve: SMTP server did not start: Errno 10048"})
    assert client._queue.qsize() == 1
    assert client.suppressed == 1


def test_dedup_expires_after_window():
    client = _client(dedup_seconds=1)
    client.handle_log_event({"level": "WARN", "component": "db", "event": "e", "details": "same"})
    client.handle_log_event({"level": "WARN", "component": "db", "event": "e", "details": "same"})
    assert client._queue.qsize() == 1
    # emulate the window expiry instead of sleeping
    key = next(iter(client._dedup))
    client._dedup[key] = time.monotonic() - 2.0
    client.handle_log_event({"level": "WARN", "component": "db", "event": "e", "details": "same"})
    assert client._queue.qsize() == 2


def test_rate_limit_drops_excess():
    client = _client(rate_limit_per_minute=3)
    for i in range(5):
        assert client.handle_log_event({"level": "ERROR", "component": "smtp", "event": f"e{i}", "details": f"unique {i}"}) is None
    assert client._queue.qsize() == 3
    assert client.dropped == 2


def test_notify_llm_sends_error_and_warning_categories():
    client = _client()
    client.notify_llm(7, "errors", {"category": "error", "severity": 4, "summary": "SMTP недоступен", "signature": "smtp down {NUM}", "model": "gemma"})
    client.notify_llm(8, "warnings", {"category": "warning", "severity": 2, "summary": "Плохой Subject", "signature": "bad subject {NUM}", "model": "gemma"})
    client.notify_llm(9, "log", {"category": "report", "severity": 0, "summary": "Отчёт", "signature": "r", "model": "gemma"})
    client.notify_llm(10, "junkbox", {"category": "junk", "severity": 0, "summary": "Спам", "signature": "j", "model": "gemma"})
    assert client._queue.qsize() == 2
    level, source, body = client._queue.get_nowait()
    assert level == "error" and source == "P Mail Server"
    assert "SMTP недоступен" in body and "4/5" in body and "uid=7" in body and "ящик=errors" in body
    level, _source, body = client._queue.get_nowait()
    assert level == "warning" and "Плохой Subject" in body


def test_notify_llm_respects_filters():
    client = _client(llm_categories=("error",), llm_min_severity=3)
    client.notify_llm(1, "m", {"category": "warning", "severity": 5, "summary": "w", "signature": "s"})
    client.notify_llm(2, "m", {"category": "error", "severity": 2, "summary": "low", "signature": "s"})
    client.notify_llm(3, "m", {"category": "error", "severity": 3, "summary": "high", "signature": "s"})
    assert client._queue.qsize() == 1
    assert client._queue.get_nowait()[2].startswith("high")


def test_notify_llm_tolerates_bad_severity():
    client = _client()
    client.notify_llm(1, "m", {"category": "error", "severity": "не число", "summary": "s", "signature": "x"})
    assert client._queue.qsize() == 1


def _patch_post(client: AlertClient, calls: list):
    def fake_post(level, source, body):
        calls.append((level, source, body))
        return {"ok": True}

    client._post = fake_post  # type: ignore[method-assign]


def test_deliver_success_and_counters():
    client = _client(retries=2)
    calls: list = []
    _patch_post(client, calls)
    client._deliver(("error", "P Mail Server", "boom"))
    assert calls == [("error", "P Mail Server", "boom")]
    assert client.sent == 1 and client.failed == 0


def test_deliver_retries_then_fails(capsys):
    client = _client(retries=1)
    attempts: list = []

    def flaky(level, source, body):
        attempts.append(1)
        raise RuntimeError("connection refused")

    client._post = flaky  # type: ignore[method-assign]
    client._deliver(("warning", "P Mail Server", "db down"))
    assert len(attempts) == 2  # 1 initial + 1 retry
    assert client.failed == 1
    err = capsys.readouterr().out
    assert "alerts:" in err and "db down" in err


def test_end_to_end_send_with_background_thread():
    client = AlertClient(AlertSettings(enabled=True, dedup_seconds=300, retries=0))
    calls: list = []
    _patch_post(client, calls)
    try:
        assert client.send("error", "end-to-end") is True
        deadline = time.monotonic() + 5.0
        while client.sent == 0 and time.monotonic() < deadline:
            time.sleep(0.05)
        assert calls == [("error", "P Mail Server", "end-to-end")]
        assert client.stats()["sent"] == 1
    finally:
        client.stop()


def test_send_test_direct_post():
    client = _client()
    calls: list = []
    _patch_post(client, calls)
    result = client.send_test()
    assert result["ok"] is True
    assert calls and calls[0][0] == "info"
    # test messages bypass dedup and the rate limiter
    client.send_test()
    assert len(calls) == 2


def test_send_test_failure_reported():
    client = _client()

    def broken(level, source, body):
        raise RuntimeError("timeout")

    client._post = broken  # type: ignore[method-assign]
    result = client.send_test()
    assert result["ok"] is False
    assert "RuntimeError" in result["error"]


# ------------------------------------- диагностика: настоящая причина сбоя


def _client_with_http(handler) -> AlertClient:
    """AlertClient, чей httpx.Client ходит в MockTransport (без сети)."""
    client = _client()
    client._http = httpx.Client(transport=httpx.MockTransport(handler))  # type: ignore[method-assign]
    return client


def test_send_test_401_reports_server_reason():
    # GET /alert отвечает без токена (как браузер), POST требует токен.
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json={"ok": True, "service": "rocketbot-alert"})
        return httpx.Response(401, json={"ok": False, "error": "неверный X-Alert-Token"})

    client = _client_with_http(handler)
    result = client.send_test()
    assert result["ok"] is False
    assert "401" in result["error"] and "неверный X-Alert-Token" in result["error"]
    assert "ALERT_HTTP_TOKEN" in result["hint"]
    assert result["probe"] == "ok"
    assert "GET-проверка" in result["error"]


def test_send_test_502_reports_channel_problem():
    # POST принят, но доставить в Rocket.Chat не удалось: причина — в теле.
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json={"ok": True})
        return httpx.Response(502, json={"ok": False, "error": "ALERT_CHANNEL не задан (.env)"})

    client = _client_with_http(handler)
    result = client.send_test()
    assert result["ok"] is False
    assert "Rocket.Chat" in result["error"]
    assert "ALERT_CHANNEL не задан (.env)" in result["error"]
    assert "ALERT_CHANNEL" in result["hint"]
    assert result["probe"] == "ok"


def test_send_test_connect_error_marks_server_down():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    client = _client_with_http(handler)
    result = client.send_test()
    assert result["ok"] is False
    assert "недоступен" in result["error"]
    assert "alert.url" in result["hint"]
    assert result["probe"] == "fail"
    assert "GET-проверка тоже не прошла" in result["error"]


def test_send_test_timeout_reports_deadline():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out", request=request)

    client = _client_with_http(handler)
    client.reload(AlertSettings(enabled=True, timeout_seconds=7))
    result = client.send_test()
    assert result["ok"] is False
    assert "не ответил за 7 с" in result["error"]
    assert "timeout_seconds" in result["hint"]


def test_post_non_ascii_token_is_rejected_before_request():
    seen = {"post": False}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            seen["post"] = True
        return httpx.Response(200, json={"ok": True})

    client = _client_with_http(handler)
    client.reload(AlertSettings(enabled=True, token="секрет"))  # кириллица
    result = client.send_test()
    assert seen["post"] is False               # запрос даже не отправлялся
    assert result["ok"] is False
    assert "ASCII" in result["error"]
    assert "латиницей" in result["hint"]


def test_send_test_success_with_ascii_token():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("X-Alert-Token") == "change-me-secret"
        return httpx.Response(200, json={"ok": True})

    client = _client_with_http(handler)
    client.reload(AlertSettings(enabled=True, token="change-me-secret"))
    result = client.send_test()
    assert result["ok"] is True
    assert "принял сообщение" in result["detail"]


def test_deliver_failure_warns_with_reason():
    # Фоновая доставка тоже показывает причину и подсказку в консоли сервера.
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"ok": False, "error": "неверный X-Alert-Token"})

    client = _client_with_http(handler)
    client.reload(AlertSettings(enabled=True, retries=0, dedup_seconds=0))
    client.send("error", "SMTP упал")
    AlertClient._ensure_thread(client)  # настоящий поток поверх тестовой заглушки
    deadline = time.time() + 10
    while time.time() < deadline and not client.failed:
        time.sleep(0.05)
    assert client.failed == 1


# ---------------------------------------------- DbLogger listener wiring


def test_dblogger_events_reach_alert_client(tmp_path):
    client = _client()
    logger = DbLogger(url="", enabled=False)
    unsub = logger.add_ws_listener(client.handle_log_event)
    try:
        logger.log_event("ERROR", "storage", "write_failed", "disk full")
        logger.log_event("INFO", "storage", "write_ok", "fine")
        assert client._queue.qsize() == 1
        assert client._queue.get_nowait()[2] == "disk full"
    finally:
        unsub()
        logger.shutdown()


# --------------------------------------------------------- web endpoints


def _make_app(tmp_path, alert_settings: dict | None = None):
    cfg = build_config(
        {
            "settings": {"storage_root": str(tmp_path / "mail")},
            "mailboxes": [{"login": "alice", "password": "secret", "domain": "example.local"}],
            "webui": {"admin_password": "topsecret"},
            "database": {"enabled": True, "url": f"sqlite:///{tmp_path / 'db.sqlite'}"},
            "alert": alert_settings or {"enabled": True},
        }
    )
    cfg_path = tmp_path / "config.json"
    save_config_atomic(cfg_path, cfg)
    storage = MailStorage(cfg.settings.storage_root)
    logger = DbLogger(url=cfg.database.url, enabled=True, write_interval=0.1)
    sup = ServerSupervisor(cfg, storage, logger=logger)
    alert_client = AlertClient(cfg.alert)
    app = create_app(cfg_path, sup, storage, logger, alert_client=alert_client)
    return app, sup, logger, alert_client, {"X-Admin-Token": "topsecret"}


@pytest.mark.asyncio
async def test_alert_test_endpoint(tmp_path):
    app, _sup, logger, alert_client, headers = _make_app(tmp_path)
    calls: list = []
    _patch_post(alert_client, calls)
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            denied = await client.post("/api/alert/test")
            assert denied.status_code == 401

            ok = await client.post("/api/alert/test", headers=headers, json={"level": "warning"})
            assert ok.status_code == 200
            assert ok.json()["ok"] is True
            assert calls[0][0] == "warning"

            bad_level = await client.post("/api/alert/test", headers=headers, json={"level": "nonsense"})
            assert bad_level.status_code == 200
            assert bad_level.json()["ok"] is True  # normalized to info

            stats = await client.get("/api/alert/stats", headers=headers)
            assert stats.status_code == 200
            assert stats.json()["enabled"] is True
            assert stats.json()["sent"] >= 2
    finally:
        alert_client.stop()
        logger.shutdown()


@pytest.mark.asyncio
async def test_alert_settings_live_reload_and_token_mask(tmp_path):
    app, sup, logger, alert_client, headers = _make_app(
        tmp_path, alert_settings={"enabled": True, "token": "real-token", "url": "http://bot.local:8085/alert"}
    )
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            got = (await client.get("/api/settings", headers=headers)).json()
            assert got["alert"]["token"] == "***"
            assert got["alert"]["has_token"] is True

            # Sending "***" back keeps the stored token; the URL changes
            # take effect immediately on the running client (no restart).
            saved = await client.put(
                "/api/settings",
                headers=headers,
                json={
                    "alert": {
                        "token": "***",
                        "url": "http://bot2.local:8085/alert",
                        "min_level": "error",
                        "enabled": True,
                    }
                },
            )
            assert saved.status_code == 200
            assert saved.json()["requires_restart"] == []
            assert sup.config.alert.token == "real-token"
            assert sup.config.alert.url == "http://bot2.local:8085/alert"
            assert alert_client.settings.url == "http://bot2.local:8085/alert"
            assert alert_client.settings.min_level == "error"

            changed = saved.json()["changed"]
            assert "alert.url" in changed and "alert.min_level" in changed

            invalid = await client.put(
                "/api/settings", headers=headers, json={"alert": {"url": "ftp://x/alert"}}
            )
            assert invalid.status_code == 400
            assert "alert.url" in invalid.json()["detail"]
    finally:
        alert_client.stop()
        logger.shutdown()
