"""End-to-end tests (step 8): the full cycle over real processes.

The earlier modules test the servers and the clients inside the
pytest process; these tests run the real server process instead. One
``python -m mail_server`` process (no subcommands any more) works
from a real config.json file, the mail_server.clients module sends
and fetches against it over TCP, and the letters land in a real
storage directory as .eml files.

Scenarios of the step 8 checklist in PLAN.md:

* open mode (both auth flags false): send -> fetch, the content
  matches;
* password mode (both flags true): send with AUTH -> fetch with the
  mailbox password, the content matches;
* one message to several recipients: every mailbox holds its own
  copy;
* fetch with --delete: the messages are gone, a repeat fetch reports
  an empty mailbox.

One extra test walks the mixed mode of PLAN.md section 5 end to end:
the auth flags are on, but the open mailbox (password "") accepts
any password on SMTP AUTH and on POP3 PASS.

Every test also holds the console contract of the project: all lines
of the server process and of the client output are ASCII only, and no
password ever reaches the output.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import poplib
import signal
import smtplib
import socket
import subprocess
import sys
import threading
import time
from email import policy
from email.message import EmailMessage
from pathlib import Path
from types import SimpleNamespace

import pytest

from mail_server import clients, console
from mail_server.storage import MailStorage

HOST = "127.0.0.1"
PROJECT_ROOT = Path(__file__).resolve().parents[1]
CLI_TIMEOUT = 30.0


# ---- helpers -------------------------------------------------------------


def _free_port() -> int:
    """Pick a free TCP port on 127.0.0.1 for a test server."""
    with socket.socket() as sock:
        sock.bind((HOST, 0))
        return sock.getsockname()[1]


def _config_data(
    smtp_port: int,
    pop3_port: int,
    smtp_auth_required: bool,
    pop3_auth_required: bool,
    storage_root: str,
) -> dict:
    """Config dict with alice (password) and bob (open) on given ports."""
    return {
        "settings": {
            "smtp_host": HOST,
            "smtp_port": smtp_port,
            "pop3_host": HOST,
            "pop3_port": pop3_port,
            "smtp_auth_required": smtp_auth_required,
            "pop3_auth_required": pop3_auth_required,
            "storage_root": storage_root,
        },
        "mailboxes": [
            {"login": "alice", "password": "secret-alice",
             "domain": "example.local"},
            {"login": "bob", "password": "", "domain": "example.local"},
        ],
    }


def _cli_env() -> dict:
    """Environment for a CLI subprocess: the project on PYTHONPATH."""
    env = dict(os.environ)
    env["PYTHONPATH"] = (
        str(PROJECT_ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    )
    return env


def _wait_port(port: int, timeout: float = 20.0) -> bool:
    """True when a TCP connection to HOST:port succeeds in time."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with socket.create_connection((HOST, port), timeout=0.5):
                return True
        except OSError:
            time.sleep(0.05)
    return False


def _assert_ascii(lines: list[bytes], what: str) -> None:
    """Every console line of ``what`` must be ASCII only."""
    assert lines, f"no console output from {what}"
    for line in lines:
        assert line.isascii(), f"non-ASCII {what} line: {line!r}"


class _ServeProcess:
    """One running ``python -m mail_server`` subprocess.

    A background reader thread collects the console lines of the
    process as raw bytes, so a test can inspect what the server has
    printed so far (and check the ASCII-only contract) while the
    process is still running. ``stop()`` sends the stop signal, waits
    for the exit and returns all collected lines.
    """

    def __init__(self, process: subprocess.Popen) -> None:
        self._process = process
        self._lines: list[bytes] = []
        self._stopped = False
        self._reader = threading.Thread(target=self._read, daemon=True)
        self._reader.start()

    def _read(self) -> None:
        stream = self._process.stdout
        if stream is None:  # pragma: no cover - defensive
            return
        for line in stream:
            self._lines.append(line)
        stream.close()

    @property
    def lines(self) -> list[bytes]:
        """The console lines printed so far (a copy)."""
        return list(self._lines)

    @property
    def returncode(self) -> int | None:
        """The exit code of the process; None while it is running."""
        return self._process.poll()

    def stop(self) -> list[bytes]:
        """Stop the process and return all of its console lines."""
        if self._stopped:
            return list(self._lines)
        self._stopped = True
        stop_signal = (
            signal.SIGINT if sys.platform == "win32" else signal.SIGTERM
        )
        self._process.send_signal(stop_signal)
        try:
            self._process.wait(timeout=CLI_TIMEOUT)
        except subprocess.TimeoutExpired:  # pragma: no cover - hang
            self._process.kill()
            self._process.wait()
        self._reader.join(timeout=5.0)
        return list(self._lines)


class _E2E:
    """One end-to-end environment: a serve process plus its config."""

    def __init__(
        self, serve: _ServeProcess, workdir: Path, smtp_port: int,
        pop3_port: int,
    ) -> None:
        self.serve = serve
        self.workdir = workdir
        self.config_path = workdir / "config.json"
        self.storage_root = workdir / "mail_storage"
        self.smtp_port = smtp_port
        self.pop3_port = pop3_port

    def _captured(self, code: int, buffer: io.StringIO) -> SimpleNamespace:
        """Mimic a CLI CompletedProcess from captured console output."""
        return SimpleNamespace(
            returncode=code,
            stdout=buffer.getvalue().encode("ascii", "backslashreplace"),
            stderr=b"",
        )

    def send(
        self,
        recipient: str = "alice@example.local",
        subject: str = "e2e hello",
        body: str = "end to end body",
        user: str | None = None,
        password: str | None = None,
        sender: str = "outside@example.com",
    ) -> SimpleNamespace:
        """Send via mail_server.clients against the running serve process."""
        buffer = io.StringIO()
        try:
            with contextlib.redirect_stdout(buffer):
                refused = clients.send_message(
                    HOST, self.smtp_port, sender, recipient, subject, body,
                    user=user, password=password,
                )
        except (smtplib.SMTPException, OSError) as exc:
            with contextlib.redirect_stdout(buffer):
                console.err(f"send: {type(exc).__name__}: {exc}")
            return self._captured(1, buffer)
        return self._captured(1 if refused else 0, buffer)

    def fetch(
        self, user: str, *, password: str | None = None,
        delete: bool = False,
    ) -> SimpleNamespace:
        """Fetch via mail_server.clients against the running serve process."""
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            try:
                messages = clients.fetch_messages(
                    HOST, self.pop3_port, user, password, delete=delete
                )
            except (poplib.error_proto, OSError) as exc:
                console.err(f"fetch: {exc}")
                return self._captured(1, buffer)
            if not messages:
                console.log(f"fetch: mailbox {user} is empty")
                return self._captured(0, buffer)
            for message in messages:
                console.log(clients.describe_message(message))
            return self._captured(0, buffer)

    def storage(self) -> MailStorage:
        """A MailStorage view of the real storage directory."""
        return MailStorage(self.storage_root)


# ---- fixtures ------------------------------------------------------------


@pytest.fixture()
def e2e_factory(tmp_path):
    """Factory: start a real serve process for one config on free ports."""
    started: list[_E2E] = []

    def _make(
        smtp_auth_required: bool, pop3_auth_required: bool
    ) -> _E2E:
        smtp_port = _free_port()
        pop3_port = _free_port()
        workdir = tmp_path / f"e2e-{smtp_port}"
        workdir.mkdir()
        data = _config_data(
            smtp_port,
            pop3_port,
            smtp_auth_required,
            pop3_auth_required,
            str(workdir / "mail_storage"),
        )
        config_path = workdir / "config.json"
        config_path.write_text(json.dumps(data), encoding="utf-8")

        process = subprocess.Popen(
            [sys.executable, "-m", "mail_server",
             "--config", str(config_path)],
            cwd=str(PROJECT_ROOT),
            env=_cli_env(),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )
        serve = _ServeProcess(process)
        assert _wait_port(smtp_port), "SMTP port never opened"
        assert _wait_port(pop3_port), "POP3 port never opened"

        env = _E2E(
            serve=serve,
            workdir=workdir,
            smtp_port=smtp_port,
            pop3_port=pop3_port,
        )
        started.append(env)
        return env

    yield _make
    for env in started:
        env.serve.stop()


@pytest.fixture()
def open_e2e(e2e_factory):
    """End-to-end environment with both auth flags false."""
    return e2e_factory(False, False)


@pytest.fixture()
def auth_e2e(e2e_factory):
    """End-to-end environment with both auth flags true."""
    return e2e_factory(True, True)


# --- open mode (both auth flags false) -------------------------------------


def test_open_mode_roundtrip(open_e2e):
    """Checklist: open mode; send -> fetch; the content matches."""
    sent = open_e2e.send(
        subject="open mode hello",
        body="first line\nsecond line",
    )
    assert sent.returncode == 0
    assert b"SMTP client: message accepted" in sent.stdout
    assert sent.stdout.isascii()
    assert sent.stderr.isascii()

    fetched = open_e2e.fetch("alice")
    assert fetched.returncode == 0
    assert b"message 1 (" in fetched.stdout
    assert b"From: outside@example.com" in fetched.stdout
    assert b"To: alice@example.local" in fetched.stdout
    assert b"Subject: open mode hello" in fetched.stdout
    assert b"  first line" in fetched.stdout
    assert b"  second line" in fetched.stdout
    assert fetched.stdout.isascii()
    assert fetched.stderr.isascii()

    # The stored .eml holds what the SMTP client submitted.
    storage = open_e2e.storage()
    listing = storage.list_messages("alice")
    assert len(listing) == 1
    raw = storage.get_message("alice", listing[0][0])
    assert b"Subject: open mode hello" in raw
    assert b"first line" in raw

    # The serve process logged the delivery and stayed ASCII.
    lines = open_e2e.serve.lines
    _assert_ascii(lines, "serve")
    assert any(b"SMTP listening on" in line for line in lines)
    assert any(b"POP3 listening on" in line for line in lines)
    assert any(
        b"message accepted: from=outside@example.com to=alice" in line
        for line in lines
    )


# --- password mode (both auth flags true) -----------------------------------


def test_auth_mode_roundtrip(auth_e2e):
    """Checklist: password mode; send with AUTH -> fetch with the password."""
    # Without AUTH nothing is delivered.
    refused = auth_e2e.send(subject="no auth")
    assert refused.returncode == 1
    assert auth_e2e.storage().list_messages("alice") == []

    # With the right password the message goes through.
    sent = auth_e2e.send(
        subject="auth mode hello",
        body="secret body line",
        user="alice",
        password="secret-alice",
    )
    assert sent.returncode == 0
    assert b"SMTP client: message accepted" in sent.stdout
    assert b"secret-alice" not in sent.stdout
    assert sent.stdout.isascii()

    # A wrong POP3 password is refused, the message survives it.
    wrong = auth_e2e.fetch("alice", password="wrong-password")
    assert wrong.returncode == 1
    assert b"wrong-password" not in wrong.stdout
    assert wrong.stdout.isascii()
    assert len(auth_e2e.storage().list_messages("alice")) == 1

    # The right password returns the message.
    fetched = auth_e2e.fetch("alice", password="secret-alice")
    assert fetched.returncode == 0
    assert b"Subject: auth mode hello" in fetched.stdout
    assert b"  secret body line" in fetched.stdout
    assert b"secret-alice" not in fetched.stdout
    assert fetched.stdout.isascii()

    lines = auth_e2e.serve.lines
    _assert_ascii(lines, "serve")
    assert any(b"AUTH ok: login=alice" in line for line in lines)
    assert any(
        b"message accepted: from=outside@example.com to=alice" in line
        for line in lines
    )


# --- one message, several recipients ----------------------------------------


def test_multiple_recipients_roundtrip(open_e2e):
    """Checklist: one message to several recipients; a copy in each mailbox.

    The clients module sends to a single recipient, so the message with
    two RCPT TO addresses goes over raw SMTP, the way an MUA would
    submit it.
    """
    message = EmailMessage()
    message["From"] = "outside@example.com"
    message["To"] = "alice@example.local, bob@example.local"
    message["Subject"] = "one for both"
    message.set_content("shared body line")
    raw = message.as_bytes(policy=policy.SMTP)

    with smtplib.SMTP(HOST, open_e2e.smtp_port, timeout=10.0) as smtp:
        assert smtp.ehlo()[0] == 250
        smtp.sendmail(
            "outside@example.com",
            ["alice@example.local", "bob@example.local"],
            raw,
        )

    # Every recipient can fetch his own copy.
    for user in ("alice", "bob"):
        fetched = open_e2e.fetch(user)
        assert fetched.returncode == 0
        assert b"Subject: one for both" in fetched.stdout
        assert b"To: alice@example.local" in fetched.stdout
        assert b"  shared body line" in fetched.stdout
        assert fetched.stdout.isascii()

    # One .eml file in every mailbox, both byte-identical to the wire.
    storage = open_e2e.storage()
    alice_listing = storage.list_messages("alice")
    bob_listing = storage.list_messages("bob")
    assert len(alice_listing) == 1
    assert len(bob_listing) == 1
    assert storage.get_message("alice", alice_listing[0][0]) == raw
    assert storage.get_message("bob", bob_listing[0][0]) == raw

    lines = open_e2e.serve.lines
    _assert_ascii(lines, "serve")
    assert any(
        b"message accepted: from=outside@example.com to=alice,bob" in line
        for line in lines
    )


# --- fetch --delete ----------------------------------------------------------


def test_fetch_delete_empties_mailbox(open_e2e):
    """Checklist: fetch --delete; the repeat fetch reports an empty mailbox."""
    sent = open_e2e.send(subject="delete me", body="gone after fetch")
    assert sent.returncode == 0

    deleted = open_e2e.fetch("alice", delete=True)
    assert deleted.returncode == 0
    assert b"Subject: delete me" in deleted.stdout
    assert b"gone after fetch" in deleted.stdout
    assert b"marked 1 message(s) for deletion" in deleted.stdout
    assert deleted.stdout.isascii()
    assert open_e2e.storage().list_messages("alice") == []

    again = open_e2e.fetch("alice")
    assert again.returncode == 0
    assert b"mailbox alice is empty" in again.stdout
    assert again.stdout.isascii()

    # The serve process saw the UPDATE, stayed ASCII and stops with 0.
    lines = open_e2e.serve.stop()
    _assert_ascii(lines, "serve")
    assert open_e2e.serve.returncode == 0
    assert any(
        b"POP3 update (alice): deleted 1 message(s)" in line
        for line in lines
    )
    assert any(b"serve: stop signal received, shutting down" in line
               for line in lines)
    assert any(b"SMTP stopped" in line for line in lines)
    assert any(b"POP3 stopped" in line for line in lines)


# --- mixed mode: auth flags on, open mailbox ---------------------------------


def test_mixed_mode_open_mailbox_roundtrip(auth_e2e):
    """Bonus: with the auth flags on, an open mailbox takes any password.

    The mailbox bob has the empty password, so SMTP AUTH and POP3 PASS
    accept whatever password the client sends (PLAN.md, section 5).
    """
    sent = auth_e2e.send(
        recipient="bob@example.local",
        subject="mixed mode hello",
        body="any password works for bob",
        user="bob",
        password="not-the-stored-one",
    )
    assert sent.returncode == 0
    assert b"SMTP client: message accepted" in sent.stdout
    assert b"not-the-stored-one" not in sent.stdout

    fetched = auth_e2e.fetch("bob", password="also-not-the-stored-one")
    assert fetched.returncode == 0
    assert b"Subject: mixed mode hello" in fetched.stdout
    assert b"  any password works for bob" in fetched.stdout
    assert b"also-not-the-stored-one" not in fetched.stdout
    assert fetched.stdout.isascii()

    lines = auth_e2e.serve.lines
    _assert_ascii(lines, "serve")
    assert any(b"AUTH ok: login=bob" in line for line in lines)
