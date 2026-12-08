"""FastAPI web application for P Mail Server Console."""

from __future__ import annotations

import asyncio
import hmac
import shutil
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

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
from mail_server.storage import MailStorage
from mail_server.supervisor import ServerConflictError, ServerSupervisor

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
