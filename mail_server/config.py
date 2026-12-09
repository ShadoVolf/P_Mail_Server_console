"""Loading, parsing, validation, and atomic saving of config.json."""

from __future__ import annotations

import json
import os
import re
import threading
from dataclasses import asdict, dataclass, field
from pathlib import Path
from urllib.parse import urlparse

_ALERT_MIN_LEVELS = ("info", "warning", "error")
_ALERT_LLM_CATEGORIES = ("error", "warning")
_LOGIN_RE = re.compile(r"^[a-z0-9._-]+$")
_FORBIDDEN_LOGINS = {".", ".."}
_LOGIN_HINT = "allowed characters: a-z 0-9 . _ -"
_TIME_HHMM_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
_CONFIG_WRITE_LOCK = threading.Lock()


class ConfigError(Exception):
    """Raised when the configuration is missing, malformed or invalid."""


@dataclass(frozen=True)
class Mailbox:
    """One mailbox from the mailboxes list."""

    login: str
    password: str
    domain: str

    @property
    def address(self) -> str:
        return f"{self.login}@{self.domain}"

    @property
    def open(self) -> bool:
        return self.password == ""


@dataclass(frozen=True)
class ServerSettings:
    smtp_host: str = "127.0.0.1"
    smtp_port: int = 8025
    pop3_host: str = "127.0.0.1"
    pop3_port: int = 8110
    imap_host: str = "127.0.0.1"
    imap_port: int = 8143
    smtp_auth_required: bool = True
    pop3_auth_required: bool = True
    imap_auth_required: bool = True
    storage_root: str = "mail_storage"


@dataclass(frozen=True)
class WebUISettings:
    enabled: bool = True
    host: str = "127.0.0.1"
    port: int = 8080
    # Master switch for the login authorization: when false the console is
    # open (no login screen, no tokens).
    auth_enabled: bool = True
    admin_password: str = ""
    # Local login used when the users DB is unreachable.
    admin_login: str = "admin"


@dataclass(frozen=True)
class DatabaseSettings:
    enabled: bool = True
    url: str = "sqlite:///mail_server.db"
    connect_timeout_seconds: int = 5
    write_interval_seconds: int = 1


@dataclass(frozen=True)
class LlmSettings:
    enabled: bool = False
    base_url: str = "http://127.0.0.1:11434/v1"
    api_key: str = ""
    model: str = "qwen2.5:7b"
    timeout_seconds: int = 60
    max_text_length: int = 4000


@dataclass(frozen=True)
class AlertSettings:
    """Chat-bot alerting (RoketBot alert HTTP server, POST /alert).

    ``min_level`` filters the server's own log events (info | warning |
    error); ``llm_categories`` selects which LLM classification results are
    forwarded; ``llm_min_severity`` (0-5) filters them by severity.
    """

    enabled: bool = False
    url: str = "http://127.0.0.1:8085/alert"
    token: str = ""
    source: str = "P Mail Server"
    min_level: str = "warning"
    llm_categories: tuple[str, ...] = ("error", "warning")
    llm_min_severity: int = 0
    timeout_seconds: int = 10
    retries: int = 2
    dedup_seconds: int = 300
    rate_limit_per_minute: int = 30


@dataclass(frozen=True)
class ArchiveSettings:
    root: str = "archives"
    auto_daily_time: str = "03:00"
    retention_days: int = 90


@dataclass(frozen=True)
class Config:
    """Validated configuration: settings plus mailboxes and extension sections."""

    settings: ServerSettings = field(default_factory=ServerSettings)
    mailboxes: tuple[Mailbox, ...] = ()
    webui: WebUISettings = field(default_factory=WebUISettings)
    database: DatabaseSettings = field(default_factory=DatabaseSettings)
    llm: LlmSettings = field(default_factory=LlmSettings)
    alert: AlertSettings = field(default_factory=AlertSettings)
    archive: ArchiveSettings = field(default_factory=ArchiveSettings)

    def mailbox(self, login: str) -> Mailbox | None:
        wanted = login.lower()
        for box in self.mailboxes:
            if box.login == wanted:
                return box
        return None


def _require_str(value: object, what: str, allow_empty: bool = False) -> str:
    if not isinstance(value, str):
        raise ConfigError(f"{what} must be a string")
    if not allow_empty and not value:
        raise ConfigError(f"{what} must not be empty")
    return value


def _require_bool(value: object, what: str) -> bool:
    if not isinstance(value, bool):
        raise ConfigError(f"{what} must be true or false")
    return value


def _require_port(value: object, what: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ConfigError(f"{what} must be an integer between 1 and 65535")
    if not 1 <= value <= 65535:
        raise ConfigError(f"{what} must be between 1 and 65535, got {value}")
    return value


def _require_int(value: object, what: str, minimum: int = 1) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ConfigError(f"{what} must be an integer >= {minimum}")
    if value < minimum:
        raise ConfigError(f"{what} must be >= {minimum}, got {value}")
    return value


def validate_login(raw_login: object, label: str = "login") -> str:
    if not isinstance(raw_login, str):
        raise ConfigError(f"{label} must be a string")
    login = raw_login.lower()
    if not login:
        raise ConfigError(f"{label} must not be empty")
    if login in _FORBIDDEN_LOGINS:
        raise ConfigError(f"{label} '{raw_login}' is not allowed")
    if not _LOGIN_RE.fullmatch(login):
        raise ConfigError(f"{label} '{raw_login}' is invalid; {_LOGIN_HINT}")
    return login


def _build_settings(data: dict) -> ServerSettings:
    raw = data.get("settings", {})
    if not isinstance(raw, dict):
        raise ConfigError("settings must be an object")
    kwargs: dict = {}
    for key in ("smtp_host", "pop3_host", "imap_host", "storage_root"):
        if key in raw:
            kwargs[key] = _require_str(raw[key], f"settings.{key}")
    for key in ("smtp_port", "pop3_port", "imap_port"):
        if key in raw:
            kwargs[key] = _require_port(raw[key], f"settings.{key}")
    for key in ("smtp_auth_required", "pop3_auth_required", "imap_auth_required"):
        if key in raw:
            kwargs[key] = _require_bool(raw[key], f"settings.{key}")
    return ServerSettings(**kwargs)


def _build_mailboxes(data: dict) -> tuple[Mailbox, ...]:
    raw_list = data.get("mailboxes")
    if raw_list is None:
        raise ConfigError("mailboxes is required (array of mailbox objects)")
    if not isinstance(raw_list, list):
        raise ConfigError("mailboxes must be an array")
    boxes: list[Mailbox] = []
    seen: set[str] = set()
    for index, item in enumerate(raw_list):
        if not isinstance(item, dict):
            raise ConfigError(f"mailboxes[{index}] must be an object")
        login = validate_login(item.get("login"), f"mailboxes[{index}].login")
        if login in seen:
            raise ConfigError(f"duplicate mailbox login: '{login}'")
        seen.add(login)
        password = _require_str(item.get("password", ""), f"mailboxes[{index}].password", allow_empty=True)
        domain = _require_str(item.get("domain", "local"), f"mailboxes[{index}].domain")
        boxes.append(Mailbox(login=login, password=password, domain=domain))
    return tuple(boxes)


def _build_webui(data: dict) -> WebUISettings:
    raw = data.get("webui", {})
    if not isinstance(raw, dict):
        raise ConfigError("webui must be an object")
    kwargs: dict = {}
    if "enabled" in raw:
        kwargs["enabled"] = _require_bool(raw["enabled"], "webui.enabled")
    if "auth_enabled" in raw:
        kwargs["auth_enabled"] = _require_bool(raw["auth_enabled"], "webui.auth_enabled")
    if "host" in raw:
        kwargs["host"] = _require_str(raw["host"], "webui.host")
    if "port" in raw:
        kwargs["port"] = _require_port(raw["port"], "webui.port")
    if "admin_password" in raw:
        kwargs["admin_password"] = _require_str(raw["admin_password"], "webui.admin_password", allow_empty=True)
    if "admin_login" in raw:
        kwargs["admin_login"] = _require_str(raw["admin_login"], "webui.admin_login", allow_empty=True) or "admin"
    return WebUISettings(**kwargs)


def _build_database(data: dict) -> DatabaseSettings:
    raw = data.get("database", {})
    if not isinstance(raw, dict):
        raise ConfigError("database must be an object")
    kwargs: dict = {}
    if "enabled" in raw:
        kwargs["enabled"] = _require_bool(raw["enabled"], "database.enabled")
    if "url" in raw:
        kwargs["url"] = _require_str(raw["url"], "database.url", allow_empty=True)
    if "connect_timeout_seconds" in raw:
        kwargs["connect_timeout_seconds"] = _require_int(
            raw["connect_timeout_seconds"], "database.connect_timeout_seconds", 1
        )
    if "write_interval_seconds" in raw:
        kwargs["write_interval_seconds"] = _require_int(
            raw["write_interval_seconds"], "database.write_interval_seconds", 1
        )
    return DatabaseSettings(**kwargs)


def _build_llm(data: dict) -> LlmSettings:
    raw = data.get("llm", {})
    if not isinstance(raw, dict):
        raise ConfigError("llm must be an object")
    kwargs: dict = {}
    if "enabled" in raw:
        kwargs["enabled"] = _require_bool(raw["enabled"], "llm.enabled")
    if "base_url" in raw:
        kwargs["base_url"] = _require_str(raw["base_url"], "llm.base_url")
    if "api_key" in raw:
        kwargs["api_key"] = _require_str(raw["api_key"], "llm.api_key", allow_empty=True)
    if "model" in raw:
        kwargs["model"] = _require_str(raw["model"], "llm.model")
    if "timeout_seconds" in raw:
        kwargs["timeout_seconds"] = _require_int(raw["timeout_seconds"], "llm.timeout_seconds", 1)
    if "max_text_length" in raw:
        kwargs["max_text_length"] = _require_int(raw["max_text_length"], "llm.max_text_length", 100)
    return LlmSettings(**kwargs)


def _build_alert(data: dict) -> AlertSettings:
    raw = data.get("alert", {})
    if not isinstance(raw, dict):
        raise ConfigError("alert must be an object")
    kwargs: dict = {}
    if "enabled" in raw:
        kwargs["enabled"] = _require_bool(raw["enabled"], "alert.enabled")
    if "url" in raw:
        url = _require_str(raw["url"], "alert.url")
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise ConfigError("alert.url must be an absolute http(s) URL, e.g. http://host:8085/alert")
        kwargs["url"] = url
    if "token" in raw:
        kwargs["token"] = _require_str(raw["token"], "alert.token", allow_empty=True)
    if "source" in raw:
        kwargs["source"] = _require_str(raw["source"], "alert.source")
    if "min_level" in raw:
        val = _require_str(raw["min_level"], "alert.min_level").lower()
        if val not in _ALERT_MIN_LEVELS:
            raise ConfigError(
                f"alert.min_level must be one of: {', '.join(_ALERT_MIN_LEVELS)}"
            )
        kwargs["min_level"] = val
    if "llm_categories" in raw:
        raw_cats = raw["llm_categories"]
        # list from config.json, tuple from config_to_dict() in the web UI
        if not isinstance(raw_cats, (list, tuple)) or not all(isinstance(c, str) for c in raw_cats):
            raise ConfigError("alert.llm_categories must be an array of strings")
        cats = tuple(dict.fromkeys(c.strip().lower() for c in raw_cats if c.strip()))
        unknown = [c for c in cats if c not in _ALERT_LLM_CATEGORIES]
        if unknown:
            raise ConfigError(
                f"alert.llm_categories accepts only: {', '.join(_ALERT_LLM_CATEGORIES)}; got {', '.join(unknown)}"
            )
        kwargs["llm_categories"] = cats
    if "llm_min_severity" in raw:
        val = _require_int(raw["llm_min_severity"], "alert.llm_min_severity", 0)
        if val > 5:
            raise ConfigError("alert.llm_min_severity must be between 0 and 5")
        kwargs["llm_min_severity"] = val
    if "timeout_seconds" in raw:
        kwargs["timeout_seconds"] = _require_int(raw["timeout_seconds"], "alert.timeout_seconds", 1)
    if "retries" in raw:
        kwargs["retries"] = _require_int(raw["retries"], "alert.retries", 0)
    if "dedup_seconds" in raw:
        kwargs["dedup_seconds"] = _require_int(raw["dedup_seconds"], "alert.dedup_seconds", 0)
    if "rate_limit_per_minute" in raw:
        kwargs["rate_limit_per_minute"] = _require_int(
            raw["rate_limit_per_minute"], "alert.rate_limit_per_minute", 1
        )
    return AlertSettings(**kwargs)


def _build_archive(data: dict) -> ArchiveSettings:
    raw = data.get("archive", {})
    if not isinstance(raw, dict):
        raise ConfigError("archive must be an object")
    kwargs: dict = {}
    if "root" in raw:
        kwargs["root"] = _require_str(raw["root"], "archive.root")
    if "auto_daily_time" in raw:
        val = _require_str(raw["auto_daily_time"], "archive.auto_daily_time", allow_empty=True)
        if val and not _TIME_HHMM_RE.fullmatch(val):
            raise ConfigError("archive.auto_daily_time must match HH:MM (00:00-23:59)")
        kwargs["auto_daily_time"] = val
    if "retention_days" in raw:
        kwargs["retention_days"] = _require_int(raw["retention_days"], "archive.retention_days", 0)
    return ArchiveSettings(**kwargs)


def build_config(data: dict) -> Config:
    if not isinstance(data, dict):
        raise ConfigError("configuration root must be an object")
    return Config(
        settings=_build_settings(data),
        mailboxes=_build_mailboxes(data),
        webui=_build_webui(data),
        database=_build_database(data),
        llm=_build_llm(data),
        alert=_build_alert(data),
        archive=_build_archive(data),
    )


def load_config(path: str) -> Config:
    try:
        text = Path(path).read_text(encoding="utf-8")
    except FileNotFoundError:
        raise ConfigError(f"config file not found: {path}") from None
    except OSError as exc:
        raise ConfigError(f"cannot read config file {path}: {exc}") from None
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ConfigError(f"invalid JSON in {path}: {exc.msg} (line {exc.lineno})") from None
    return build_config(data)


def config_to_dict(cfg: Config) -> dict:
    return {
        "settings": asdict(cfg.settings),
        "mailboxes": [asdict(m) for m in cfg.mailboxes],
        "webui": asdict(cfg.webui),
        "database": asdict(cfg.database),
        "llm": asdict(cfg.llm),
        "alert": asdict(cfg.alert),
        "archive": asdict(cfg.archive),
    }


def save_config_atomic(path: str | Path, cfg: Config) -> None:
    target = Path(path)
    payload = json.dumps(config_to_dict(cfg), indent=2, ensure_ascii=False) + "\n"
    with _CONFIG_WRITE_LOCK:
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(f".{target.name}.tmp.{os.getpid()}")
        tmp.write_text(payload, encoding="utf-8")
        os.replace(tmp, target)


def mask_db_url(url: str) -> tuple[str, bool]:
    m = re.match(r"^([a-zA-Z0-9+._-]+://[^:/]+:)([^@]+)(@.+)$", url)
    if m:
        return f"{m.group(1)}***{m.group(3)}", True
    return url, False


def mask_config(cfg: Config) -> dict:
    masked_url, has_url_pw = mask_db_url(cfg.database.url)
    return {
        "settings": asdict(cfg.settings),
        "webui": {
            "enabled": cfg.webui.enabled,
            "auth_enabled": cfg.webui.auth_enabled,
            "host": cfg.webui.host,
            "port": cfg.webui.port,
            "admin_password": "***" if cfg.webui.admin_password else "",
            "has_admin_password": bool(cfg.webui.admin_password),
            "admin_login": cfg.webui.admin_login,
        },
        "database": {
            "enabled": cfg.database.enabled,
            "url": masked_url,
            "has_url_password": has_url_pw,
            "connect_timeout_seconds": cfg.database.connect_timeout_seconds,
            "write_interval_seconds": cfg.database.write_interval_seconds,
        },
        "llm": {
            "enabled": cfg.llm.enabled,
            "base_url": cfg.llm.base_url,
            "api_key": "***" if cfg.llm.api_key else "",
            "has_api_key": bool(cfg.llm.api_key),
            "model": cfg.llm.model,
            "timeout_seconds": cfg.llm.timeout_seconds,
            "max_text_length": cfg.llm.max_text_length,
        },
        "alert": {
            "enabled": cfg.alert.enabled,
            "url": cfg.alert.url,
            "token": "***" if cfg.alert.token else "",
            "has_token": bool(cfg.alert.token),
            "source": cfg.alert.source,
            "min_level": cfg.alert.min_level,
            "llm_categories": list(cfg.alert.llm_categories),
            "llm_min_severity": cfg.alert.llm_min_severity,
            "timeout_seconds": cfg.alert.timeout_seconds,
            "retries": cfg.alert.retries,
            "dedup_seconds": cfg.alert.dedup_seconds,
            "rate_limit_per_minute": cfg.alert.rate_limit_per_minute,
        },
        "archive": asdict(cfg.archive),
    }
