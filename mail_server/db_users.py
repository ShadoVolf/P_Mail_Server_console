"""Access to the external MySQL users DB (tables `пользователи`, `users_roles_*`).

The external DB is used only as a source for two things:

1. First start / migration: mailboxes (login / password) are read from the
   `пользователи` table and missing ones are created in the local config.json.
   Day-to-day operation always uses the local config.
2. Web console authorization: users are authenticated against `пользователи`
   and their role is resolved through `users_roles_id` / `users_roles_data`.

Connection problems degrade gracefully: every method returns "no connection"
instead of raising, so the server keeps working with local data.
"""

from __future__ import annotations

import dataclasses
import threading
import time

from sqlalchemy import MetaData, Table, Column, Integer, String, create_engine, func, or_, select
from sqlalchemy.engine import Engine

from mail_server import console
from mail_server.config import Mailbox, validate_login

DEFAULT_DOMAIN = "example.local"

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

CHECK_INTERVAL_SECONDS = 30.0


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
    # Mailboxes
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

    def fetch_mailboxes(self) -> tuple[list[dict], int]:
        """Return (mailboxes, skipped). Each item: login, domain, password, email."""
        if not self.check_connection():
            return [], 0
        stmt = select(users_table.c.Name, users_table.c.morion_email, users_table.c.Email_pass)
        boxes: list[dict] = []
        skipped = 0
        seen: set[str] = set()
        try:
            with self._get_engine().connect() as conn:
                rows = conn.execute(stmt).mappings().all()
        except Exception as exc:
            self.healthy = False
            self.reason = str(exc)
            console.warn(f"db: users read failed ({self.reason[:80]})")
            return [], 0
        for row in rows:
            email = (row["morion_email"] or "").strip()
            name = (row["Name"] or "").strip()
            derived = self._derive_login_domain(name, email)
            if derived is None:
                skipped += 1
                continue
            login, domain = derived
            if login in seen:
                skipped += 1
                continue
            seen.add(login)
            boxes.append(
                {
                    "login": login,
                    "domain": domain,
                    "password": (row["Email_pass"] or "").strip(),
                    "email": email,
                }
            )
        return boxes, skipped

    def upsert_mailbox(self, login: str, password: str, domain: str) -> bool:
        """Insert the mailbox into `пользователи` when it does not exist yet.

        Returns True when a row was inserted, False when the row already
        exists. Raises on database errors; callers must handle them.
        """
        if not self.check_connection(force=True):
            raise RuntimeError(self.reason or "users db unavailable")
        address = f"{login}@{domain}"
        engine = self._get_engine()
        stmt = select(users_table.c.ID).where(
            or_(users_table.c.morion_email == address, users_table.c.Name == login)
        ).limit(1)
        with engine.begin() as conn:
            existing = conn.execute(stmt).first()
            if existing is not None:
                return False
            conn.execute(
                users_table.insert().values(
                    Name=login,
                    Email_pass=password or None,
                    morion_email=address,
                )
            )
        return True

    # ------------------------------------------------------------------ #
    # Authorization
    # ------------------------------------------------------------------ #

    def _allowed_role_ids(self, conn, allowed_roles: tuple[str, ...] | list[str]) -> set[int]:
        wanted = {str(r).strip().lower() for r in (allowed_roles or ()) if str(r).strip()}
        if not wanted:
            return set()
        ids: set[int] = set()
        rows = conn.execute(select(roles_id_table.c.ID, roles_id_table.c.Name)).mappings().all()
        for row in rows:
            if (row["Name"] or "").strip().lower() in wanted and row["ID"] is not None:
                ids.add(int(row["ID"]))
        # Roles may also be granted through users_roles_data (Status = 1).
        extra = conn.execute(
            select(roles_data_table.c.Role_ID).where(
                roles_data_table.c.Status == 1,
                func.lower(roles_data_table.c.Name).in_(wanted),
            )
        ).scalars().all()
        for role_id in extra:
            if role_id is not None:
                ids.add(int(role_id))
        return ids

    def authenticate(
        self,
        username: str,
        password: str,
        allowed_roles: tuple[str, ...] | list[str],
    ) -> dict | None:
        """Check credentials against `пользователи`.

        The login matches Name or morion_email; the password matches the
        Password or Email_pass column. Access is granted only when the user
        role resolves to one of the allowed role names.
        """
        if not self.check_connection():
            return None
        username = (username or "").strip()
        if not username:
            return None
        engine = self._get_engine()
        stmt = (
            select(
                users_table.c.Name,
                users_table.c.Password,
                users_table.c.Email_pass,
                users_table.c.Role,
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
                    return None
                stored = (row["Password"] or "").strip()
                email_pass = (row["Email_pass"] or "").strip()
                if password not in (stored, email_pass) or not password:
                    return None
                allowed_ids = self._allowed_role_ids(conn, allowed_roles)
                role_id = row["Role"]
                if role_id is None or int(role_id) not in allowed_ids:
                    return None
                role_name = conn.execute(
                    select(roles_id_table.c.Name).where(roles_id_table.c.ID == int(role_id))
                ).scalar()
            return {
                "username": (row["Name"] or username).strip(),
                "role": (role_name or "").strip(),
                "role_id": int(role_id),
            }
        except Exception as exc:
            self.healthy = False
            self.reason = str(exc)
            console.warn(f"db: auth check failed ({self.reason[:80]})")
            return None


def sync_mailboxes_from_db(
    db_url: str,
    config,
    connect_timeout: int = 5,
) -> tuple[object | None, dict]:
    """Create local mailboxes that exist in the users DB but not in config.

    Returns (new_config, report). new_config is None when nothing changed or
    when there is no connection. The caller is responsible for saving the new
    config and applying it to the supervisor.
    """
    report: dict = {"connected": False, "reason": "", "added": [], "skipped_invalid": 0, "total_remote": 0}
    if not db_url:
        report["reason"] = "database url is empty"
        return None, report
    users_db = UsersDb(db_url, connect_timeout)
    if not users_db.check_connection():
        report["reason"] = users_db.reason or "users db unreachable"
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
