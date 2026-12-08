"""SMTP server on top of aiosmtpd with optional non-blocking message hook."""

from __future__ import annotations

from typing import Callable

from aiosmtpd.controller import Controller
from aiosmtpd.smtp import AuthResult, Envelope, LoginPassword, Session, SMTP

from mail_server import console
from mail_server.config import Config, Mailbox
from mail_server.storage import MailStorage


class SMTPHandler:
    def __init__(self, config: Config, storage: MailStorage, on_message: Callable[[int, str, bytes], None] | None = None) -> None:
        self._config = config
        self._storage = storage
        self._on_message = on_message

    def resolve_mailbox(self, address: str) -> Mailbox | None:
        address = address.strip()
        local, _, domain = address.rpartition("@") if "@" in address else (address, "", "")
        if not local:
            return None
        mailbox = self._config.mailbox(local)
        if mailbox is None:
            return None
        if domain and domain.lower() != mailbox.domain.lower():
            return None
        return mailbox

    def authenticate(self, server: SMTP, session: Session, envelope: Envelope, mechanism: str, auth_data: object) -> AuthResult:
        if not isinstance(auth_data, LoginPassword):
            console.warn(f"AUTH failed: unsupported mechanism {mechanism}")
            return AuthResult(success=False, handled=False)
        login = auth_data.login.decode("utf-8", "backslashreplace")
        password = auth_data.password.decode("utf-8", "backslashreplace")
        mailbox = self._config.mailbox(login)
        if mailbox is not None and (mailbox.password == "" or mailbox.password == password):
            console.log(f"AUTH ok: login={mailbox.login} mech={mechanism}")
            return AuthResult(success=True, auth_data=auth_data)
        console.warn(f"AUTH failed: login={login} mech={mechanism}")
        return AuthResult(success=False, handled=False)

    async def handle_HELO(self, server: SMTP, session: Session, envelope: Envelope, hostname: str) -> str:
        console.log(f"connection from {session.peer}: HELO {hostname}")
        return f"250 {server.hostname}"

    async def handle_EHLO(self, server: SMTP, session: Session, envelope: Envelope, hostname: str, responses: list) -> list:
        console.log(f"connection from {session.peer}: EHLO {hostname}")
        session.host_name = hostname
        return responses

    async def handle_MAIL(self, server: SMTP, session: Session, envelope: Envelope, address: str, mail_options: list) -> str:
        console.log(f"MAIL FROM: {address}")
        envelope.mail_from = address
        envelope.mail_options.extend(mail_options)
        return "250 OK"

    async def handle_RCPT(self, server: SMTP, session: Session, envelope: Envelope, address: str, rcpt_options: list) -> str:
        mailbox = self.resolve_mailbox(address)
        if mailbox is None:
            console.warn(f"RCPT rejected (no such user): {address}")
            return "550 5.1.1 No such user"
        envelope.rcpt_tos.append(address)
        console.log(f"RCPT TO: {address} -> mailbox {mailbox.login}")
        return "250 OK"

    async def handle_DATA(self, server: SMTP, session: Session, envelope: Envelope) -> str:
        data = envelope.content
        if not isinstance(data, bytes):
            data = str(data).encode("utf-8", "backslashreplace")
        recipients = [box.login for addr in envelope.rcpt_tos if (box := self.resolve_mailbox(addr)) is not None]
        saved: list[str] = []
        for login in sorted(set(recipients)):
            uid = self._storage.save_message(login, data)
            saved.append(login)
            if self._on_message is not None:
                self._on_message(uid, login, data)
        if not saved:
            console.warn("DATA rejected: no valid local recipients")
            return "550 5.1.1 No valid recipients"
        console.log(f"message accepted: from={envelope.mail_from} to={','.join(saved)} size={len(data)} bytes")
        return "250 Message accepted for delivery"

    async def handle_exception(self, error: Exception) -> str:
        console.err(f"SMTP session error: {type(error).__name__}: {error}")
        return f"500 Error: {type(error).__name__}"


class SMTPServer:
    def __init__(self, config: Config, storage: MailStorage, on_message=None) -> None:
        self._config = config
        self._storage = storage
        self._handler = SMTPHandler(config, storage, on_message=on_message)
        self._controller: Controller | None = None

    @property
    def host(self) -> str:
        return self._config.settings.smtp_host

    @property
    def port(self) -> int:
        return self._config.settings.smtp_port

    def _make_controller(self, hostname: str | None) -> Controller:
        settings = self._config.settings
        return Controller(
            self._handler,
            hostname=hostname,
            port=settings.smtp_port,
            decode_data=False,
            auth_required=settings.smtp_auth_required,
            auth_require_tls=False,
            authenticator=self._handler.authenticate,
        )

    def start(self) -> None:
        if self._controller is not None:
            raise RuntimeError("SMTP server is already running")
        settings = self._config.settings
        try:
            controller = self._make_controller(settings.smtp_host)
            controller.start()
        except Exception as first_error:
            # Some platforms refuse a literal "0.0.0.0" bind; fall back to
            # hostname=None (bind to all interfaces) before giving up.
            try:
                controller = self._make_controller(None)
                controller.start()
            except Exception:
                raise first_error
            console.warn(
                f"SMTP bind on {settings.smtp_host} failed ({first_error}); "
                "bound to all interfaces instead"
            )
        self._controller = controller
        console.log(f"SMTP listening on {settings.smtp_host}:{settings.smtp_port}")

    def stop(self) -> None:
        if self._controller is None:
            return
        self._controller.stop()
        self._controller = None
        console.log("SMTP stopped")
