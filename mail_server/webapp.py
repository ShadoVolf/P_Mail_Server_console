"""FastAPI web application for P Mail Server Console."""

from __future__ import annotations

import asyncio
import hmac
import shutil
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi import Body, Depends, FastAPI, Header, HTTPException, Query, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import func, select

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
from mail_server.storage import MailStorage
from mail_server.supervisor import ServerConflictError, ServerSupervisor

APP_VERSION = "1.0.0"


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
) -> FastAPI:
    app = FastAPI(title="P Mail Server Console", version=APP_VERSION)
    boot_time = time.monotonic()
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
        """'db' (users table reachable), 'local' (admin password) or 'none'."""
        db = get_users_db()
        if db is not None and db.check_connection():
            return "db"
        if supervisor.config.webui.admin_password:
            return "local"
        return "none"

    def session_secret() -> str:
        return f"{supervisor.config.webui.admin_password}|{supervisor.config.database.url}"

    def require_token(x_admin_token: str | None = Header(default=None)) -> None:
        if auth_mode() == "none":
            return
        admin_pw = supervisor.config.webui.admin_password
        if admin_pw and x_admin_token == admin_pw:
            return
        if verify_session_token(x_admin_token, session_secret()) is not None:
            return
        raise HTTPException(status_code=401, detail="Unauthorized")

    def ws_token_ok(token: str | None) -> bool:
        if auth_mode() == "none":
            return True
        admin_pw = supervisor.config.webui.admin_password
        if admin_pw and token == admin_pw:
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
    async def auth_login(payload: dict):
        username = str(payload.get("username") or "").strip()
        password = str(payload.get("password") or "")
        mode = auth_mode()
        if mode == "db":
            user = get_users_db().authenticate(username, password)
            if user is None:
                logger.log_event("WARN", "web", "auth_failed", f"src=db user={username[:32].encode('ascii', 'backslashreplace').decode()}")
                raise HTTPException(status_code=401, detail="Invalid credentials or access denied")
            token = make_session_token(user["username"], user["role"], session_secret())
            logger.log_event(
                "INFO", "web", "auth_ok",
                f"src=db role_id={user['role_id']} user_len={len(user['username'])}",
            )
            return {"token": token, "username": user["username"], "role": user["role"], "mode": "db"}
        if mode == "local":
            # No users DB connection: authorize against webui.admin_login /
            # webui.admin_password from the local config.
            admin_cfg = supervisor.config.webui
            if (
                not username
                or username.lower() != admin_cfg.admin_login.lower()
                or not password
                or not admin_cfg.admin_password
                or not hmac.compare_digest(password, admin_cfg.admin_password)
            ):
                logger.log_event("WARN", "web", "auth_failed", "src=local")
                raise HTTPException(status_code=401, detail="Invalid credentials")
            token = make_session_token(admin_cfg.admin_login, "local-admin", session_secret())
            logger.log_event("INFO", "web", "auth_ok", "src=local")
            return {"token": token, "username": admin_cfg.admin_login, "role": "local-admin", "mode": "local"}
        # Authorization is not configured: keep the API open as before.
        return {"token": "", "username": "", "role": "", "mode": "none"}

    @app.get("/api/auth/me", dependencies=[Depends(require_token)])
    async def auth_me():
        mode = auth_mode()
        return {
            "mode": mode,
            "auth_required": mode != "none",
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
        for section in ("settings", "webui", "database", "llm", "archive"):
            if section in payload and isinstance(payload[section], dict):
                merged[section] = {**merged[section], **payload[section]}
        for secret_cleanup in (
            ("webui", "has_admin_password"),
            ("database", "has_url_password"),
            ("llm", "has_api_key"),
        ):
            merged[secret_cleanup[0]].pop(secret_cleanup[1], None)

        if merged["webui"].get("admin_password") == "***":
            merged["webui"]["admin_password"] = prev.webui.admin_password
        if merged["llm"].get("api_key") == "***":
            merged["llm"]["api_key"] = prev.llm.api_key
        prev_masked_url, _ = mask_db_url(prev.database.url)
        if merged["database"].get("url") == prev_masked_url:
            merged["database"]["url"] = prev.database.url
        try:
            nxt = build_config(merged)
        except ConfigError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        save_config_atomic(cfg_path, nxt)
        supervisor.apply_config(nxt)
        requires_restart = [
            f
            for f, old_v, new_v in (
                ("settings.smtp_host", prev.settings.smtp_host, nxt.settings.smtp_host),
                ("settings.smtp_port", prev.settings.smtp_port, nxt.settings.smtp_port),
                ("settings.pop3_host", prev.settings.pop3_host, nxt.settings.pop3_host),
                ("settings.pop3_port", prev.settings.pop3_port, nxt.settings.pop3_port),
                ("settings.storage_root", prev.settings.storage_root, nxt.settings.storage_root),
                ("webui.enabled", prev.webui.enabled, nxt.webui.enabled),
                ("webui.host", prev.webui.host, nxt.webui.host),
                ("webui.port", prev.webui.port, nxt.webui.port),
            )
            if old_v != new_v
        ]
        changed_fields = [
            f"{sec}.{k}"
            for sec in ("settings", "webui", "database", "llm", "archive")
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
        logger.log_event("INFO", "serve", "config_reloaded", "reloaded from disk")
        res = mask_config(nxt)
        res["requires_restart"] = [
            f
            for f, old_v, new_v in (
                ("settings.smtp_host", prev.settings.smtp_host, nxt.settings.smtp_host),
                ("settings.smtp_port", prev.settings.smtp_port, nxt.settings.smtp_port),
                ("settings.pop3_host", prev.settings.pop3_host, nxt.settings.pop3_host),
                ("settings.pop3_port", prev.settings.pop3_port, nxt.settings.pop3_port),
                ("webui.host", prev.webui.host, nxt.webui.host),
                ("webui.port", prev.webui.port, nxt.webui.port),
            )
            if old_v != new_v
        ]
        return res

    @app.get("/api/mailboxes", dependencies=[Depends(require_token)])
    async def get_mailboxes():
        items = []
        for box in supervisor.config.mailboxes:
            entries = storage.list_messages(box.login)
            items.append(
                {
                    "login": box.login,
                    "domain": box.domain,
                    "has_password": bool(box.password),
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
            f" added={len(report['added'])} remote={report['total_remote']}"
            f" seeded_from_users={report.get('seeded_from_users', 0)}",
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
        new_box = Mailbox(login=login, password=password, domain=domain)
        cfg_dict = config_to_dict(supervisor.config)
        cfg_dict["mailboxes"].append(
            {"login": new_box.login, "password": new_box.password, "domain": new_box.domain}
        )
        nxt = build_config(cfg_dict)
        save_config_atomic(cfg_path, nxt)
        supervisor.apply_config(nxt)
        storage.mailbox_dir(login)

        # Mirror the new mailbox into the external users DB (best effort):
        # the DB stays usable as a source for first start / migration.
        db_written = False
        users_db = get_users_db()
        if users_db is not None:
            try:
                db_written = users_db.upsert_mailbox(login, password, domain)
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
            "domain": domain,
            "has_password": bool(password),
            "letters": 0,
            "bytes": 0,
            "db_written": db_written,
        }
