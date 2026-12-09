"""Database logging (mail_server_log & mail_llm_class) with batch writer and degradation."""

from __future__ import annotations

import queue
import socket
import threading
import time
from datetime import datetime, timezone
from typing import Callable

from sqlalchemy import Column, DateTime, Index, Integer, MetaData, String, Table, Text, create_engine, func, select
from sqlalchemy.engine import Engine

from mail_server import console

metadata = MetaData()

mail_server_log = Table(
    "mail_server_log",
    metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("ts", DateTime(timezone=False), nullable=False),
    Column("level", String(8), nullable=False),
    Column("component", String(16), nullable=False),
    Column("event", String(64), nullable=False),
    Column("details", Text, nullable=True),
    Column("pid", Integer, nullable=True),
    Column("hostname", String(64), nullable=True),
    Index("idx_mslog_ts", "ts"),
    Index("idx_mslog_level_comp", "level", "component"),
)

mail_llm_class = Table(
    "mail_llm_class",
    metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("ts", DateTime(timezone=False), nullable=False),
    Column("uid", String(64), nullable=False),
    Column("mailbox", String(64), nullable=False),
    Column("category", String(16), nullable=False),
    Column("severity", Integer, nullable=False, default=0),
    Column("signature", String(255), nullable=False),
    Column("summary", Text, nullable=True),
    Column("model", String(64), nullable=True),
    Index("idx_llm_mailbox", "mailbox"),
    Index("idx_llm_category", "category"),
    Index("idx_llm_signature", "signature"),
    Index("idx_llm_ts", "ts"),
)


class DbLogger:
    """Async batched SQLAlchemy logger with graceful degradation."""

    MAX_QUEUE = 10_000

    def __init__(self, url: str, enabled: bool = True, write_interval: float = 1.0, connect_timeout: int = 5) -> None:
        self.url = url
        self.enabled = enabled
        self.write_interval = max(0.2, float(write_interval))
        self.connect_timeout = connect_timeout
        self.dropped = 0
        self.healthy = False
        self.reason = ""
        self._hostname = socket.gethostname()[:64]
        self._queue: queue.Queue[dict] = queue.Queue(maxsize=self.MAX_QUEUE)
        self._stop_event = threading.Event()
        self._listeners: list[Callable[[dict], None]] = []
        self._listeners_lock = threading.Lock()
        self._last_warn = 0.0
        self.engine: Engine | None = None

        if self.enabled and self.url:
            self._init_engine()

        self._worker = threading.Thread(target=self._writer_loop, name="db-logger", daemon=True)
        self._worker.start()

    def _warn_degraded(self, msg: str) -> None:
        now = time.monotonic()
        if now - self._last_warn >= 60.0:
            self._last_warn = now
            console.warn(f"db: unavailable ({msg}); continuing in degraded mode")

    def _init_engine(self) -> None:
        try:
            self.engine = create_engine(self.url, pool_pre_ping=True, future=True)
            self.ensure_tables()
            self.healthy = True
            self.reason = ""
        except Exception as exc:
            self.engine = None
            self.healthy = False
            self.reason = str(exc)
            self._warn_degraded(self.reason)

    def ensure_tables(self) -> None:
        if self.engine is None:
            return
        metadata.create_all(self.engine)

    def add_ws_listener(self, cb: Callable[[dict], None]) -> Callable[[], None]:
        with self._listeners_lock:
            self._listeners.append(cb)

        def _remove() -> None:
            with self._listeners_lock:
                if cb in self._listeners:
                    self._listeners.remove(cb)

        return _remove

    def log_event(self, level: str, component: str, event: str, details: str = "") -> dict:
        import os

        now = datetime.now(timezone.utc).replace(tzinfo=None)
        record = {
            "ts": now,
            "level": level.upper()[:8],
            "component": component.lower()[:16],
            "event": event[:64],
            "details": details,
            "pid": os.getpid(),
            "hostname": self._hostname,
        }
        wire = {
            "ts": now.isoformat() + "Z",
            "level": record["level"],
            "component": record["component"],
            "event": record["event"],
            "details": record["details"],
            "pid": record["pid"],
            "hostname": record["hostname"],
        }
        with self._listeners_lock:
            for cb in list(self._listeners):
                try:
                    cb(wire)
                except Exception:
                    pass

        if self.enabled:
            try:
                self._queue.put_nowait(record)
            except queue.Full:
                self.dropped += 1
        return wire

    def flush(self) -> None:
        batch: list[dict] = []
        while True:
            try:
                batch.append(self._queue.get_nowait())
            except queue.Empty:
                break
        if not batch or not self.enabled:
            return
        if self.engine is None:
            self.dropped += len(batch)
            self._warn_degraded(self.reason or "no engine")
            return
        try:
            with self.engine.begin() as conn:
                conn.execute(mail_server_log.insert(), batch)
            self.healthy = True
        except Exception as exc:
            self.dropped += len(batch)
            self.healthy = False
            self.reason = str(exc)
            self._warn_degraded(self.reason)

    def _writer_loop(self) -> None:
        while not self._stop_event.wait(self.write_interval):
            self.flush()
        self.flush()

    def query_logs(
        self,
        limit: int = 500,
        offset: int = 0,
        level: str | None = None,
        component: str | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
        search: str | None = None,
    ) -> tuple[list[dict], int]:
        self.flush()
        if self.engine is None:
            return [], 0
        stmt = select(mail_server_log)
        count_stmt = select(func.count()).select_from(mail_server_log)
        if level:
            stmt = stmt.where(mail_server_log.c.level == level.upper())
            count_stmt = count_stmt.where(mail_server_log.c.level == level.upper())
        if component:
            stmt = stmt.where(mail_server_log.c.component == component.lower())
            count_stmt = count_stmt.where(mail_server_log.c.component == component.lower())
        if since:
            stmt = stmt.where(mail_server_log.c.ts >= since)
            count_stmt = count_stmt.where(mail_server_log.c.ts >= since)
        if until:
            stmt = stmt.where(mail_server_log.c.ts <= until)
            count_stmt = count_stmt.where(mail_server_log.c.ts <= until)
        if search:
            pat = f"%{search}%"
            cond = mail_server_log.c.event.like(pat) | mail_server_log.c.details.like(pat)
            stmt = stmt.where(cond)
            count_stmt = count_stmt.where(cond)

        stmt = stmt.order_by(mail_server_log.c.id.desc()).limit(min(limit, 500)).offset(max(0, offset))
        with self.engine.connect() as conn:
            total = int(conn.execute(count_stmt).scalar() or 0)
            rows = conn.execute(stmt).mappings().all()
        items = [
            {
                "id": r["id"],
                "ts": r["ts"].isoformat() + "Z" if isinstance(r["ts"], datetime) else str(r["ts"]),
                "level": r["level"],
                "component": r["component"],
                "event": r["event"],
                "details": r["details"] or "",
                "pid": r["pid"],
                "hostname": r["hostname"] or "",
            }
            for r in rows
        ]
        return items, total

    def shutdown(self) -> None:
        self._stop_event.set()
        self._worker.join(timeout=3.0)
        if self.engine is not None:
            self.engine.dispose()
