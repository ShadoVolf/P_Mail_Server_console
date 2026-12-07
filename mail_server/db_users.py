"""Access to the external MySQL users DB (tables `пользователи`, `users_roles_*`).

The external DB is used only as a source for two things:

1. Mailboxes: the dedicated `mail_server_mailboxes` table (created
   automatically; structure: имя ящика / функция / домен / пароль /
   описание). Importing rows from `пользователи` happens ONLY on explicit
   request (POST /api/mailboxes/import-users). Day-to-day operation always
   uses the local config.
2. Web console authorization: users are authenticated against `пользователи`;
   access is granted when their Role references a `users_roles_id` row named
   "Администратор", or when their role has a `users_roles_data` row with
   Name = "P_Mail_Server" and Status = 1.

Connection problems degrade gracefully: every method returns "no connection"
instead of raising, so the server keeps working with local data.
"""

from __future__ import annotations

import dataclasses
import threading
import time
from datetime import datetime, timezone

from sqlalchemy import MetaData, Table, Column, DateTime, Integer, String, create_engine, func, inspect as sa_inspect, or_, select
from sqlalchemy.engine import Engine

from mail_server import console
from mail_server.config import Mailbox, validate_login

DEFAULT_DOMAIN = "example.local"

# Dedicated table for mailbox loading (NOT `пользователи`). Structure per the
# requirements: имя ящика (login) / функция (func) / домен (domain) / пароль
# (password) / описание (description); service columns are kept as well.
# Auto-created on first sync; existing tables get the new func / description
# columns through ALTER TABLE. Import from `пользователи` runs only on
# explicit request.
MAILBOXES_TABLE = "mail_server_mailboxes"

# Authorization: allowed roles and the per-role web permission.
ADMIN_ROLE_NAME = "Администратор"
WEB_PERMISSION_NAME = "P_Mail_Server"

metadata = MetaData()

# Only the columns this module needs are declared; the physical tables keep
# their full production schema (MyISAM, cp1251). SQLAlchemy quotes the
# Cyrillic table names automatically.
users_table = Table(
    "пользователи",
    metadata,
    Column("ID", Integer, primary_key=True, autoincrement=True),
    Column("Name", String(30)),
    Column("Password", String(30)),
    Column("Email_pass", String(20)),
    Column("morion_email", String(150)),
    Column("Role", Integer),
)

roles_id_table = Table(
    "users_roles_id",
    metadata,
    Column("ID", Integer, primary_key=True, autoincrement=True),
    Column("Name", String(50)),
)

roles_data_table = Table(
    "users_roles_data",
    metadata,
    Column("ID", Integer, primary_key=True, autoincrement=True),
    Column("Role_ID", Integer),
    Column("Name", String(100)),
    Column("Status", Integer),
)

# Own metadata: this table is created by the server (unlike the users tables,
# which already exist in the production DB).
mailboxes_metadata = MetaData()

mailboxes_table = Table(
    MAILBOXES_TABLE,
    mailboxes_metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("login", String(64), nullable=False, unique=True),          # имя ящика
    Column("func", String(100)),                                        # функция ящика
    Column("domain", String(100), nullable=False, server_default="example.local"),
    Column("password", String(64)),
    Column("description", String(255)),                                 # описание
    Column("email", String(150)),
    Column("enabled", Integer, nullable=False, server_default="1"),
    Column("created_at", DateTime),
    Column("source", String(16), server_default="web"),  # web | import
    mysql_engine="MyISAM",
    mysql_charset="cp1251",
)

CHECK_INTERVAL_SECONDS = 30.0


def _quote_ident(engine: Engine, name: str) -> str:
    """Dialect-aware identifier quoting for hand-written ALTER statements."""
    if engine.dialect.name in ("mysql", "mariadb"):
        return f"`{name}`"
    return f'"{name}"'


class UsersDb:
    """Read-only access to the users DB with cached health state."""

    def __init__(self, url: str, connect_timeout: int = 5) -> None:
        self.url = url
        self.connect_timeout = max(1, int(connect_timeout))
        self.healthy = False
        self.reason = ""
        self._engine: Engine | None = None
        self._lock = threading.Lock()
        self._last_check = 0.0

    # ------------------------------------------------------------------ #
    # Connection handling
    # ------------------------------------------------------------------ #

    @staticmethod
    def _prepare_url(url: str) -> str:
        # The users tables use cp1251; ask the driver for the matching
        # connection charset unless the URL already specifies one.
        if url.startswith("mysql") and "charset=" not in url:
            url += ("&" if "?" in url else "?") + "charset=cp1251"
        return url

    def _get_engine(self) -> Engine | None:
        with self._lock:
            if self._engine is not None:
                return self._engine
            try:
                kwargs: dict = {"pool_pre_ping": True, "future": True}
                if self.url.startswith("mysql"):
                    kwargs["connect_args"] = {"connection_timeout": self.connect_timeout}
                self._engine = create_engine(self._prepare_url(self.url), **kwargs)
                return self._engine
            except Exception as exc:
                self._engine = None
                self.reason = str(exc)
                return None

    def check_connection(self, force: bool = False) -> bool:
        """True when the users table is reachable. Result cached for 30 s."""
        now = time.monotonic()
        if not force and self.healthy and now - self._last_check < CHECK_INTERVAL_SECONDS:
            return True
        self._last_check = now
        engine = self._get_engine()
        if engine is None:
            self.healthy = False
            return False
        try:
            with engine.connect() as conn:
                conn.execute(select(users_table.c.ID).limit(1))
            self.healthy = True
            self.reason = ""
            return True
        except Exception as exc:
            self.healthy = False
            self.reason = str(exc)
            return False

    # ------------------------------------------------------------------ #
    # Mailboxes (dedicated table `mail_server_mailboxes`)
    # ------------------------------------------------------------------ #

    @staticmethod
    def _derive_login_domain(name: str, email: str) -> tuple[str, str] | None:
        name = (name or "").strip()
        email = (email or "").strip()
        local_part, domain_part = "", ""
        if email and "@" in email:
            local_part, domain_part = email.split("@", 1)
        login = None
        for candidate in (name.lower(), local_part.lower()):
            if not candidate:
                continue
            try:
                login = validate_login(candidate)
                break
            except Exception:
                continue
        if login is None:
            return None
        domain = (domain_part or DEFAULT_DOMAIN).strip().lower() or DEFAULT_DOMAIN
        return login, domain

    def ensure_mailboxes_table(self) -> bool:
        """Create the dedicated mailboxes table when it does not exist yet.

        Existing tables created by older versions are migrated in place:
        missing `func` / `description` columns are added with ALTER TABLE.
        """
        if not self.check_connection():
            return False
        try:
            engine = self._get_engine()
            mailboxes_metadata.create_all(engine)
            with engine.connect() as conn:
                existing = {c["name"] for c in sa_inspect(conn).get_columns(MAILBOXES_TABLE)}
            missing: list[tuple[str, str]] = []
            if "func" not in existing:
                missing.append(("func", "VARCHAR(100)"))
            if "description" not in existing:
                missing.append(("description", "VARCHAR(255)"))
            if missing:
                qt = _quote_ident(engine, MAILBOXES_TABLE)
                with engine.begin() as conn:
                    for col, coltype in missing:
                        conn.exec_driver_sql(
                            f"ALTER TABLE {qt} ADD COLUMN {_quote_ident(engine, col)} {coltype}"
                        )
                console.log(
                    f"db: {MAILBOXES_TABLE} migrated: added columns "
                    + ", ".join(col for col, _ in missing)
                )
            return True
        except Exception as exc:
            self.reason = str(exc)
            console.warn(f"db: cannot ensure {MAILBOXES_TABLE} ({self.reason[:80]})")
            return False

    def import_from_users(self) -> dict:
        """On-request import: add rows from `пользователи` missing in the table.

        Runs only when the operator asks for it (button / API call).
        `Name` / `morion_email` become login / domain, `Email_pass` becomes
        the password (source = 'import'). Rows whose login already exists are
        skipped. Returns a report dict.
        """
        engine = self._get_engine()
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        report: dict = {
            "added": [],
            "skipped_existing": 0,
            "skipped_invalid": 0,
            "total_users": 0,
        }
        with engine.begin() as conn:
            existing = {row[0] for row in conn.execute(select(mailboxes_table.c.login))}
            rows = conn.execute(
                select(users_table.c.Name, users_table.c.morion_email, users_table.c.Email_pass)
            ).mappings().all()
            report["total_users"] = len(rows)
            seen: set[str] = set()
            for row in rows:
                derived = self._derive_login_domain(row["Name"] or "", row["morion_email"] or "")
                if derived is None:
                    report["skipped_invalid"] += 1
                    continue
                login, domain = derived
                if login in existing or login in seen:
                    report["skipped_existing"] += 1
                    continue
                seen.add(login)
                email = (row["morion_email"] or "").strip()
                conn.execute(
                    mailboxes_table.insert().values(
                        login=login,
                        domain=domain,
                        password=(row["Email_pass"] or "").strip() or None,
                        email=email or None,
                        enabled=1,
                        created_at=now,
                        source="import",
                    )
                )
                report["added"].append({"login": login, "domain": domain, "email": email})
        if report["added"]:
            console.log(
                f"db: import from 'пользователи' into {MAILBOXES_TABLE}: "
                f"{len(report['added'])} rows (on request)"
            )
        return report

    def fetch_mailboxes(self) -> tuple[list[dict], int]:
        """Return (mailboxes, skipped) from the dedicated mailboxes table."""
        if not self.check_connection():
            return [], 0
        stmt = select(
            mailboxes_table.c.login,
            mailboxes_table.c.func,
            mailboxes_table.c.domain,
            mailboxes_table.c.password,
            mailboxes_table.c.description,
            mailboxes_table.c.email,
        ).where(or_(mailboxes_table.c.enabled.is_(None), mailboxes_table.c.enabled != 0))
        boxes: list[dict] = []
        skipped = 0
        seen: set[str] = set()
        try:
            with self._get_engine().connect() as conn:
                rows = conn.execute(stmt).mappings().all()
        except Exception as exc:
            self.healthy = False
            self.reason = str(exc)
            console.warn(f"db: mailboxes read failed ({self.reason[:80]})")
            return [], 0
        for row in rows:
            login_raw = (row["login"] or "").strip()
            try:
                login = validate_login(login_raw)
            except Exception:
                skipped += 1
                continue
            if login in seen:
                skipped += 1
                continue
            seen.add(login)
            boxes.append(
                {
                    "login": login,
                    "func": (row["func"] or "").strip(),
                    "domain": (row["domain"] or DEFAULT_DOMAIN).strip().lower() or DEFAULT_DOMAIN,
                    "password": (row["password"] or "").strip(),
                    "description": (row["description"] or "").strip(),
                    "email": (row["email"] or "").strip(),
                }
            )
        return boxes, skipped

    def fetch_table_rows(self, limit: int = 500) -> list[dict]:
        """Rows of the mailboxes table for the web UI viewer."""
        stmt = (
            select(
                mailboxes_table.c.id,
                mailboxes_table.c.login,
                mailboxes_table.c.func,
                mailboxes_table.c.domain,
                mailboxes_table.c.password,
                mailboxes_table.c.description,
                mailboxes_table.c.email,
                mailboxes_table.c.enabled,
                mailboxes_table.c.created_at,
                mailboxes_table.c.source,
            )
            .order_by(mailboxes_table.c.id.asc())
            .limit(max(1, min(int(limit), 1000)))
        )
        with self._get_engine().connect() as conn:
            rows = conn.execute(stmt).mappings().all()
        items = []
        for r in rows:
            created = r["created_at"]
            items.append(
                {
                    "id": int(r["id"]),
                    "login": r["login"] or "",
                    "func": r["func"] or "",
                    "domain": r["domain"] or "",
                    "password": r["password"] or "",
                    "description": r["description"] or "",
                    "email": r["email"] or "",
                    "enabled": bool(r["enabled"] is None or r["enabled"] != 0),
                    "created_at": created.isoformat() + "Z" if isinstance(created, datetime) else str(created or ""),
                    "source": r["source"] or "",
                }
            )
        return items

    def upsert_mailbox(
        self,
        login: str,
        password: str,
        domain: str,
        func: str = "",
        description: str = "",
    ) -> bool:
        """Insert the mailbox into the dedicated table when it does not exist.

        New mailboxes are added here with their функция / описание. When the
        login already exists the row is kept, but non-empty func / description
        values update the existing row. Returns True when a row was inserted,
        False when the login already existed. Raises on database errors;
        callers must handle them.
        """
        if not self.ensure_mailboxes_table():
            raise RuntimeError(self.reason or "users db unavailable")
        engine = self._get_engine()
        stmt = select(mailboxes_table.c.id).where(mailboxes_table.c.login == login).limit(1)
        with engine.begin() as conn:
            existing = conn.execute(stmt).first()
            if existing is not None:
                updates = {k: v for k, v in {"func": func, "description": description}.items() if v}
                if updates:
                    conn.execute(
                        mailboxes_table.update().where(mailboxes_table.c.login == login).values(**updates)
                    )
                return False
            conn.execute(
                mailboxes_table.insert().values(
                    login=login,
                    func=func or None,
                    domain=domain,
                    password=password or None,
                    description=description or None,
                    email=f"{login}@{domain}",
                    enabled=1,
                    created_at=datetime.now(timezone.utc).replace(tzinfo=None),
                    source="web",
                )
            )
        return True

    # ------------------------------------------------------------------ #
    # Authorization
    # ------------------------------------------------------------------ #

    def _role_name(self, conn, role_id: int) -> str:
        name = conn.execute(
            select(roles_id_table.c.Name).where(roles_id_table.c.ID == int(role_id))
        ).scalar()
        return (name or "").strip()

    def _has_web_permission(self, conn, role_id: int) -> bool:
        """True when the role has a users_roles_data row P_Mail_Server / Status = 1."""
        row = conn.execute(
            select(roles_data_table.c.ID).where(
                roles_data_table.c.Role_ID == int(role_id),
                roles_data_table.c.Status == 1,
                func.lower(roles_data_table.c.Name) == WEB_PERMISSION_NAME.lower(),
            ).limit(1)
        ).first()
        return row is not None

    def _role_allowed(self, conn, role_id: int) -> bool:
        """Access rules: role «Администратор» or P_Mail_Server permission.

        Allowed users are those whose `пользователи`.Role references a
        `users_roles_id` row named "Администратор", OR whose role has a
        `users_roles_data` row with Name = "P_Mail_Server" and Status = 1.
        """
        if role_id is None:
            return False
        role_name = self._role_name(conn, role_id)
        if role_name.lower() == ADMIN_ROLE_NAME.lower():
            return True
        return self._has_web_permission(conn, role_id)

    def authenticate(self, username: str, password: str) -> dict | None:
        """Check credentials against `пользователи`.

        The login matches Name or morion_email; the password matches the
        Password or Email_pass column. Access is granted only to users with
        the «Администратор» role or with the P_Mail_Server permission
        (users_roles_data: Name = "P_Mail_Server", Status = 1).
        """
        console.log(f"db: auth start user={username!r} pwd_len={len(password or '')}")
        if not self.check_connection():
            console.warn(
                f"db: auth abort - no connection "
                f"(healthy={self.healthy} reason={self.reason!r})"
            )
            return None
        username = (username or "").strip()
        if not username:
            console.warn("db: auth abort - empty username")
            return None
        engine = self._get_engine()
        stmt = (
            select(
                users_table.c.Name,
                users_table.c.Password,
                users_table.c.Email_pass,
                users_table.c.Role,
                users_table.c.morion_email,
            )
            .where(
                or_(
                    func.lower(users_table.c.Name) == username.lower(),
                    func.lower(users_table.c.morion_email) == username.lower(),
                )
            )
            .limit(1)
        )
        try:
            with engine.connect() as conn:
                row = conn.execute(stmt).mappings().first()
                if row is None:
                    console.warn(
                        f"db: auth fail - user not found in `пользователи` "
                        f"(matched by Name or morion_email, case-insensitive)"
                    )
                    return None
                name = (row["Name"] or "").strip()
                email = (row["morion_email"] or "").strip()
                stored = (row["Password"] or "").strip()
                email_pass = (row["Email_pass"] or "").strip()
                role_id = row["Role"]
                console.log(
                    f"db: auth user found name={name!r} morion_email={email!r} "
                    f"role_id={role_id} Password_len={len(stored)} Email_pass_len={len(email_pass)}"
                )
                match_password = bool(password) and password == stored
                match_email_pass = bool(password) and password == email_pass
                console.log(
                    f"db: auth password check match_Password={match_password} "
                    f"match_Email_pass={match_email_pass}"
                )
                if not match_password and not match_email_pass:
                    console.warn(
                        "db: auth fail - password does not match Password or Email_pass"
                    )
                    return None
                role_name = self._role_name(conn, int(role_id)) if role_id is not None else ""
                is_admin = role_name.lower() == ADMIN_ROLE_NAME.lower()
                has_perm = self._has_web_permission(conn, role_id) if role_id is not None else False
                console.log(
                    f"db: auth role name={role_name!r} is_admin={is_admin} "
                    f"has_P_Mail_Server={has_perm}"
                )
                if not is_admin and not has_perm:
                    console.warn(
                        f"db: auth fail - role not allowed "
                        f"(need role '{ADMIN_ROLE_NAME}' or users_roles_data "
                        f"Name='{WEB_PERMISSION_NAME}' Status=1)"
                    )
                    return None
            console.log(
                f"db: auth OK username={name or username!r} role={role_name!r} role_id={role_id}"
            )
            return {
                "username": (name or username).strip(),
                "role": role_name,
                "role_id": int(role_id),
            }
        except Exception as exc:
            self.healthy = False
            self.reason = str(exc)
            console.warn(f"db: auth check failed ({self.reason[:120]})")
            return None


def sync_mailboxes_from_db(
    db_url: str,
    config,
    connect_timeout: int = 5,
) -> tuple[object | None, dict]:
    """Create local mailboxes that exist in `mail_server_mailboxes` but not in config.

    Only the dedicated table is read here. Importing rows from `пользователи`
    into `mail_server_mailboxes` is a separate on-request operation
    (UsersDb.import_from_users / POST /api/mailboxes/import-users).

    Returns (new_config, report). new_config is None when nothing changed or
    when there is no connection. The caller is responsible for saving the new
    config and applying it to the supervisor.
    """
    report: dict = {
        "connected": False,
        "reason": "",
        "added": [],
        "skipped_invalid": 0,
        "total_remote": 0,
        "source_table": MAILBOXES_TABLE,
    }
    if not db_url:
        report["reason"] = "database url is empty"
        return None, report
    if not db_url.startswith("mysql"):
        report["reason"] = "mailbox sync requires a mysql database url"
        return None, report
    users_db = UsersDb(db_url, connect_timeout)
    if not users_db.check_connection():
        report["reason"] = users_db.reason or "users db unreachable"
        return None, report
    if not users_db.ensure_mailboxes_table():
        report["reason"] = users_db.reason or f"cannot ensure table {MAILBOXES_TABLE}"
        return None, report
    report["connected"] = True
    remote, skipped = users_db.fetch_mailboxes()
    report["total_remote"] = len(remote)
    report["skipped_invalid"] = skipped
    existing = {box.login for box in config.mailboxes}
    new_boxes = list(config.mailboxes)
    for item in remote:
        if item["login"] in existing:
            continue
        existing.add(item["login"])
        new_boxes.append(Mailbox(login=item["login"], password=item["password"], domain=item["domain"]))
        report["added"].append({"login": item["login"], "domain": item["domain"], "email": item["email"]})
    if not report["added"]:
        return None, report
    new_config = dataclasses.replace(config, mailboxes=tuple(new_boxes))
    return new_config, report
