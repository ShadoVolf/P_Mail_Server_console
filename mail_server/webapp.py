"""FastAPI web application for P Mail Server Console."""

from __future__ import annotations

import asyncio
import hmac
import shutil
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING

from fastapi import Body, Depends, FastAPI, Header, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import func, select

# Optional system telemetry for the web dashboard (CPU/RAM/disk). The
# console works without psutil: /api/metrics then reports available=false
# and the dashboard shows a hint instead of numbers.
try:
    import psutil
except ImportError:  # pragma: no cover - optional dependency
    psutil = None

from mail_server import archiver
from mail_server.auth import make_session_token, verify_session_token
from mail_server.config import (
    ConfigError,
    Mailbox,
    build_config,
    config_to_dict,
    load_config,
    mask_config,
    mask_db_url,
    save_config_atomic,
    validate_login,
)
from mail_server.db_log import DbLogger, mail_llm_class
from mail_server.db_users import (
    ADMIN_ROLE_NAME,
    MAILBOXES_TABLE,
    WEB_PERMISSION_NAME,
    UsersDb,
    sync_mailboxes_from_db,
)
from mail_server.llm import LlmClient, LlmWorker, extract_subject_and_body, get_llm_stats
from mail_server.net_utils import normalize_bind_host
from mail_server.storage import MailStorage
from mail_server.supervisor import ServerConflictError, ServerSupervisor

if TYPE_CHECKING:  # pragma: no cover - runtime passes an AlertClient instance
    from mail_server.alerts import AlertClient

APP_VERSION = "1.0.0"

# Brute-force protection for the login endpoint (attempts per minute per IP).
_LOGIN_MAX_PER_MINUTE = 8


def _same_secret(given: str, expected: str) -> bool:
    """Constant-time comparison of two secrets (any UTF-8 content)."""
    return hmac.compare_digest(given.encode("utf-8"), expected.encode("utf-8"))


def _parse_iso_naive(val: str | None) -> datetime | None:
    if not val:
        return None
    cleaned = val.strip().replace("Z", "+00:00")
    dt = datetime.fromisoformat(cleaned)
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def create_app(
    config_path: str | Path,
    supervisor: ServerSupervisor,
    storage: MailStorage,
    logger: DbLogger,
    llm_worker: LlmWorker | None = None,
    alert_client: "AlertClient | None" = None,
) -> FastAPI:
    app = FastAPI(title="Morion Mail Server Console", version=APP_VERSION)
    boot_time = time.monotonic()
    # Prime the CPU counter: psutil.cpu_percent(interval=None) measures the
    # usage since the PREVIOUS call, so without priming the first values
    # (overall and per core) would be 0.0.
    if psutil is not None:
        try:
            psutil.cpu_percent(interval=None)
            psutil.cpu_percent(interval=None, percpu=True)
        except Exception:
            pass
    cfg_path = Path(config_path)
    static_dir = Path(__file__).resolve().parent.parent / "static"
    state_meta: dict[str, str | None] = {"last_auto_archive_at": None}

    if static_dir.is_dir():
        app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")

    # ------------------------------------------------------------------ #
    # Authorization helpers (DB users when connected, local admin otherwise)
    # ------------------------------------------------------------------ #

    users_db_cache: dict[str, UsersDb] = {}

    def get_users_db() -> UsersDb | None:
        """UsersDb for the current database.url, or None when not applicable."""
        db_cfg = supervisor.config.database
        url = db_cfg.url or ""
        if not db_cfg.enabled or not url.startswith("mysql"):
            return None
        db = users_db_cache.get(url)
        if db is None:
            db = UsersDb(url, db_cfg.connect_timeout_seconds)
            users_db_cache[url] = db
        return db

    def auth_mode() -> str:
        """'db' (users table reachable), 'local' (admin password) or 'none'.

        `webui.auth_enabled = false` forces 'none' (open access) even when
        a DB or a local admin password is configured.
        """
        if not supervisor.config.webui.auth_enabled:
            return "none"
        db = get_users_db()
        if db is not None and db.check_connection():
            return "db"
        if supervisor.config.webui.admin_password:
            return "local"
        return "none"

    def session_secret() -> str:
        return f"{supervisor.config.webui.admin_password}|{supervisor.config.database.url}"

    login_attempts: dict[str, list[float]] = {}

    def login_rate_ok(ip: str) -> bool:
        """True when fewer than _LOGIN_MAX_PER_MINUTE attempts in the last minute."""
        now = time.monotonic()
        recent = [t for t in login_attempts.get(ip, []) if now - t < 60.0]
        if len(recent) >= _LOGIN_MAX_PER_MINUTE:
            login_attempts[ip] = recent
            return False
        recent.append(now)
        login_attempts[ip] = recent
        return True

    def require_token(x_admin_token: str | None = Header(default=None)) -> None:
        from mail_server import console as _console
        mode = auth_mode()
        if mode == "none":
            return
        admin_pw = supervisor.config.webui.admin_password
        if admin_pw and x_admin_token is not None and _same_secret(x_admin_token, admin_pw):
            return
        session = verify_session_token(x_admin_token, session_secret())
        if session is not None:
            return
        tok_preview = (x_admin_token or "")[:12] + ("..." if x_admin_token and len(x_admin_token) > 12 else "")
        _console.warn(
            f"web: require_token DENIED mode={mode} token_present={bool(x_admin_token)} "
            f"token_preview={tok_preview!r}"
        )
        raise HTTPException(status_code=401, detail="Unauthorized")

    def ws_token_ok(token: str | None) -> bool:
        if auth_mode() == "none":
            return True
        admin_pw = supervisor.config.webui.admin_password
        if admin_pw and token and _same_secret(token, admin_pw):
            return True
        return verify_session_token(token, session_secret()) is not None

    @app.on_event("startup")
    async def _on_startup() -> None:
        loop = asyncio.get_running_loop()
        if llm_worker is not None:
            llm_worker.start(loop)
        removed = archiver.cleanup_retention(
            supervisor.config.archive.root, supervisor.config.archive.retention_days
        )
        if removed:
            logger.log_event("INFO", "archive", "retention_cleanup", f"removed={removed}")

        async def _auto_archive_loop() -> None:
            last_day = ""
            while True:
                await asyncio.sleep(30)
                cfg = supervisor.config.archive
                if not cfg.auto_daily_time:
                    continue
                now = datetime.now()
                today = now.strftime("%Y-%m-%d")
                hhmm = now.strftime("%H:%M")
                if hhmm == cfg.auto_daily_time and last_day != today:
                    last_day = today
                    try:
                        since_dt = datetime.now(timezone.utc) - timedelta(days=1)
                        summary = archiver.create_archive(
                            storage,
                            cfg.root,
                            [m.login for m in supervisor.config.mailboxes],
                            mailbox="all",
                            since=since_dt,
                            delete_source=False,
                        )
                        state_meta["last_auto_archive_at"] = summary["created_at"]
                        logger.log_event(
                            "INFO",
                            "archive",
                            "auto_archive_done",
                            f"name={summary['name']} letters={summary['letters']}",
                        )
                    except Exception as exc:
                        logger.log_event("ERROR", "archive", "auto_archive_failed", str(exc))

        loop.create_task(_auto_archive_loop())

    @app.get("/")
    async def root():
        return RedirectResponse(url="/static/index.html")

    @app.post("/api/auth/login")
    async def auth_login(request: Request, payload: dict):
        from mail_server import console as _console

        ip = request.client.host if request.client else "unknown"
        if not login_rate_ok(ip):
            _console.warn(f"web: auth/login rate limited ip={ip}")
            logger.log_event("WARN", "web", "auth_rate_limited", f"ip={ip}")
            raise HTTPException(
                status_code=429,
                detail="Too many login attempts — wait a minute",
            )

        username = str(payload.get("username") or "").strip()
        password = str(payload.get("password") or "")
        mode = auth_mode()
        db = get_users_db()
        db_ok = bool(db and db.check_connection())
        _console.log(
            f"web: auth/login attempt user={username!r} pwd_len={len(password)} "
            f"mode={mode} db_enabled={supervisor.config.database.enabled} "
            f"db_connected={db_ok} "
            f"db_reason={(db.reason if db else '')!r} "
            f"has_admin_password={bool(supervisor.config.webui.admin_password)} "
            f"admin_login={supervisor.config.webui.admin_login!r}"
        )
        if mode == "db":
            user = get_users_db().authenticate(username, password)
            if user is None:
                _console.warn(
                    f"web: auth/login DENIED (db) user={username!r} "
                    f"— see db: auth lines above for reason"
                )
                logger.log_event(
                    "WARN", "web", "auth_failed",
                    f"src=db user={username[:32].encode('ascii', 'backslashreplace').decode()}",
                )
                raise HTTPException(status_code=401, detail="Invalid credentials or access denied")
            token = make_session_token(user["username"], user["role"], session_secret())
            _console.log(
                f"web: auth/login OK (db) username={user['username']!r} "
                f"role={user['role']!r} role_id={user['role_id']}"
            )
            logger.log_event(
                "INFO", "web", "auth_ok",
                f"src=db role_id={user['role_id']} user_len={len(user['username'])}",
            )
            return {"token": token, "username": user["username"], "role": user["role"], "mode": "db"}
        if mode == "local":
            # No users DB connection: authorize against webui.admin_login /
            # webui.admin_password from the local config.
            admin_cfg = supervisor.config.webui
            user_ok = bool(username) and username.lower() == admin_cfg.admin_login.lower()
            pwd_ok = (
                bool(password)
                and bool(admin_cfg.admin_password)
                and _same_secret(password, admin_cfg.admin_password)
            )
            _console.log(
                f"web: auth/login local check user_match={user_ok} "
                f"password_match={pwd_ok} expected_login={admin_cfg.admin_login!r}"
            )
            if not user_ok or not pwd_ok:
                _console.warn("web: auth/login DENIED (local)")
                logger.log_event("WARN", "web", "auth_failed", "src=local")
                raise HTTPException(status_code=401, detail="Invalid credentials")
            token = make_session_token(admin_cfg.admin_login, "local-admin", session_secret())
            _console.log(f"web: auth/login OK (local) username={admin_cfg.admin_login!r}")
            logger.log_event("INFO", "web", "auth_ok", "src=local")
            return {"token": token, "username": admin_cfg.admin_login, "role": "local-admin", "mode": "local"}
        # Authorization is not configured (or disabled): keep the API open.
        if not supervisor.config.webui.auth_enabled:
            _console.log("web: auth/login — authorization disabled (webui.auth_enabled = false)")
            return {"token": "", "username": "", "role": "", "mode": "none", "auth_disabled": True}
        _console.log("web: auth/login mode=none (no password and no DB) — open access")
        return {"token": "", "username": "", "role": "", "mode": "none"}

    @app.get("/api/auth/me", dependencies=[Depends(require_token)])
    async def auth_me():
        mode = auth_mode()
        return {
            "mode": mode,
            "auth_required": mode != "none",
            "auth_enabled": supervisor.config.webui.auth_enabled,
            "admin_role": ADMIN_ROLE_NAME,
            "web_permission": WEB_PERMISSION_NAME,
        }

    @app.get("/api/health")
    async def health():
        return {
            "status": "ok",
            "version": APP_VERSION,
            "uptime": int(time.monotonic() - boot_time),
            "auth_required": auth_mode() != "none",
            "auth_mode": auth_mode(),
            "auth_enabled": supervisor.config.webui.auth_enabled,
        }

    @app.get("/api/status")
    async def get_status():
        # Public read-only status for the main dashboard (no control actions).
        # Start/stop and other mutating endpoints still require a token.
        data = supervisor.status()
        data["database"] = {
            "enabled": logger.enabled,
            "healthy": logger.healthy,
            "dropped": logger.dropped,
            "reason": logger.reason,
        }
        return data

    @app.get("/api/metrics")
    async def get_metrics():
        # Public read-only system telemetry for the main dashboard, same idea
        # as the RocketBot console: CPU (overall + per core), RAM, swap, the
        # mail storage disk and the server process itself. Requires psutil.
        data: dict = {
            "available": psutil is not None,
            "version": APP_VERSION,
            "uptime": int(time.monotonic() - boot_time),
        }
        if psutil is None:
            return data
        try:
            data["cpu"] = {
                "percent": psutil.cpu_percent(interval=None),
                "per_core": psutil.cpu_percent(interval=None, percpu=True),
                "cores": psutil.cpu_count() or 0,
            }
            mem = psutil.virtual_memory()
            data["memory"] = {
                "total": mem.total,
                "used": mem.used,
                "available": mem.available,
                "percent": mem.percent,
            }
            try:
                swap = psutil.swap_memory()
                data["swap"] = {"total": swap.total, "used": swap.used, "percent": swap.percent}
            except Exception:
                pass
            try:
                disk = psutil.disk_usage(str(supervisor.storage.root))
                data["disk"] = {
                    "path": str(supervisor.storage.root),
                    "total": disk.total,
                    "used": disk.used,
                    "free": disk.free,
                    "percent": disk.percent,
                }
            except Exception:
                pass
            proc = psutil.Process()
            with proc.oneshot():
                data["process"] = {
                    "rss": proc.memory_info().rss,
                    "threads": proc.num_threads(),
                }
        except Exception as exc:  # telemetry must never break the dashboard
            data["available"] = False
            data["error"] = str(exc)
        return data

    @app.post("/api/server/start", dependencies=[Depends(require_token)])
    async def start_server():
        try:
            supervisor.start("web")
            return supervisor.status()
        except ServerConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc))

    @app.post("/api/server/stop", dependencies=[Depends(require_token)])
    async def stop_server():
        try:
            supervisor.stop("web")
            return supervisor.status()
        except ServerConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc))

    @app.get("/api/settings", dependencies=[Depends(require_token)])
    async def get_settings():
        res = mask_config(supervisor.config)
        res["config_path"] = str(cfg_path)
        return res

    @app.put("/api/settings", dependencies=[Depends(require_token)])
    async def put_settings(payload: dict):
        prev = supervisor.config
        merged = config_to_dict(prev)
        for section in ("settings", "webui", "database", "llm", "alert", "archive"):
            if section in payload and isinstance(payload[section], dict):
                merged[section] = {**merged[section], **payload[section]}
        for secret_cleanup in (
            ("webui", "has_admin_password"),
            ("database", "has_url_password"),
            ("llm", "has_api_key"),
            ("alert", "has_token"),
        ):
            merged[secret_cleanup[0]].pop(secret_cleanup[1], None)

        if merged["webui"].get("admin_password") == "***":
            merged["webui"]["admin_password"] = prev.webui.admin_password
        if merged["llm"].get("api_key") == "***":
            merged["llm"]["api_key"] = prev.llm.api_key
        prev_alert_token_masked = "***" if prev.alert.token else ""
        if merged["alert"].get("token") == prev_alert_token_masked and prev_alert_token_masked:
            merged["alert"]["token"] = prev.alert.token
        prev_masked_url, _ = mask_db_url(prev.database.url)
        if merged["database"].get("url") == prev_masked_url:
            merged["database"]["url"] = prev.database.url
        # Bind hosts must be usable: a malformed address-looking value (for
        # example "0.0.0.") would fail getaddrinfo on the next restart with
        # "getaddrinfo failed" (errno 11001 on Windows).
        for section_name, field_names in (
            ("settings", ("smtp_host", "pop3_host", "imap_host")),
            ("webui", ("host",)),
        ):
            for field_name in field_names:
                _normalized, warning = normalize_bind_host(
                    merged[section_name].get(field_name, "")
                )
                if warning:
                    raise HTTPException(
                        status_code=400,
                        detail=f"{section_name}.{field_name}: {warning}",
                    )
        try:
            nxt = build_config(merged)
        except ConfigError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        save_config_atomic(cfg_path, nxt)
        supervisor.apply_config(nxt)
        # Alert settings apply live: the client swaps settings and the
        # sender thread picks them up on the next message (no restart).
        if alert_client is not None:
            alert_client.reload(nxt.alert)
        requires_restart = [
            f
            for f, old_v, new_v in (
                ("settings.smtp_host", prev.settings.smtp_host, nxt.settings.smtp_host),
                ("settings.smtp_port", prev.settings.smtp_port, nxt.settings.smtp_port),
                ("settings.pop3_host", prev.settings.pop3_host, nxt.settings.pop3_host),
                ("settings.pop3_port", prev.settings.pop3_port, nxt.settings.pop3_port),
                ("settings.imap_host", prev.settings.imap_host, nxt.settings.imap_host),
                ("settings.imap_port", prev.settings.imap_port, nxt.settings.imap_port),
                ("settings.storage_root", prev.settings.storage_root, nxt.settings.storage_root),
                ("webui.enabled", prev.webui.enabled, nxt.webui.enabled),
                ("webui.host", prev.webui.host, nxt.webui.host),
                ("webui.port", prev.webui.port, nxt.webui.port),
            )
            if old_v != new_v
        ]
        changed_fields = [
            f"{sec}.{k}"
            for sec in ("settings", "webui", "database", "llm", "alert", "archive")
            for k in config_to_dict(nxt)[sec]
            if config_to_dict(nxt)[sec][k] != config_to_dict(prev)[sec][k]
        ]
        logger.log_event(
            "INFO",
            "web",
            "config_saved",
            f"fields={','.join(changed_fields)}" if changed_fields else "no_changes",
        )
        res = mask_config(nxt)
        res["changed"] = changed_fields
        res["requires_restart"] = requires_restart
        return res

    @app.post("/api/config/reload", dependencies=[Depends(require_token)])
    async def reload_config():
        try:
            nxt = load_config(str(cfg_path))
        except ConfigError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        prev = supervisor.config
        supervisor.apply_config(nxt)
        if alert_client is not None:
            alert_client.reload(nxt.alert)
        logger.log_event("INFO", "serve", "config_reloaded", "reloaded from disk")
        res = mask_config(nxt)
        res["requires_restart"] = [
            f
            for f, old_v, new_v in (
                ("settings.smtp_host", prev.settings.smtp_host, nxt.settings.smtp_host),
                ("settings.smtp_port", prev.settings.smtp_port, nxt.settings.smtp_port),
                ("settings.pop3_host", prev.settings.pop3_host, nxt.settings.pop3_host),
                ("settings.pop3_port", prev.settings.pop3_port, nxt.settings.pop3_port),
                ("settings.imap_host", prev.settings.imap_host, nxt.settings.imap_host),
                ("settings.imap_port", prev.settings.imap_port, nxt.settings.imap_port),
                ("webui.host", prev.webui.host, nxt.webui.host),
                ("webui.port", prev.webui.port, nxt.webui.port),
            )
            if old_v != new_v
        ]
        return res

    @app.get("/api/mailboxes", dependencies=[Depends(require_token)])
    async def get_mailboxes():
        # Enrich the list with функция / описание from the dedicated DB
        # table when it is reachable (falls back to empty values otherwise).
        db_extras: dict[str, dict] = {}
        users_db = get_users_db()
        if users_db is not None and users_db.check_connection():
            try:
                remote_boxes, _ = users_db.fetch_mailboxes()
                db_extras = {b["login"]: b for b in remote_boxes}
            except Exception:
                db_extras = {}
        items = []
        for box in supervisor.config.mailboxes:
            entries = storage.list_messages(box.login)
            extra = db_extras.get(box.login, {})
            items.append(
                {
                    "login": box.login,
                    "func": extra.get("func", ""),
                    "domain": box.domain,
                    "has_password": bool(box.password),
                    "description": extra.get("description", ""),
                    "letters": len(entries),
                    "bytes": sum(sz for _, sz in entries),
                }
            )
        return {"mailboxes": items}

    @app.post("/api/mailboxes/sync", dependencies=[Depends(require_token)])
    async def sync_mailboxes():
        """Import mailboxes from the DB mailboxes table: create missing locally."""
        db_cfg = supervisor.config.database
        new_cfg, report = sync_mailboxes_from_db(
            db_cfg.url if db_cfg.enabled else "",
            supervisor.config,
            connect_timeout=db_cfg.connect_timeout_seconds,
        )
        if new_cfg is not None:
            save_config_atomic(cfg_path, new_cfg)
            supervisor.apply_config(new_cfg)
            for item in report["added"]:
                storage.mailbox_dir(item["login"])
        report["mailboxes_total"] = len(supervisor.config.mailboxes)
        logger.log_event(
            "INFO", "web", "mailboxes_sync",
            f"table={report['source_table']} connected={report['connected']}"
            f" added={len(report['added'])} remote={report['total_remote']}",
        )
        return report

    @app.post("/api/mailboxes/ensure-system", dependencies=[Depends(require_token)])
    async def ensure_system_mailboxes_endpoint():
        """Register the system mailboxes log / warnings / errors (idempotent)."""
        from mail_server.system_boxes import ensure_system_mailboxes

        users_db = get_users_db()
        if users_db is not None and users_db.check_connection():
            users_db.ensure_mailboxes_table()
        new_cfg, report = await ensure_system_mailboxes(
            supervisor.config,
            str(cfg_path),
            storage=storage,
            users_db=users_db,
            logger=logger,
        )
        if new_cfg is not None:
            supervisor.apply_config(new_cfg)
        report["mailboxes_total"] = len(supervisor.config.mailboxes)
        logger.log_event(
            "INFO", "web", "mailboxes_ensure_system",
            f"added={len(report['added_local'])} llm_descriptions={report['llm_used']}"
            f" db_written={sum(1 for ok in report['db_written'].values() if ok)}",
        )
        return report

    @app.get("/api/mailboxes/db-table", dependencies=[Depends(require_token)])
    async def mailboxes_db_table():
        """Contents of the table mailboxes are loaded from."""
        users_db = get_users_db()
        if users_db is None or not users_db.check_connection():
            raise HTTPException(status_code=503, detail="Users DB unavailable")
        if not users_db.ensure_mailboxes_table():
            raise HTTPException(status_code=503, detail=users_db.reason or "Mailboxes table unavailable")
        rows = users_db.fetch_table_rows()
        logger.log_event("INFO", "web", "db_table_viewed", f"table={MAILBOXES_TABLE} rows={len(rows)}")
        return {"table": MAILBOXES_TABLE, "rows": rows, "count": len(rows)}

    @app.post("/api/mailboxes/import-users", dependencies=[Depends(require_token)])
    async def import_mailboxes_from_users():
        """On-request import of mailboxes from the `пользователи` table.

        Fills `mail_server_mailboxes` with rows that are missing there
        (Name / morion_email / Email_pass), then creates the new mailboxes in
        the local config.json (same as a regular sync).
        """
        users_db = get_users_db()
        if users_db is None or not users_db.check_connection():
            raise HTTPException(status_code=503, detail="Users DB unavailable")
        try:
            report = users_db.import_from_users()
        except Exception as exc:
            raise HTTPException(status_code=503, detail=f"Import failed: {exc}")
        db_cfg = supervisor.config.database
        new_cfg, sync_report = sync_mailboxes_from_db(
            db_cfg.url if db_cfg.enabled else "",
            supervisor.config,
            connect_timeout=db_cfg.connect_timeout_seconds,
        )
        if new_cfg is not None:
            save_config_atomic(cfg_path, new_cfg)
            supervisor.apply_config(new_cfg)
            for item in sync_report["added"]:
                storage.mailbox_dir(item["login"])
        report["mailboxes_total"] = len(supervisor.config.mailboxes)
        logger.log_event(
            "INFO", "web", "mailboxes_import_users",
            f"total_users={report['total_users']} imported={len(report['added'])} "
            f"skipped_existing={report['skipped_existing']} invalid={report['skipped_invalid']}",
        )
        return report

    @app.post("/api/mailboxes", status_code=201, dependencies=[Depends(require_token)])
    async def add_mailbox(payload: dict):
        try:
            login = validate_login(payload.get("login"), "login")
        except ConfigError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        if supervisor.config.mailbox(login) is not None:
            raise HTTPException(status_code=400, detail=f"duplicate mailbox login: '{login}'")
        domain = str(payload.get("domain") or "example.local")
        password = str(payload.get("password") or "")
        mailbox_func = str(payload.get("func") or "").strip()
        description = str(payload.get("description") or "").strip()
        new_box = Mailbox(login=login, password=password, domain=domain)
        cfg_dict = config_to_dict(supervisor.config)
        cfg_dict["mailboxes"].append(
            {"login": new_box.login, "password": new_box.password, "domain": new_box.domain}
        )
        nxt = build_config(cfg_dict)
        save_config_atomic(cfg_path, nxt)
        supervisor.apply_config(nxt)
        storage.mailbox_dir(login)

        # Mirror the new mailbox into the dedicated mailboxes table (best
        # effort) together with its function and description: the DB stays
        # usable as a source for first start / migration.
        db_written = False
        users_db = get_users_db()
        if users_db is not None:
            try:
                db_written = users_db.upsert_mailbox(login, password, domain, mailbox_func, description)
            except Exception as exc:
                logger.log_event(
                    "WARN", "web", "mailbox_db_failed",
                    f"login={login} err={str(exc)[:120].encode('ascii', 'backslashreplace').decode()}",
                )
            else:
                logger.log_event(
                    "INFO", "web", "mailbox_db_added" if db_written else "mailbox_db_exists",
                    f"login={login}",
                )

        logger.log_event("INFO", "web", "mailbox_added", f"login={login}")
        return {
            "login": login,
            "func": mailbox_func,
            "domain": domain,
            "has_password": bool(password),
            "description": description,
            "letters": 0,
            "bytes": 0,
            "db_written": db_written,
        }

    @app.get("/api/mailboxes/{login}/messages", dependencies=[Depends(require_token)])
    async def get_mailbox_messages(login: str):
        target = login.lower()
        if supervisor.config.mailbox(target) is None:
            raise HTTPException(status_code=404, detail="Mailbox not found")
        messages = []
        for uid, size in storage.list_messages(target):
            raw = storage.get_message(target, uid) or b""
            subj, body = extract_subject_and_body(raw)
            messages.append(
                {
                    "uid": str(uid),
                    "mailbox": target,
                    "size": size,
                    "subject": subj or "(без темы)",
                    "bodyPreview": body[:240],
                }
            )
        return {"mailbox": target, "messages": messages}

    @app.delete("/api/mailboxes/{login}", dependencies=[Depends(require_token)])
    async def delete_mailbox(
        login: str,
        archive: bool = True,
        payload: dict | None = Body(default=None),
    ):
        target = login.lower()
        if supervisor.config.mailbox(target) is None:
            raise HTTPException(status_code=404, detail="Mailbox not found")
        if not archive:
            confirm = (payload or {}).get("confirm")
            if confirm not in ("DELETE", target):
                raise HTTPException(status_code=400, detail="Confirmation required")
        else:
            archiver.create_archive(
                storage,
                supervisor.config.archive.root,
                [target],
                mailbox=target,
                delete_source=True,
            )
        box_dir = storage.mailbox_dir(target)
        if box_dir.exists():
            shutil.rmtree(box_dir)
        cfg_dict = config_to_dict(supervisor.config)
        cfg_dict["mailboxes"] = [m for m in cfg_dict["mailboxes"] if m["login"] != target]
        nxt = build_config(cfg_dict)
        save_config_atomic(cfg_path, nxt)
        supervisor.apply_config(nxt)
        logger.log_event("INFO", "web", "mailbox_deleted", f"login={target} archive={archive}")
        return {"deleted": target, "archived": archive}

    @app.get("/api/archives", dependencies=[Depends(require_token)])
    async def get_archives():
        root = supervisor.config.archive.root
        return {
            "archives": archiver.list_archives(root),
            "meta": {
                "root": root,
                "auto_daily_time": supervisor.config.archive.auto_daily_time,
                "retention_days": supervisor.config.archive.retention_days,
                "last_auto_archive_at": state_meta["last_auto_archive_at"],
            },
        }

    @app.post("/api/archives", status_code=201, dependencies=[Depends(require_token)])
    async def post_archive(payload: dict):
        since = (
            datetime.fromisoformat(payload["since"].replace("Z", "+00:00"))
            if payload.get("since")
            else None
        )
        until = (
            datetime.fromisoformat(payload["until"].replace("Z", "+00:00"))
            if payload.get("until")
            else None
        )
        if since and since.tzinfo is None:
            since = since.replace(tzinfo=timezone.utc)
        if until and until.tzinfo is None:
            until = until.replace(tzinfo=timezone.utc)
        summary = archiver.create_archive(
            storage,
            supervisor.config.archive.root,
            [m.login for m in supervisor.config.mailboxes],
            mailbox=str(payload.get("mailbox") or "all"),
            since=since,
            until=until,
            delete_source=bool(payload.get("delete_source")),
        )
        logger.log_event(
            "INFO",
            "archive",
            "archive_created",
            f"name={summary['name']} letters={summary['letters']} bytes={summary['size']}",
        )
        return summary

    @app.get("/api/archives/{name}", dependencies=[Depends(require_token)])
    async def download_archive(name: str):
        try:
            path = archiver.resolve_archive_path(supervisor.config.archive.root, name)
        except FileNotFoundError:
            raise HTTPException(status_code=404, detail="Archive not found")
        if not path.is_file():
            raise HTTPException(status_code=404, detail="Archive not found")
        logger.log_event("INFO", "web", "archive_downloaded", f"name={name}")
        return FileResponse(path, filename=name, media_type="application/zip")

    @app.delete("/api/archives/{name}", dependencies=[Depends(require_token)])
    async def remove_archive(name: str):
        try:
            path = archiver.resolve_archive_path(supervisor.config.archive.root, name)
        except FileNotFoundError:
            raise HTTPException(status_code=404, detail="Archive not found")
        if not path.is_file():
            raise HTTPException(status_code=404, detail="Archive not found")
        path.unlink()
        logger.log_event("INFO", "archive", "archive_deleted", f"name={name}")
        return {"deleted": name}

    @app.get("/api/logs", dependencies=[Depends(require_token)])
    async def get_logs(
        limit: int = Query(default=100, ge=1, le=500),
        offset: int = Query(default=0, ge=0),
        level: str | None = None,
        component: str | None = None,
        since: str | None = None,
        until: str | None = None,
        search: str | None = None,
    ):
        since_dt = _parse_iso_naive(since)
        until_dt = _parse_iso_naive(until)
        items, total = logger.query_logs(
            limit=limit,
            offset=offset,
            level=level,
            component=component,
            since=since_dt,
            until=until_dt,
            search=search,
        )
        return {
            "items": items,
            "total": total,
            "database": {
                "healthy": logger.healthy,
                "dropped": logger.dropped,
                "reason": logger.reason,
            },
        }

    @app.get("/api/llm/stats", dependencies=[Depends(require_token)])
    async def llm_stats():
        stats = get_llm_stats(logger)
        stats["enabled"] = supervisor.config.llm.enabled
        stats["model"] = supervisor.config.llm.model
        return stats

    @app.post("/api/llm/healthcheck", dependencies=[Depends(require_token)])
    async def llm_healthcheck(payload: dict | None = Body(default=None)):
        """Connection test of the LLM endpoint (config or unsaved form values)."""
        body = payload or {}
        llm_cfg = supervisor.config.llm
        base_url = str(body.get("base_url") or "").strip() or llm_cfg.base_url
        api_key = str(body.get("api_key") or "")
        if api_key == "***":
            api_key = llm_cfg.api_key
        model = str(body.get("model") or "").strip() or llm_cfg.model
        timeout = int(body.get("timeout_seconds") or llm_cfg.timeout_seconds)
        try:
            client = LlmClient(base_url, api_key, model, max(5, timeout))
            result = await client.healthcheck()
        except Exception as exc:
            logger.log_event(
                "WARN", "llm", "healthcheck_fail",
                f"base_url={base_url} error={str(exc)[:100]}",
            )
            return {"ok": False, "error": str(exc)[:200], "base_url": base_url, "model": model}
        logger.log_event(
            "INFO", "llm", "healthcheck_ok",
            f"base_url={base_url} models={result.get('models', 0)}",
        )
        return result

    @app.post("/api/alert/test", dependencies=[Depends(require_token)])
    async def alert_test(payload: dict | None = Body(default=None)):
        """Synchronous test POST to the RoketBot alert server.

        Sends one real ``info`` alert (or the requested level) bypassing the
        queue/dedup/rate limit, so the operator gets immediate feedback about
        reachability, the token and the target channel.
        """
        if alert_client is None:
            raise HTTPException(status_code=400, detail="alert client is not initialized")
        body = payload or {}
        level = str(body.get("level") or "info")
        # send_test performs a blocking HTTP POST -> run it on a worker
        # thread so the event loop (and the whole web console) stays free.
        loop = asyncio.get_running_loop()
        result = await loop.run_in_executor(None, lambda: alert_client.send_test(level=level))
        logger.log_event(
            "INFO" if result.get("ok") else "WARN",
            "web",
            "alert_test",
            f"level={level} ok={result.get('ok')} detail={str(result.get('detail') or result.get('error', ''))[:100]}",
        )
        return result

    @app.get("/api/alert/stats", dependencies=[Depends(require_token)])
    async def alert_stats():
        """Delivery counters of the alert client (sent/failed/dropped/...)."""
        if alert_client is None:
            raise HTTPException(status_code=400, detail="alert client is not initialized")
        return alert_client.stats()

    @app.post("/api/server/healthcheck", dependencies=[Depends(require_token)])
    async def server_healthcheck(payload: dict | None = Body(default=None)):
        """SMTP/POP3/IMAP availability test (config or unsaved settings values).

        Besides opening the TCP connection every probe READS the greeting
        and validates the protocol banner: SMTP must answer ``220 ...``,
        POP3 ``+OK ...`` and IMAP ``* OK ...``. A port that answers with
        the greeting of another protocol (the classic case: the mail
        client's SMTP setting points at the POP3 port, so "sending a test
        letter" gets "+OK POP3 server ready" instead of "220 ... ESMTP")
        is reported as failed with an explicit mismatch message.
        """
        body = payload or {}
        settings = supervisor.config.settings

        def _host_port(key_host: str, key_port: str, host: str, port: int) -> tuple[str, int]:
            try:
                port_value = int(body.get(key_port) or port)
            except (TypeError, ValueError):
                port_value = int(port)
            host_value = str(body.get(key_host) or "").strip() or host
            return host_value, port_value

        async def _probe(host: str, port: int, protocol: str, expect: str, timeout: float = 4.0) -> tuple[bool, str]:
            """Connect, read the greeting, validate its protocol prefix."""
            try:
                reader, writer = await asyncio.wait_for(
                    asyncio.open_connection(host, port), timeout=timeout
                )
            except Exception as exc:
                return False, str(exc)[:160]
            try:
                # Read the banner so a mismatch can be named precisely;
                # draining it also avoids the RST noise (WinError 10054)
                # that an abrupt close-without-reading used to cause.
                try:
                    raw = await asyncio.wait_for(reader.readline(), timeout=2.0)
                    banner = raw.decode("utf-8", "backslashreplace").rstrip("\r\n")
                except Exception:
                    banner = ""
                if not banner:
                    return False, f"порт {port} открыт, но приветствие не получено"
                if not banner.startswith(expect):
                    return (
                        False,
                        f"порт {port} отвечает '{banner[:60]}' — это не {protocol} "
                        f"(ожидалось '{expect}...'); проверьте порт в клиенте/настройках",
                    )
                return True, f"{protocol}: {banner[:80]}"
            finally:
                writer.close()
                try:
                    await writer.wait_closed()
                except Exception:
                    pass

        def _probe_target(listen_host: str) -> str:
            """Turn a listen host into a dialable probe target.

            The wildcard binds all interfaces, so the loopback is probed; a
            malformed value (for example "0.0.0.") is normalized away too.
            """
            normalized, _warning = normalize_bind_host(listen_host)
            return normalized or "127.0.0.1"

        smtp_host, smtp_port = _host_port("smtp_host", "smtp_port", settings.smtp_host, settings.smtp_port)
        pop3_host, pop3_port = _host_port("pop3_host", "pop3_port", settings.pop3_host, settings.pop3_port)
        imap_host, imap_port = _host_port("imap_host", "imap_port", settings.imap_host, settings.imap_port)
        smtp_probe = _probe_target(smtp_host)
        pop3_probe = _probe_target(pop3_host)
        imap_probe = _probe_target(imap_host)
        smtp_ok, smtp_detail = await _probe(smtp_probe, smtp_port, "SMTP", "220")
        pop3_ok, pop3_detail = await _probe(pop3_probe, pop3_port, "POP3", "+OK")
        imap_ok, imap_detail = await _probe(imap_probe, imap_port, "IMAP", "* OK")
        result = {
            "smtp": {"ok": smtp_ok, "host": smtp_host, "probe": smtp_probe, "port": smtp_port, "detail": smtp_detail},
            "pop3": {"ok": pop3_ok, "host": pop3_host, "probe": pop3_probe, "port": pop3_port, "detail": pop3_detail},
            "imap": {"ok": imap_ok, "host": imap_host, "probe": imap_probe, "port": imap_port, "detail": imap_detail},
        }
        logger.log_event(
            "INFO", "web", "server_healthcheck",
            f"smtp={smtp_ok} pop3={pop3_ok} imap={imap_ok}",
        )
        return result

    @app.get("/api/llm/groups", dependencies=[Depends(require_token)])
    async def llm_groups(
        category: str | None = None,
        min_count: int = 1,
        severity_min: int = 0,
        since: str | None = None,
        until: str | None = None,
    ):
        if logger.engine is None:
            return {"groups": []}
        stmt = select(
            mail_llm_class.c.signature,
            mail_llm_class.c.category,
            func.count().label("cnt"),
            func.max(mail_llm_class.c.severity).label("max_severity"),
            func.max(mail_llm_class.c.ts).label("last_ts"),
            func.min(mail_llm_class.c.ts).label("first_ts"),
            func.max(mail_llm_class.c.uid).label("sample_uid"),
            func.max(mail_llm_class.c.mailbox).label("sample_mailbox"),
        )
        if category and category != "all":
            stmt = stmt.where(mail_llm_class.c.category == category.lower())
        if severity_min > 0:
            stmt = stmt.where(mail_llm_class.c.severity >= severity_min)
        if since:
            stmt = stmt.where(mail_llm_class.c.ts >= _parse_iso_naive(since))
        if until:
            stmt = stmt.where(mail_llm_class.c.ts <= _parse_iso_naive(until))
        stmt = (
            stmt.group_by(mail_llm_class.c.signature, mail_llm_class.c.category)
            .having(func.count() >= min_count)
            .order_by(func.max(mail_llm_class.c.severity).desc(), func.count().desc())
        )
        with logger.engine.connect() as conn:
            rows = conn.execute(stmt).mappings().all()
        groups = []
        for r in rows:
            sample_subj = r["signature"]
            try:
                raw = storage.get_message(str(r["sample_mailbox"]), int(r["sample_uid"]))
                if raw:
                    subj, _ = extract_subject_and_body(raw)
                    if subj:
                        sample_subj = subj
            except Exception:
                pass
            groups.append(
                {
                    "signature": r["signature"],
                    "category": r["category"],
                    "count": int(r["cnt"]),
                    "max_severity": int(r["max_severity"]),
                    "last_ts": r["last_ts"].isoformat() + "Z",
                    "first_ts": r["first_ts"].isoformat() + "Z",
                    "sample_subject": sample_subj,
                }
            )
        return {"groups": groups}

    @app.get("/api/llm/messages", dependencies=[Depends(require_token)])
    async def llm_messages(
        category: str | None = None,
        severity_min: int = 0,
        mailbox: str | None = None,
        signature: str | None = None,
    ):
        if logger.engine is None:
            return {"messages": []}
        stmt = select(mail_llm_class)
        if category and category != "all":
            stmt = stmt.where(mail_llm_class.c.category == category.lower())
        if severity_min > 0:
            stmt = stmt.where(mail_llm_class.c.severity >= severity_min)
        if mailbox:
            stmt = stmt.where(mail_llm_class.c.mailbox == mailbox.lower())
        if signature:
            stmt = stmt.where(mail_llm_class.c.signature == signature)
        stmt = stmt.order_by(mail_llm_class.c.ts.desc()).limit(200)
        with logger.engine.connect() as conn:
            rows = conn.execute(stmt).mappings().all()
        items = []
        for r in rows:
            subj = r["signature"]
            try:
                raw = storage.get_message(str(r["mailbox"]), int(r["uid"]))
                if raw:
                    extracted_subj, _ = extract_subject_and_body(raw)
                    if extracted_subj:
                        subj = extracted_subj
            except Exception:
                pass
            items.append(
                {
                    "id": r["id"],
                    "ts": r["ts"].isoformat() + "Z",
                    "uid": r["uid"],
                    "mailbox": r["mailbox"],
                    "subject": subj,
                    "category": r["category"],
                    "severity": int(r["severity"]),
                    "signature": r["signature"],
                    "summary": r["summary"] or "",
                    "model": r["model"] or "",
                }
            )
        return {"messages": items}

    @app.post("/api/llm/reclassify", dependencies=[Depends(require_token)])
    async def llm_reclassify(payload: dict | None = Body(default=None)):
        if logger.engine is None:
            return {"processed": 0, "updated": 0}
        body = payload or {}
        stmt = select(mail_llm_class).where(mail_llm_class.c.category == "unknown")
        if body.get("mailbox"):
            stmt = stmt.where(mail_llm_class.c.mailbox == str(body["mailbox"]).lower())
        if body.get("since"):
            stmt = stmt.where(mail_llm_class.c.ts >= _parse_iso_naive(str(body["since"])))

        with logger.engine.connect() as conn:
            rows = conn.execute(stmt).mappings().all()

        llm_cfg = supervisor.config.llm
        client = LlmClient(llm_cfg.base_url, llm_cfg.api_key, llm_cfg.model, llm_cfg.timeout_seconds)
        updated = 0
        for r in rows:
            raw = storage.get_message(str(r["mailbox"]), int(r["uid"]))
            if not raw:
                continue
            subj, text = extract_subject_and_body(raw)
            snippet = f"{subj}\n{text}".strip()[: llm_cfg.max_text_length]
            res = await client.classify(snippet)
            with logger.engine.begin() as conn:
                conn.execute(
                    mail_llm_class.update()
                    .where(mail_llm_class.c.id == r["id"])
                    .values(
                        ts=datetime.now(timezone.utc).replace(tzinfo=None),
                        category=res["category"],
                        severity=res["severity"],
                        signature=res["signature"],
                        summary=res["summary"],
                        model=res["model"],
                    )
                )
            if res["category"] != "unknown":
                updated += 1
        logger.log_event("INFO", "web", "llm_reclassify", f"processed={len(rows)} updated={updated}")
        return {"processed": len(rows), "updated": updated}

    @app.websocket("/ws/logs")
    async def ws_logs(websocket: WebSocket):
        token = websocket.headers.get("x-admin-token") or websocket.query_params.get("token")
        if not ws_token_ok(token):
            await websocket.close(code=1008)
            return
        await websocket.accept()
        loop = asyncio.get_running_loop()
        q: asyncio.Queue[dict] = asyncio.Queue()

        def on_event(wire: dict) -> None:
            loop.call_soon_threadsafe(q.put_nowait, wire)

        unsub = logger.add_ws_listener(on_event)
        try:
            recent, _ = logger.query_logs(limit=50)
            await websocket.send_json({"type": "snapshot", "items": list(reversed(recent))})
            while True:
                item = await q.get()
                await websocket.send_json({"type": "log", "record": item})
        except WebSocketDisconnect:
            pass
        finally:
            unsub()

    return app
