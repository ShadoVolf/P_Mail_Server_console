"""SMTP server (step 4): local mail receiving on top of aiosmtpd.

The server accepts messages on ``settings.smtp_host:settings.smtp_port``
and delivers them into the mailboxes declared in config.json. There is
no relaying: a message is accepted only when its RCPT TO addresses
belong to configured mailboxes, and a copy of the message is saved into
every recipient mailbox through MailStorage.

Access modes (PLAN.md, section 5):

* ``smtp_auth_required == false`` -- messages are accepted without
  AUTH, but an AUTH attempt, if a client makes one, is still checked;
* ``smtp_auth_required == true`` -- a successful AUTH PLAIN or AUTH
  LOGIN is required before MAIL FROM, otherwise aiosmtpd answers
  ``530 5.7.0 Authentication required``;
* per mailbox: an empty password means an open mailbox that accepts
  any password; a non-empty password must match exactly.

AUTH is implemented through the official aiosmtpd authenticator API:
the ``authenticator`` callback receives LoginPassword and returns
AuthResult; a failed check makes aiosmtpd answer 535. The server is a
training server without TLS, therefore ``auth_require_tls=False``.

All events (start/stop, connection, AUTH, MAIL, RCPT, message
delivery, errors) are printed through mail_server.console and are
ASCII only. Passwords are never logged.
"""

from __future__ import annotations

from aiosmtpd.controller import Controller
from aiosmtpd.smtp import AuthResult, Envelope, LoginPassword, Session, SMTP

from mail_server import console
from mail_server.config import Config, Mailbox
from mail_server.storage import MailStorage


class SMTPHandler:
    """aiosmtpd hooks: AUTH validation, RCPT checks, delivery."""

    def __init__(self, config: Config, storage: MailStorage) -> None:
        self._config = config
        self._storage = storage

    # ---- address handling ------------------------------------------------

    def resolve_mailbox(self, address: str) -> Mailbox | None:
        """Map a RCPT TO address to a configured mailbox, or None.

        The local part must equal a mailbox login (case insensitive).
        The domain, when present, must equal the mailbox domain; an
        address without a domain is also accepted. Everything else is
        a relay attempt and is refused.
        """
        address = address.strip()
        if "@" in address:
            local, _, domain = address.rpartition("@")
        else:
            local, domain = address, ""
        if not local:
            return None
        mailbox = self._config.mailbox(local)
        if mailbox is None:
            return None
        if domain and domain.lower() != mailbox.domain.lower():
            return None
        return mailbox

    # ---- AUTH ------------------------------------------------------------

    def authenticate(
        self,
        server: SMTP,
        session: Session,
        envelope: Envelope,
        mechanism: str,
        auth_data: object,
    ) -> AuthResult:
        """aiosmtpd authenticator callback (PLAIN and LOGIN).

        On success the session login is fixed by aiosmtpd (session
        login_data). On failure aiosmtpd answers
        ``535 5.7.8 Authentication credentials invalid``.
        """
        if not isinstance(auth_data, LoginPassword):
            console.warn(f"AUTH failed: unsupported mechanism {mechanism}")
            return AuthResult(success=False, handled=False)
        login = auth_data.login.decode("utf-8", "backslashreplace")
        password = auth_data.password.decode("utf-8", "backslashreplace")
        mailbox = self._config.mailbox(login)
        if mailbox is not None and (
            mailbox.password == "" or mailbox.password == password
        ):
            console.log(f"AUTH ok: login={mailbox.login} mech={mechanism}")
            return AuthResult(success=True, auth_data=auth_data)
        console.warn(f"AUTH failed: login={login} mech={mechanism}")
        # handled=False: aiosmtpd itself answers "535 5.7.8 ...".
        return AuthResult(success=False, handled=False)

    # ---- session hooks ---------------------------------------------------

    async def handle_HELO(
        self, server: SMTP, session: Session, envelope: Envelope, hostname: str
    ) -> str:
        console.log(f"connection from {session.peer}: HELO {hostname}")
        return f"250 {server.hostname}"

    async def handle_EHLO(
        self,
        server: SMTP,
        session: Session,
        envelope: Envelope,
        hostname: str,
        responses: list,
    ) -> list:
        console.log(f"connection from {session.peer}: EHLO {hostname}")
        # The 5-argument EHLO hook replaces the built-in response list,
        # and aiosmtpd then does not set session.host_name itself.
        session.host_name = hostname
        return responses

    # ---- message flow ----------------------------------------------------

    async def handle_MAIL(
        self,
        server: SMTP,
        session: Session,
        envelope: Envelope,
        address: str,
        mail_options: list,
    ) -> str:
        console.log(f"MAIL FROM: {address}")
        # A hook that answers itself must update the envelope.
        envelope.mail_from = address
        envelope.mail_options.extend(mail_options)
        return "250 OK"

    async def handle_RCPT(
        self,
        server: SMTP,
        session: Session,
        envelope: Envelope,
        address: str,
        rcpt_options: list,
    ) -> str:
        mailbox = self.resolve_mailbox(address)
        if mailbox is None:
            console.warn(f"RCPT rejected (no such user): {address}")
            return "550 5.1.1 No such user"
        envelope.rcpt_tos.append(address)
        console.log(f"RCPT TO: {address} -> mailbox {mailbox.login}")
        return "250 OK"

    async def handle_DATA(self, server: SMTP, session: Session,
                          envelope: Envelope) -> str:
        data = envelope.content
        if not isinstance(data, bytes):  # decode_data is False, defensive
            data = str(data).encode("utf-8", "backslashreplace")
        recipients: list[str] = []
        for address in envelope.rcpt_tos:
            mailbox = self.resolve_mailbox(address)
            if mailbox is not None:
                recipients.append(mailbox.login)
        saved: list[str] = []
        for login in sorted(set(recipients)):
            self._storage.save_message(login, data)
            saved.append(login)
        if not saved:
            console.warn("DATA rejected: no valid local recipients")
            return "550 5.1.1 No valid recipients"
        console.log(
            f"message accepted: from={envelope.mail_from} "
            f"to={','.join(saved)} size={len(data)} bytes"
        )
        return "250 Message accepted for delivery"

    async def handle_exception(self, error: Exception) -> str:
        console.err(f"SMTP session error: {type(error).__name__}: {error}")
        return f"500 Error: {type(error).__name__}"


class SMTPServer:
    """SMTP server bound to settings.smtp_host:settings.smtp_port."""

    def __init__(self, config: Config, storage: MailStorage) -> None:
        self._config = config
        self._storage = storage
        self._handler = SMTPHandler(config, storage)
        self._controller: Controller | None = None

    @property
    def host(self) -> str:
        """The host the server listens on."""
        return self._config.settings.smtp_host

    @property
    def port(self) -> int:
        """The port the server listens on."""
        return self._config.settings.smtp_port

    def start(self) -> None:
        """Start the SMTP server (aiosmtpd Controller)."""
        if self._controller is not None:
            raise RuntimeError("SMTP server is already running")
        settings = self._config.settings
        controller = Controller(
            self._handler,
            hostname=settings.smtp_host,
            port=settings.smtp_port,
            decode_data=False,
            auth_required=settings.smtp_auth_required,
            # Training server without TLS (PLAN.md, section 1):
            # password mechanisms must work without STARTTLS.
            auth_require_tls=False,
            authenticator=self._handler.authenticate,
        )
        controller.start()
        self._controller = controller
        console.log(
            f"SMTP listening on {settings.smtp_host}:{settings.smtp_port}"
        )

    def stop(self) -> None:
        """Stop the SMTP server."""
        if self._controller is None:
            return
        self._controller.stop()
        self._controller = None
        console.log("SMTP stopped")
