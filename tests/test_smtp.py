"""Tests for mail_server.smtp_server (step 4).

The first twelve tests follow the scenario list of step 4 in PLAN.md
(8 scenarios) plus a few extra checks of the same API: wrong domain,
AUTH validation in open mode, case insensitive RCPT addresses, and
the ASCII console output of a full send.
"""

import base64
import socket
import smtplib

import pytest

from mail_server.config import build_config
from mail_server.smtp_server import SMTPServer
from mail_server.storage import MailStorage

HOST = "127.0.0.1"

MESSAGE = (
    b"From: outside@example.com\r\n"
    b"To: alice@example.local\r\n"
    b"Subject: hello\r\n"
    b"\r\n"
    b"Hello from the outside\r\n"
)


def _free_port() -> int:
    """Pick a free TCP port on 127.0.0.1 for the test server."""
    with socket.socket() as sock:
        sock.bind((HOST, 0))
        return sock.getsockname()[1]


def _config(smtp_auth_required: bool, port: int):
    """Config with alice (password) and bob (open) on a free port."""
    return build_config(
        {
            "settings": {
                "smtp_host": HOST,
                "smtp_port": port,
                "smtp_auth_required": smtp_auth_required,
                "pop3_auth_required": True,
                "storage_root": "mail_storage",
            },
            "mailboxes": [
                {"login": "alice", "password": "secret-alice",
                 "domain": "example.local"},
                {"login": "bob", "password": "", "domain": "example.local"},
            ],
        }
    )


@pytest.fixture()
def storage(tmp_path):
    """A message storage rooted in a temporary directory."""
    return MailStorage(tmp_path / "mail_storage")


@pytest.fixture()
def open_server(storage):
    """SMTP server with smtp_auth_required=false."""
    server = SMTPServer(_config(False, _free_port()), storage)
    server.start()
    yield server
    server.stop()


@pytest.fixture()
def auth_server(storage):
    """SMTP server with smtp_auth_required=true."""
    server = SMTPServer(_config(True, _free_port()), storage)
    server.start()
    yield server
    server.stop()


def _plain_auth(smtp: smtplib.SMTP, login: str, password: str):
    """Perform EHLO + AUTH PLAIN with the given credentials."""
    assert smtp.ehlo()[0] == 250
    blob = base64.b64encode(
        b"\x00" + login.encode() + b"\x00" + password.encode()
    ).decode("ascii")
    return smtp.docmd("AUTH", f"PLAIN {blob}")


def _login_auth(smtp: smtplib.SMTP, login: str, password: str):
    """Perform EHLO + AUTH LOGIN with the given credentials."""
    assert smtp.ehlo()[0] == 250
    code, _ = smtp.docmd("AUTH", "LOGIN")
    assert code == 334
    code, _ = smtp.docmd(base64.b64encode(login.encode()).decode("ascii"))
    assert code == 334
    return smtp.docmd(
        base64.b64encode(password.encode()).decode("ascii")
    )


def _only_message(storage, login):
    """Return the single stored message of the mailbox."""
    listing = storage.list_messages(login)
    assert len(listing) == 1
    uid, _size = listing[0]
    return storage.get_message(login, uid)


# --- open mode -----------------------------------------------------------


def test_open_mode_delivers_without_auth(open_server, storage):
    """Open mode: a message without AUTH is accepted and stored."""
    with smtplib.SMTP(open_server.host, open_server.port) as smtp:
        smtp.sendmail(
            "outside@example.com", ["alice@example.local"], MESSAGE
        )
    assert _only_message(storage, "alice") == MESSAGE


def test_open_mode_unknown_recipient_rejected(open_server, storage):
    """Open mode: an unknown recipient gets a 550."""
    with smtplib.SMTP(open_server.host, open_server.port) as smtp:
        with pytest.raises(smtplib.SMTPRecipientsRefused) as excinfo:
            smtp.sendmail(
                "outside@example.com", ["carol@example.local"], MESSAGE
            )
    assert excinfo.value.recipients["carol@example.local"][0] == 550
    assert storage.list_messages("alice") == []


def test_rcpt_wrong_domain_rejected(open_server, storage):
    """A known login with a foreign domain must be refused (no relay)."""
    with smtplib.SMTP(open_server.host, open_server.port) as smtp:
        with pytest.raises(smtplib.SMTPRecipientsRefused) as excinfo:
            smtp.sendmail(
                "outside@example.com", ["alice@evil.example"], MESSAGE
            )
    assert excinfo.value.recipients["alice@evil.example"][0] == 550
    assert storage.list_messages("alice") == []


def test_rcpt_address_case_insensitive(open_server, storage):
    """RCPT in upper case still finds the mailbox."""
    with smtplib.SMTP(open_server.host, open_server.port) as smtp:
        smtp.sendmail(
            "outside@example.com", ["ALICE@EXAMPLE.LOCAL"], MESSAGE
        )
    assert _only_message(storage, "alice") == MESSAGE


# --- auth mode -----------------------------------------------------------


def test_auth_mode_without_auth_rejected(auth_server, storage):
    """Auth mode: sending without AUTH must give 530."""
    with smtplib.SMTP(auth_server.host, auth_server.port) as smtp:
        with pytest.raises(smtplib.SMTPSenderRefused) as excinfo:
            smtp.sendmail(
                "outside@example.com", ["alice@example.local"], MESSAGE
            )
    assert excinfo.value.smtp_code == 530
    assert storage.list_messages("alice") == []


def test_auth_mode_plain_delivers(auth_server, storage):
    """Auth mode: AUTH PLAIN with the right password delivers."""
    with smtplib.SMTP(auth_server.host, auth_server.port) as smtp:
        code, _ = _plain_auth(smtp, "alice", "secret-alice")
        assert code == 235
        smtp.sendmail(
            "outside@example.com", ["alice@example.local"], MESSAGE
        )
    assert _only_message(storage, "alice") == MESSAGE


def test_auth_mode_login_delivers(auth_server, storage):
    """Auth mode: AUTH LOGIN with the right password delivers."""
    with smtplib.SMTP(auth_server.host, auth_server.port) as smtp:
        code, _ = _login_auth(smtp, "alice", "secret-alice")
        assert code == 235
        smtp.sendmail(
            "outside@example.com", ["alice@example.local"], MESSAGE
        )
    assert _only_message(storage, "alice") == MESSAGE


def test_auth_mode_wrong_password_rejected(auth_server, storage):
    """Auth mode: a wrong password must give 535."""
    with smtplib.SMTP(auth_server.host, auth_server.port) as smtp:
        code, _ = _plain_auth(smtp, "alice", "wrong-password")
        assert code == 535
        with pytest.raises(smtplib.SMTPSenderRefused) as excinfo:
            smtp.sendmail(
                "outside@example.com", ["alice@example.local"], MESSAGE
            )
    assert excinfo.value.smtp_code == 530
    assert storage.list_messages("alice") == []


def test_open_mailbox_any_password(auth_server, storage):
    """An open mailbox (empty password) accepts any password."""
    with smtplib.SMTP(auth_server.host, auth_server.port) as smtp:
        code, _ = _plain_auth(smtp, "bob", "whatever")
        assert code == 235
        smtp.sendmail("outside@example.com", ["bob@example.local"], MESSAGE)
    assert _only_message(storage, "bob") == MESSAGE


def test_auth_attempt_validated_in_open_mode(open_server, storage):
    """Even in open mode a bad password in AUTH must fail with 535."""
    with smtplib.SMTP(open_server.host, open_server.port) as smtp:
        code, _ = _plain_auth(smtp, "alice", "wrong-password")
        assert code == 535


# --- delivery ------------------------------------------------------------


def test_two_local_recipients_get_copies(open_server, storage):
    """One message to two recipients is stored in both mailboxes."""
    with smtplib.SMTP(open_server.host, open_server.port) as smtp:
        smtp.sendmail(
            "outside@example.com",
            ["alice@example.local", "bob"],
            MESSAGE,
        )
    assert _only_message(storage, "alice") == MESSAGE
    assert _only_message(storage, "bob") == MESSAGE


def test_console_output_ascii_and_reports_delivery(storage, capsys):
    """All server events are printed as ASCII lines via console.py."""
    server = SMTPServer(_config(True, _free_port()), storage)
    server.start()
    try:
        with smtplib.SMTP(server.host, server.port) as smtp:
            code, _ = _plain_auth(smtp, "alice", "secret-alice")
            assert code == 235
            smtp.sendmail(
                "outside@example.com", ["alice@example.local"], MESSAGE
            )
    finally:
        server.stop()
    out = capsys.readouterr().out
    lines = out.splitlines()
    assert lines
    assert all(line.isascii() for line in lines)
    assert any("SMTP listening on" in line for line in lines)
    assert any("AUTH ok: login=alice" in line for line in lines)
    assert any("message accepted" in line for line in lines)
    assert any("SMTP stopped" in line for line in lines)


# --- malformed / wildcard bind hosts -------------------------------------


def _config_with_host(smtp_host: str, port: int):
    """Config like _config(False, port) but with an explicit smtp_host."""
    config = build_config(
        {
            "settings": {
                "smtp_host": smtp_host,
                "smtp_port": port,
                "smtp_auth_required": False,
                "pop3_auth_required": True,
                "storage_root": "mail_storage",
            },
            "mailboxes": [
                {"login": "alice", "password": "", "domain": "example.local"},
            ],
        }
    )
    return config


def test_malformed_host_typo_binds_all_interfaces(storage, capsys):
    """The typo "0.0.0." must not crash getaddrinfo (errno 11001/Windows).

    It is normalized to the wildcard with a warning; the server then
    starts, accepts connections over the loopback and reports 0.0.0.0.
    """
    server = SMTPServer(_config_with_host("0.0.0.", _free_port()), storage)
    server.start()
    try:
        with smtplib.SMTP("127.0.0.1", server.port) as smtp:
            smtp.sendmail(
                "outside@example.com", ["alice@example.local"], MESSAGE
            )
        assert server.bound_host == "0.0.0.0"
    finally:
        server.stop()
    out = capsys.readouterr().out.splitlines()
    assert any("malformed IPv4" in line for line in out)
    assert any("SMTP listening on 0.0.0.0:" in line for line in out)


def test_wildcard_host_starts_and_delivers(storage, capsys):
    """The literal wildcard 0.0.0.0 starts directly on all interfaces."""
    server = SMTPServer(_config_with_host("0.0.0.0", _free_port()), storage)
    server.start()
    try:
        with smtplib.SMTP("127.0.0.1", server.port) as smtp:
            smtp.sendmail(
                "outside@example.com", ["alice@example.local"], MESSAGE
            )
        assert server.bound_host == "0.0.0.0"
    finally:
        server.stop()
    out = capsys.readouterr().out.splitlines()
    assert any("SMTP listening on 0.0.0.0:" in line for line in out)


def test_bound_host_equals_config_host_before_start(storage):
    """Before the first start the status shows the configured value."""
    server = SMTPServer(_config_with_host("0.0.0.", _free_port()), storage)
    assert server.bound_host == "0.0.0."
