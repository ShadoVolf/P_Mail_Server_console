"""ServerSupervisor managing SMTP and POP3 lifecycle."""

from __future__ import annotations

import threading
import time

from mail_server import console
from mail_server.config import Config
from mail_server.db_log import DbLogger
from mail_server.pop3_server import POP3Server
from mail_server.smtp_server import SMTPServer
from mail_server.storage import MailStorage


class ServerConflictError(RuntimeError):
    """Raised when start/stop violates current server state or port is busy."""


class ServerSupervisor:
    def __init__(self, config: Config, storage: MailStorage, logger: DbLogger | None = None, on_message=None) -> None:
        self.config = config
        self.storage = storage
        self.logger = logger
        self.on_message = on_message
        self.state = "STOPPED"
        self._started_at: float | None = None
        self._lock = threading.Lock()
        self.smtp = SMTPServer(config, storage, on_message=on_message)
        self.pop3 = POP3Server(config, storage)

    def apply_config(self, config: Config) -> None:
        self.config = config
        self.smtp._config = config
        self.smtp._handler._config = config
        self.pop3._config = config

    def start(self, actor: str = "serve") -> None:
        with self._lock:
            if self.state in ("RUNNING", "STARTING"):
                raise ServerConflictError("Mail server is already running")
            self.state = "STARTING"
            try:
                self.smtp.start()
            except Exception as exc:
                self.state = "STOPPED"
                msg = f"cannot start SMTP server: {exc}"
                console.err(f"serve: {msg}")
                if self.logger:
                    self.logger.log_event("ERROR", actor, "start_failed", msg)
                raise ServerConflictError(msg) from exc
            try:
                self.pop3.start()
            except Exception as exc:
                self.smtp.stop()
                self.state = "STOPPED"
                msg = f"cannot start POP3 server: {exc}"
                console.err(f"serve: {msg}")
                if self.logger:
                    self.logger.log_event("ERROR", actor, "start_failed", msg)
                raise ServerConflictError(msg) from exc
            self.state = "RUNNING"
            self._started_at = time.monotonic()
            if self.logger:
                self.logger.log_event("INFO", actor, "started", f"mailboxes={len(self.config.mailboxes)}")

    def stop(self, actor: str = "serve") -> None:
        with self._lock:
            if self.state in ("STOPPED", "STOPPING"):
                raise ServerConflictError("Mail server is already stopped")
            self.state = "STOPPING"
            if self.logger:
                self.logger.log_event("INFO", actor, "stopping", "stopping POP3 and SMTP")
            self.pop3.stop()
            self.smtp.stop()
            self.state = "STOPPED"
            self._started_at = None
            if self.logger:
                self.logger.log_event("INFO", actor, "stopped", "mail server stopped")

    def status(self) -> dict:
        uptime = int(time.monotonic() - self._started_at) if self.state == "RUNNING" and self._started_at else 0
        box_stats = []
        for box in self.config.mailboxes:
            entries = self.storage.list_messages(box.login)
            box_stats.append({
                "login": box.login,
                "domain": box.domain,
                "letters": len(entries),
                "bytes": sum(sz for _, sz in entries),
            })
        return {
            "state": self.state,
            "smtp": {"running": self.state == "RUNNING", "host": self.smtp.host, "port": self.smtp.port},
            "pop3": {"running": self.state == "RUNNING", "host": self.pop3.host, "port": self.pop3.port},
            "uptime": uptime,
            "mailboxes": len(self.config.mailboxes),
            "storage": {"root": str(self.storage.root), "mailboxes": box_stats},
        }
