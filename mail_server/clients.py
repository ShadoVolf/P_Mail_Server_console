"""Console mail clients (step 6): send via SMTP, receive via POP3.

Public API:
    send_message()     -- hand one message over to the SMTP server
    fetch_messages()   -- log in on the POP3 server and download the
                          mailbox content
    FetchedMessage     -- one downloaded message: number, size, the
                          From/To/Subject/Date headers and the body
    describe_message() -- compact ASCII representation of one message

send_message() builds the message with email.message.EmailMessage
(From, To, Subject, Date; the body as UTF-8 text) and submits it with
smtplib. When credentials are given, AUTH PLAIN is tried first and,
when the server refuses it, AUTH LOGIN. The outcome (accepted, or the
error code of every refused recipient) is printed through
mail_server.console.

fetch_messages() speaks POP3 through poplib: USER/PASS follow the
access rules of step 5, the messages are downloaded with RETR, or
with TOP when ``top_lines`` is given, and parsed into FetchedMessage
objects (From, To, Subject, Date, size, body). With ``delete=True``
the fetched messages are marked with DELE and physically removed by
QUIT.

All output goes through mail_server.console and is ASCII only;
non-ASCII data (for example a subject in a national alphabet) is
escaped. Passwords are never logged.
"""

from __future__ import annotations

import base64
import poplib
import smtplib
from dataclasses import dataclass
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from email.utils import formatdate

from mail_server import console

_TIMEOUT = 10.0


def _ascii(text: object) -> str:
    """Escape to an ASCII-only string (the same rule as console.py)."""
    raw = str(text)
    if raw.isascii():
        return raw
    return raw.encode("ascii", "backslashreplace").decode("ascii")


def _reply_text(value: object) -> str:
    """Turn an smtplib reply (bytes or str) into printable text."""
    if isinstance(value, bytes):
        return value.decode("ascii", "backslashreplace")
    return str(value)


@dataclass(frozen=True)
class FetchedMessage:
    """One message downloaded by fetch_messages().

    ``number`` is the POP3 message number (1-based) of the session,
    ``size`` is the number of octets received from the server. The
    from_/to/subject/date fields come from the parsed message headers
    ("" when a header is missing). ``body`` is the decoded body text
    with CRLF line endings normalized to LF.
    """

    number: int
    size: int
    from_: str
    to: str
    subject: str
    date: str
    body: str


def describe_message(message: FetchedMessage) -> str:
    """Return one fetched message as a compact, ASCII-only text block."""
    lines = [
        f"message {message.number} ({message.size} bytes)",
        f"  From: {_ascii(message.from_)}",
        f"  To: {_ascii(message.to)}",
        f"  Subject: {_ascii(message.subject)}",
        f"  Date: {_ascii(message.date)}",
    ]
    body_lines = message.body.splitlines()
    if not any(line.strip() for line in body_lines):
        lines.append("  body: (empty)")
    else:
        lines.append("  body:")
        lines.extend("  " + _ascii(line) for line in body_lines)
    return "\n".join(lines)


# ---- sending (SMTP) ------------------------------------------------------


def _auth_plain(smtp: smtplib.SMTP, login: str, password: str) -> tuple[int, bytes]:
    """AUTH PLAIN with the credentials in the initial response."""
    blob = base64.b64encode(
        b"\x00" + login.encode("utf-8") + b"\x00" + password.encode("utf-8")
    ).decode("ascii")
    return smtp.docmd("AUTH", f"PLAIN {blob}")


def _auth_login(smtp: smtplib.SMTP, login: str, password: str) -> tuple[int, bytes]:
    """AUTH LOGIN: two base64 prompts, login first, then password."""
    code, response = smtp.docmd("AUTH", "LOGIN")
    if code == 334:
        code, response = smtp.docmd(
            base64.b64encode(login.encode("utf-8")).decode("ascii")
        )
    if code == 334:
        code, response = smtp.docmd(
            base64.b64encode(password.encode("utf-8")).decode("ascii")
        )
    return code, response


def _authenticate(smtp: smtplib.SMTP, login: str, password: str) -> str:
    """AUTH PLAIN first; when the server refuses it, AUTH LOGIN.

    Returns the mechanism that succeeded. Raises
    smtplib.SMTPAuthenticationError when both mechanisms are refused.
    The password is never logged.
    """
    code, response = _auth_plain(smtp, login, password)
    mechanism = "PLAIN"
    if code != 235:
        code, response = _auth_login(smtp, login, password)
        mechanism = "LOGIN"
    if code != 235:
        console.err(f"SMTP client: AUTH failed: login={login} code={code}")
        raise smtplib.SMTPAuthenticationError(code, response)
    console.log(f"SMTP client: AUTH ok: login={login} mech={mechanism}")
    return mechanism


def send_message(
    host: str,
    port: int,
    sender: str,
    recipient: str,
    subject: str,
    body: str,
    user: str | None = None,
    password: str | None = None,
) -> dict[str, tuple[int, str]]:
    """Send one message over SMTP and print the result to the console.

    The message is built with email.message.EmailMessage (From, To,
    Subject, Date headers and the UTF-8 text body). Without ``user``
    no AUTH is attempted; with ``user`` AUTH PLAIN is tried first
    and, when the server refuses it, AUTH LOGIN. A failed AUTH raises
    smtplib.SMTPAuthenticationError.

    Returns the refused recipients as a dict
    ``{recipient: (code, text)}``; an empty dict means the server
    accepted the message for delivery.
    """
    message = EmailMessage()
    message["From"] = sender
    message["To"] = recipient
    message["Subject"] = subject
    message["Date"] = formatdate(localtime=False)
    message.set_content(body)
    raw = message.as_bytes(policy=policy.SMTP)

    console.log(f"SMTP client: connecting to {host}:{port}")
    with smtplib.SMTP(host, port, timeout=_TIMEOUT) as smtp:
        code, _text = smtp.ehlo()
        if code != 250:
            raise smtplib.SMTPHeloError(code, "server refused EHLO")
        if user is not None:
            _authenticate(smtp, user, password or "")
        try:
            refused = smtp.sendmail(sender, [recipient], raw)
        except smtplib.SMTPRecipientsRefused as exc:
            # sendmail raises when every recipient is refused; a
            # single-recipient client should return the codes instead.
            refused = exc.recipients
    refused = {
        rcpt: (rcode, _reply_text(rtext))
        for rcpt, (rcode, rtext) in refused.items()
    }
    if refused:
        for rcpt, (rcode, rtext) in sorted(refused.items()):
            console.err(f"SMTP client: {rcpt} refused: {rcode} {rtext}")
    else:
        console.log(
            f"SMTP client: message accepted: from={sender} "
            f"to={recipient} size={len(raw)} bytes"
        )
    return refused


# ---- fetching (POP3) -----------------------------------------------------


def _rebuild_message(lines: list[bytes]) -> bytes:
    """Join POP3 response lines back into raw message bytes."""
    if not lines:
        return b""
    return b"\r\n".join(lines) + b"\r\n"


def _header(message: EmailMessage, name: str) -> str:
    """One header as a plain string; "" when the header is missing."""
    value = message.get(name)
    if value is None:
        return ""
    return str(value)


def _decode_body(message: EmailMessage) -> str:
    """Decode the first text/plain body; CRLF is normalized to LF."""
    part = message.get_body(preferencelist=("plain",))
    if part is None:
        return ""
    raw = part.get_payload(decode=True)
    if raw is None:
        payload = part.get_payload()
        if not isinstance(payload, str):
            return ""
        return payload.replace("\r\n", "\n")
    charset = part.get_content_charset() or "utf-8"
    try:
        text = raw.decode(charset)
    except (LookupError, UnicodeDecodeError):
        text = raw.decode("utf-8", "backslashreplace")
    return text.replace("\r\n", "\n")


def _parse_fetched(number: int, raw: bytes) -> FetchedMessage:
    """Parse raw message bytes into a FetchedMessage."""
    message = BytesParser(policy=policy.default).parsebytes(raw)
    return FetchedMessage(
        number=number,
        size=len(raw),
        from_=_header(message, "From"),
        to=_header(message, "To"),
        subject=_header(message, "Subject"),
        date=_header(message, "Date"),
        body=_decode_body(message),
    )


def fetch_messages(
    host: str,
    port: int,
    user: str,
    password: str | None = None,
    limit: int | None = None,
    top_lines: int | None = None,
    delete: bool = False,
) -> list[FetchedMessage]:
    """Download messages from the POP3 server and return them as a list.

    Login follows the access rules of step 5: USER/PASS with the
    given credentials (``password=None`` sends an empty password, so
    open servers and open mailboxes keep working). ``limit``
    downloads only the first ``limit`` messages. ``top_lines`` uses
    TOP and returns the headers plus the first ``top_lines`` body
    lines. With ``delete=True`` the fetched messages are marked with
    DELE and physically removed by QUIT.

    Returns the FetchedMessage objects ordered by message number.
    poplib.error_proto propagates (unknown user, wrong password); in
    that case nothing is deleted.
    """
    if limit is not None and limit < 0:
        raise ValueError("limit must not be negative")
    if top_lines is not None and top_lines < 0:
        raise ValueError("top_lines must not be negative")

    console.log(f"POP3 client: connecting to {host}:{port}")
    pop = poplib.POP3(host, port, timeout=_TIMEOUT)
    fetched: list[FetchedMessage] = []
    try:
        pop.user(user)
        pop.pass_(password or "")
        count, _mailbox_size = pop.stat()
        targets = list(range(1, count + 1))
        if limit is not None:
            targets = targets[:limit]
        for number in targets:
            if top_lines is None:
                _response, lines, _octets = pop.retr(number)
            else:
                _response, lines, _octets = pop.top(number, top_lines)
            fetched.append(_parse_fetched(number, _rebuild_message(lines)))
        console.log(f"POP3 client: {user} fetched {len(fetched)} message(s)")
        if delete and targets:
            for number in targets:
                pop.dele(number)
            console.log(
                f"POP3 client: {user} marked {len(targets)} message(s) "
                "for deletion"
            )
    finally:
        try:
            pop.quit()  # QUIT commits the deletions
        except (poplib.error_proto, OSError):
            pop.close()
    return fetched
