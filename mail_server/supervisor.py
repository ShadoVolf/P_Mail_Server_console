"""ServerSupervisor managing SMTP, POP3 and IMAP lifecycle."""

from __future__ import annotations

import threading
import time

from mail_server import console
from mail_server.config import Config
from mail_server.db_log import DbLogger
from mail_server.imap_server import IMAPServer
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
        self.imap = IMAPServer(config, storage)
        # Real per-service running flags: a failed bind of one service
        # (for example SMTP on 0.0.0.0) must not kill the whole server.
        self.smtp_running = False
        self.pop3_running = False
        self.imap_running = False
        self.start_errors: list[str] = []

    def apply_config(self, config: Config) -> None:
        self.config = config
        self.smtp._config = config
        self.smtp._handler._config = config
        self.pop3._config = config
        self.imap._config = config

    def start(self, actor: str = "serve") -> None:
        with self._lock:
            if self.state in ("RUNNING", "STARTING"):
                raise ServerConflictError("Mail server is already running")
            self.state = "STARTING"
            self.smtp_running = False
            self.pop3_running = False
            self.imap_running = False
            self.start_errors = []
            # SMTP: a bind failure is reported but does not stop the app;
            # POP3, IMAP and the web console stay usable.
            try:
                self.smtp.start()
                self.smtp_running = True
            except Exception as exc:
                msg = f"SMTP server did not start: {exc}"
                console.err(f"serve: {msg}")
                self.start_errors.append(msg)
                if self.logger:
                    self.logger.log_event("ERROR", actor, "smtp_start_failed", msg)
            # POP3 and IMAP: same policy; other services keep running.
            try:
                self.pop3.start()
                self.pop3_running = True
            except Exception as exc:
                msg = f"POP3 server did not start: {exc}"
                console.err(f"serve: {msg}")
                self.start_errors.append(msg)
                if self.logger:
                    self.logger.log_event("ERROR", actor, "pop3_start_failed", msg)
            try:
                self.imap.start()
                self.imap_running = True
            except Exception as exc:
                msg = f"IMAP server did not start: {exc}"
                console.err(f"serve: {msg}")
                self.start_errors.append(msg)
                if self.logger:
                    self.logger.log_event("ERROR", actor, "imap_start_failed", msg)
            if not self.smtp_running and not self.pop3_running and not self.imap_running:
                self.state = "STOPPED"
                msg = "cannot start mail server: SMTP, POP3 and IMAP all failed"
                if self.logger:
                    self.logger.log_event("ERROR", actor, "start_failed", msg)
                raise ServerConflictError(msg)
            self.state = "RUNNING"
            self._started_at = time.monotonic()
            if self.logger:
                self.logger.log_event(
                    "INFO",
                    actor,
                    "started",
                    f"mailboxes={len(self.config.mailboxes)}"
                    f" smtp={self.smtp_running} pop3={self.pop3_running}"
                    f" imap={self.imap_running}",
                )
            if self.start_errors:
                console.warn(
                    "serve: server started with errors: " + "; ".join(self.start_errors)
                )

    def stop(self, actor: str = "serve") -> None:
        with self._lock:
            if self.state in ("STOPPED", "STOPPING"):
                raise ServerConflictError("Mail server is already stopped")
            self.state = "STOPPING"
            if self.logger:
                self.logger.log_event("INFO", actor, "stopping", "stopping IMAP, POP3 and SMTP")
            self.imap.stop()
            self.pop3.stop()
            self.smtp.stop()
            self.smtp_running = False
            self.pop3_running = False
            self.imap_running = False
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
            "smtp": {"running": self.state == "RUNNING" and self.smtp_running, "host": self.smtp.bound_host, "port": self.smtp.port},
            "pop3": {"running": self.state == "RUNNING" and self.pop3_running, "host": self.pop3.bound_host, "port": self.pop3.port},
            "imap": {"running": self.state == "RUNNING" and self.imap_running, "host": self.imap.bound_host, "port": self.imap.port},
            "start_errors": list(self.start_errors),
            "uptime": uptime,
            "mailboxes": len(self.config.mailboxes),
            "storage": {"root": str(self.storage.root), "mailboxes": box_stats},
        }
