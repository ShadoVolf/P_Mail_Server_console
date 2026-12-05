"""Tests for mail_server.clients (step 6).

Covers the six checklist scenarios of step 6 in PLAN.md (send without
a password, send with AUTH, fetch of a sent message, fetch with
limit, fetch with top_lines, fetch with delete) plus extra checks of
the same API: a refused recipient of send_message, a wrong AUTH
password, wrong and unknown POP3 credentials, the size of a fetched
message, a non-ASCII message end to end, and the ASCII-only console
output of both clients without password leaks.
"""

from __future__ import annotations

import email.utils
import poplib
import socket
import smtplib

import pytest

from mail_server import clients
from mail_server.config import build_config
from mail_server.pop3_server import POP3Server
from mail_server.smtp_server import SMTPServer
from mail_server.storage import MailStorage

HOST = "127.0.0.1"

BODY = "line one\nline two\nline three\nline four\n"


def _free_port() -> int:
    """Pick a free TCP port on 127.0.0.1 for a test server."""
    with socket.socket() as sock:
        sock.bind((HOST, 0))
        return sock.getsockname()[1]


def _config(smtp_auth_required: bool, pop3_auth_required: bool):
    """Config with alice (password) and bob (open) on free ports."""
    return build_config(
        {
            "settings": {
                "smtp_host": HOST,
                "pop3_host": HOST,
                "smtp_port": _free_port(),
                "pop3_port": _free_port(),
                "smtp_auth_required": smtp_auth_required,
                "pop3_auth_required": pop3_auth_required,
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


def _serve(config, storage):
    """Start the SMTP and POP3 servers for one config; return both."""
    smtp = SMTPServer(config, storage)
    pop = POP3Server(config, storage)
    smtp.start()
    pop.start()
    return smtp, pop


@pytest.fixture()
def open_servers(storage):
    """SMTP and POP3 with smtp_auth_required=false / pop3_auth_required=false."""
    smtp, pop = _serve(_config(False, False), storage)
    yield smtp, pop
    smtp.stop()
    pop.stop()


@pytest.fixture()
def auth_servers(storage):
    """SMTP and POP3 with smtp_auth_required=true / pop3_auth_required=true."""
    smtp, pop = _serve(_config(True, True), storage)
    yield smtp, pop
    smtp.stop()
    pop.stop()


def _send(smtp, subject="hello", body=BODY, user=None, password=None):
    """Send one message to alice through the console client."""
    return clients.send_message(
        smtp.host,
        smtp.port,
        "outside@example.com",
        "alice@example.local",
        subject,
        body,
        user=user,
        password=password,
    )


# --- sending -------------------------------------------------------------


def test_send_without_password_to_open_server(open_servers, storage):
    """Checklist: an open server accepts a message without AUTH."""
    smtp, _pop = open_servers
    refused = _send(smtp)
    assert refused == {}
    assert len(storage.list_messages("alice")) == 1


def test_send_with_auth(auth_servers, storage):
    """Checklist: AUTH PLAIN with the right password delivers the message."""
    smtp, _pop = auth_servers
    refused = _send(smtp, user="alice", password="secret-alice")
    assert refused == {}
    assert len(storage.list_messages("alice")) == 1


def test_send_with_wrong_password_raises(auth_servers, storage):
    """A wrong password fails PLAIN and LOGIN and raises 535."""
    smtp, _pop = auth_servers
    with pytest.raises(smtplib.SMTPAuthenticationError) as excinfo:
        _send(smtp, user="alice", password="wrong-password")
    assert excinfo.value.smtp_code == 535
    assert storage.list_messages("alice") == []


def test_send_refused_recipient_returns_codes(open_servers, storage):
    """An unknown recipient is returned as a refused dict with its code."""
    smtp, _pop = open_servers
    refused = clients.send_message(
        smtp.host,
        smtp.port,
        "outside@example.com",
        "carol@example.local",
        "hello",
        BODY,
    )
    assert refused == {"carol@example.local": (550, "5.1.1 No such user")}
    assert storage.list_messages("alice") == []


# --- fetching ------------------------------------------------------------


def test_fetch_returns_sent_message(auth_servers, storage):
    """Checklist: fetch returns the sent message; headers and body match."""
    smtp, pop = auth_servers
    refused = _send(smtp, subject="hello client", user="alice",
                    password="secret-alice")
    assert refused == {}

    messages = clients.fetch_messages(pop.host, pop.port, "alice", "secret-alice")
    assert len(messages) == 1
    message = messages[0]
    assert message.number == 1
    assert message.from_ == "outside@example.com"
    assert message.to == "alice@example.local"
    assert message.subject == "hello client"
    assert email.utils.parsedate(message.date) is not None
    assert message.body == BODY
    # The fetched size equals the stored message byte for byte.
    listing = storage.list_messages("alice")
    assert message.size == listing[0][1]


def test_fetch_with_limit(open_servers, storage):
    """Checklist: fetch with limit returns only the first messages."""
    smtp, pop = open_servers
    for index in (1, 2, 3):
        assert _send(smtp, subject=f"message {index}", body=f"body {index}") == {}

    messages = clients.fetch_messages(pop.host, pop.port, "alice", limit=2)
    assert [m.number for m in messages] == [1, 2]
    assert [m.subject for m in messages] == ["message 1", "message 2"]
    assert len(storage.list_messages("alice")) == 3


def test_fetch_with_top_lines(open_servers, storage):
    """Checklist: fetch with top_lines returns only the first body lines."""
    smtp, pop = open_servers
    assert _send(smtp, subject="top test") == {}

    messages = clients.fetch_messages(pop.host, pop.port, "alice", top_lines=2)
    assert len(messages) == 1
    assert messages[0].subject == "top test"
    # k fetched body lines keep their line endings, as on the wire.
    assert messages[0].body == "line one\nline two\n"

    headers_only = clients.fetch_messages(
        pop.host, pop.port, "alice", top_lines=0
    )
    assert len(headers_only) == 1
    assert headers_only[0].subject == "top test"
    assert headers_only[0].body == ""


def test_fetch_delete_empties_mailbox(open_servers, storage):
    """Checklist: fetch with delete=True; a repeat fetch is empty."""
    smtp, pop = open_servers
    assert _send(smtp, subject="bye bye") == {}

    messages = clients.fetch_messages(pop.host, pop.port, "alice", delete=True)
    assert len(messages) == 1
    assert storage.list_messages("alice") == []

    again = clients.fetch_messages(pop.host, pop.port, "alice")
    assert again == []


def test_fetch_wrong_password_raises(auth_servers, storage):
    """A wrong POP3 password raises poplib.error_proto; nothing is lost."""
    smtp, pop = auth_servers
    assert _send(smtp, user="alice", password="secret-alice") == {}

    with pytest.raises(poplib.error_proto):
        clients.fetch_messages(pop.host, pop.port, "alice", "wrong-password")
    assert len(storage.list_messages("alice")) == 1


def test_fetch_unknown_user_raises(auth_servers):
    """USER of an unknown mailbox raises poplib.error_proto."""
    _smtp, pop = auth_servers
    with pytest.raises(poplib.error_proto):
        clients.fetch_messages(pop.host, pop.port, "carol", "whatever")


# --- describe and console ------------------------------------------------


def test_describe_message_is_ascii(open_servers, storage):
    """describe_message stays ASCII for a Russian subject and body."""
    smtp, pop = open_servers
    refused = clients.send_message(
        smtp.host,
        smtp.port,
        "outside@example.com",
        "alice@example.local",
        "Тема письма",
        "Первая строка\nВторая строка\n",
    )
    assert refused == {}

    messages = clients.fetch_messages(pop.host, pop.port, "alice")
    assert len(messages) == 1
    message = messages[0]
    assert message.subject == "Тема письма"
    assert message.body == "Первая строка\nВторая строка\n"

    text = clients.describe_message(message)
    assert text.isascii()
    assert "Subject:" in text
    assert "From: outside@example.com" in text
    assert "Тема письма" not in text  # escaped, no raw Cyrillic
    assert "Первая строка" not in text


def test_console_output_ascii_and_no_passwords(open_servers, capsys):
    """Both clients print ASCII-only lines and never log passwords."""
    smtp, pop = open_servers
    refused = clients.send_message(
        smtp.host,
        smtp.port,
        "outside@example.com",
        "bob@example.local",
        "hello bob",
        BODY,
        user="bob",
        password="open-sesame",
    )
    assert refused == {}
    messages = clients.fetch_messages(pop.host, pop.port, "bob", "open-sesame")
    assert len(messages) == 1
    assert "hello bob" in clients.describe_message(messages[0])

    out = capsys.readouterr().out
    lines = out.splitlines()
    assert lines
    assert all(line.isascii() for line in lines)
    assert "open-sesame" not in out
    assert any("SMTP client: message accepted" in line for line in lines)
    assert any("fetched 1 message(s)" in line for line in lines)
