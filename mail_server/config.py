"""Loading, parsing and validation of config.json (step 2).

Public API:
    ConfigError     -- any configuration problem (missing file, invalid
                       JSON, invalid value); the server must not start
                       when this error is raised
    Mailbox         -- one mailbox: login, password, domain
    ServerSettings  -- seven settings with defaults (PLAN.md, section 4.2)
    Config          -- settings plus mailboxes, case-insensitive lookup
    build_config()  -- validate an already parsed dict and build a Config
    load_config()   -- read a JSON file and build a Config from it

Validation rules follow section 4.2 of PLAN.md. All error messages
produced by this module are ASCII-only, so the console output of the
server stays ASCII whatever happens.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path

_LOGIN_RE = re.compile(r"^[a-z0-9._-]+$")

# Logins that are unsafe as directory names.
_FORBIDDEN_LOGINS = {".", ".."}

_LOGIN_HINT = "allowed characters: a-z 0-9 . _ -"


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
        """Full address of the mailbox: login@domain."""
        return f"{self.login}@{self.domain}"

    @property
    def open(self) -> bool:
        """True when the mailbox has no password (empty string)."""
        return self.password == ""


@dataclass(frozen=True)
class ServerSettings:
    """Server settings; defaults from PLAN.md section 4.2."""

    smtp_host: str = "127.0.0.1"
    smtp_port: int = 8025
    pop3_host: str = "127.0.0.1"
    pop3_port: int = 8110
    smtp_auth_required: bool = True
    pop3_auth_required: bool = True
    storage_root: str = "mail_storage"


@dataclass(frozen=True)
class Config:
    """Validated configuration: settings plus mailboxes."""

    settings: ServerSettings = field(default_factory=ServerSettings)
    mailboxes: tuple[Mailbox, ...] = ()

    def mailbox(self, login: str) -> Mailbox | None:
        """Find a mailbox by login (case-insensitive); None when absent."""
        wanted = login.lower()
        for box in self.mailboxes:
            if box.login == wanted:
                return box
        return None


def _require_str(value: object, what: str) -> str:
    if not isinstance(value, str):
        raise ConfigError(f"{what} must be a string")
    if not value:
        raise ConfigError(f"{what} must not be empty")
    return value


def _require_port(value: object, what: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ConfigError(f"{what} must be an integer between 1 and 65535")
    if not 1 <= value <= 65535:
        raise ConfigError(f"{what} must be between 1 and 65535, got {value}")
    return value


def _build_settings(data: dict) -> ServerSettings:
    raw = data.get("settings", {})
    if not isinstance(raw, dict):
        raise ConfigError("settings must be an object")

    kwargs: dict = {}
    for key in ("smtp_host", "pop3_host", "storage_root"):
        if key in raw:
            kwargs[key] = _require_str(raw[key], f"settings.{key}")
    for key in ("smtp_port", "pop3_port"):
        if key in raw:
            kwargs[key] = _require_port(raw[key], f"settings.{key}")
    for key in ("smtp_auth_required", "pop3_auth_required"):
        if key in raw:
            if not isinstance(raw[key], bool):
                raise ConfigError(f"settings.{key} must be true or false")
            kwargs[key] = raw[key]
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

        raw_login = item.get("login")
        if not isinstance(raw_login, str):
            raise ConfigError(f"mailboxes[{index}].login must be a string")
        login = raw_login.lower()
        if not login:
            raise ConfigError(f"mailboxes[{index}].login must not be empty")
        if login in _FORBIDDEN_LOGINS:
            raise ConfigError(f"mailboxes[{index}].login '{raw_login}' is not allowed")
        if not _LOGIN_RE.fullmatch(login):
            raise ConfigError(
                f"mailboxes[{index}].login '{raw_login}' is invalid; {_LOGIN_HINT}"
            )
        if login in seen:
            raise ConfigError(f"duplicate mailbox login: '{login}'")
        seen.add(login)

        password = item.get("password", "")
        if not isinstance(password, str):
            raise ConfigError(f"mailboxes[{index}].password must be a string")

        domain = item.get("domain", "local")
        if not isinstance(domain, str) or not domain:
            raise ConfigError(
                f"mailboxes[{index}].domain must be a non-empty string"
            )

        boxes.append(Mailbox(login=login, password=password, domain=domain))

    return tuple(boxes)


def build_config(data: dict) -> Config:
    """Validate a parsed configuration dict and build a Config."""
    if not isinstance(data, dict):
        raise ConfigError("configuration root must be an object")
    settings = _build_settings(data)
    mailboxes = _build_mailboxes(data)
    return Config(settings=settings, mailboxes=mailboxes)


def load_config(path: str) -> Config:
    """Read a JSON configuration file and build a Config from it."""
    try:
        text = Path(path).read_text(encoding="utf-8")
    except FileNotFoundError:
        raise ConfigError(f"config file not found: {path}") from None
    except OSError as exc:
        raise ConfigError(f"cannot read config file {path}: {exc}") from None
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ConfigError(
            f"invalid JSON in {path}: {exc.msg} (line {exc.lineno})"
        ) from None
    return build_config(data)
