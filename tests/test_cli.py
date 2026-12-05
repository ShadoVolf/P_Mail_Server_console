"""Tests for the command line interface (steps 1 and 7).

Step 1 smoke test: the mail_server package imports. Step 7 CLI tests
follow the checklist of PLAN.md:

* ``python -m mail_server --help`` exits with code 0 (also checked
  for every subcommand);
* ``serve`` prints ``SMTP listening`` and ``POP3 listening`` lines
  and stops cleanly on SIGINT (and SIGTERM) with exit code 0;
* ``send`` through the real CLI process delivers a message, checked
  directly in the storage;
* ``fetch`` through the CLI prints the message, the Subject line
  included;
* the whole output of serve / send / fetch is ASCII only
  (``bytes.isascii()``), even for a message with a non-ASCII
  subject and body.

Extra checks of the same surface: the default --config value
(config.json in the working directory), exit codes (1 on refused
AUTH or a wrong POP3 password, 2 on a missing config file) and
the --list-only / --delete / --limit options.
"""

from __future__ import annotations

import importlib
import json
import os
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from mail_server import clients
from mail_server.config import build_config
from mail_server.pop3_server import POP3Server
from mail_server.smtp_server import SMTPServer
from mail_server.storage import MailStorage

PROJECT_ROOT = Path(__file__).resolve().parents[1]
HOST = "127.0.0.1"

CLI_TIMEOUT = 30.0


def test_mail_server_package_imports():
    """The mail_server package must be importable."""
    module = importlib.import_module("mail_server")
    assert module is not None


# ---- helpers -------------------------------------------------------------


def _free_port() -> int:
    """Pick a free TCP port on 127.0.0.1 for a test server."""
    with socket.socket() as sock:
        sock.bind((HOST, 0))
        return sock.getsockname()[1]


def _config_data(
    smtp_port: int,
    pop3_port: int,
    smtp_auth_required: bool = False,
    pop3_auth_required: bool = False,
    storage_root: str = "mail_storage",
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


def _write_config(
    path: Path,
    smtp_port: int,
    pop3_port: int,
    smtp_auth_required: bool = False,
    pop3_auth_required: bool = False,
    storage_root: str = "mail_storage",
) -> None:
    """Write one config.json for the CLI process."""
    data = _config_data(
        smtp_port,
        pop3_port,
        smtp_auth_required,
        pop3_auth_required,
        storage_root,
    )
    path.write_text(json.dumps(data), encoding="utf-8")


def _cli_env() -> dict:
    """Environment for a CLI subprocess: the project on PYTHONPATH."""
    env = dict(os.environ)
    env["PYTHONPATH"] = (
        str(PROJECT_ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    )
    return env


def _run_cli(
    *arguments: str,
    cwd: Path = PROJECT_ROOT,
    timeout: float = CLI_TIMEOUT,
) -> subprocess.CompletedProcess:
    """Run ``python -m mail_server <arguments>`` and wait for the exit."""
    return subprocess.run(
        [sys.executable, "-m", "mail_server", *arguments],
        cwd=str(cwd),
        env=_cli_env(),
        capture_output=True,
        timeout=timeout,
    )


def _start_serve(config_path: Path) -> subprocess.Popen:
    """Start ``python -m mail_server serve`` with piped output."""
    return subprocess.Popen(
        [sys.executable, "-m", "mail_server", "serve",
         "--config", str(config_path)],
        cwd=str(PROJECT_ROOT),
        env=_cli_env(),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )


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


# ---- in-process servers for send / fetch tests --------------------------


@pytest.fixture()
def make_env(tmp_path):
    """Factory: in-process servers plus a matching CLI config.json."""
    environments: list[SimpleNamespace] = []

    def _make(smtp_auth_required: bool, pop3_auth_required: bool):
        smtp_port = _free_port()
        pop3_port = _free_port()
        storage_root = tmp_path / "mail_storage"
        data = _config_data(
            smtp_port,
            pop3_port,
            smtp_auth_required,
            pop3_auth_required,
            str(storage_root),
        )
        config = build_config(data)
        config_path = tmp_path / f"config-{smtp_port}.json"
        config_path.write_text(json.dumps(data), encoding="utf-8")
        storage = MailStorage(storage_root)
        smtp = SMTPServer(config, storage)
        pop = POP3Server(config, storage)
        smtp.start()
        pop.start()
        env = SimpleNamespace(
            smtp=smtp,
            pop=pop,
            storage=storage,
            config_path=config_path,
            smtp_port=smtp_port,
            pop3_port=pop3_port,
        )
        environments.append(env)
        return env

    yield _make
    for env in environments:
        env.smtp.stop()
        env.pop.stop()


@pytest.fixture()
def open_env(make_env):
    """Servers with both auth flags false (open mode)."""
    return make_env(False, False)


@pytest.fixture()
def auth_env(make_env):
    """Servers with both auth flags true."""
    return make_env(True, True)


# ---- help ----------------------------------------------------------------


@pytest.mark.parametrize(
    "argv",
    [
        ["--help"],
        ["serve", "--help"],
        ["send", "--help"],
        ["fetch", "--help"],
    ],
)
def test_help_exits_with_code_zero(argv):
    """Checklist: python -m mail_server --help exits with code 0."""
    result = _run_cli(*argv)
    assert result.returncode == 0
    assert result.stdout
    assert b"usage" in result.stdout
    assert result.stdout.isascii()


# ---- serve ---------------------------------------------------------------


@pytest.mark.parametrize("stop_signal", [signal.SIGINT, signal.SIGTERM])
def test_serve_listens_and_stops_on_signal(tmp_path, stop_signal):
    """Checklist: serve prints the listening lines and stops on the signal.

    SIGTERM is a bonus check of the same shutdown path; Windows has
    no working SIGTERM, so it is skipped there.
    """
    if stop_signal == signal.SIGTERM and sys.platform == "win32":
        pytest.skip("SIGTERM is not supported on Windows")

    smtp_port = _free_port()
    pop3_port = _free_port()
    config_path = tmp_path / "config.json"
    _write_config(
        config_path,
        smtp_port,
        pop3_port,
        storage_root=str(tmp_path / "mail_storage"),
    )

    process = _start_serve(config_path)
    try:
        assert _wait_port(smtp_port), "SMTP port never opened"
        assert _wait_port(pop3_port), "POP3 port never opened"
        process.send_signal(stop_signal)
        stdout, _ = process.communicate(timeout=CLI_TIMEOUT)
        returncode = process.returncode
    finally:
        if process.poll() is None:  # pragma: no cover - failure cleanup
            process.kill()
            process.communicate()

    assert returncode == 0
    assert b"SMTP listening on" in stdout
    assert b"POP3 listening on" in stdout
    assert b"SMTP stopped" in stdout
    assert b"POP3 stopped" in stdout
    assert stdout.isascii()


@pytest.mark.parametrize("command", ["serve", "send", "fetch"])
def test_missing_config_fails_without_starting(tmp_path, command):
    """A missing config file is exit code 2; no server is started."""
    arguments = ["--config", str(tmp_path / "missing.json")]
    if command == "send":
        arguments += ["--from", "outside@example.com",
                      "--to", "alice@example.local"]
    if command == "fetch":
        arguments += ["--user", "alice"]
    result = _run_cli(command, *arguments)
    assert result.returncode == 2
    assert b"config error" in result.stdout
    assert b"listening" not in result.stdout
    assert result.stdout.isascii()
    assert result.stderr.isascii()


# ---- send ----------------------------------------------------------------


def test_send_cli_delivers_message(open_env):
    """Checklist: send through the CLI delivers into the storage."""
    result = _run_cli(
        "send",
        "--config", str(open_env.config_path),
        "--from", "outside@example.com",
        "--to", "alice@example.local",
        "--subject", "cli hello",
        "--body", "sent from the CLI",
    )
    assert result.returncode == 0
    assert result.stdout.isascii()
    messages = open_env.storage.list_messages("alice")
    assert len(messages) == 1
    raw = open_env.storage.get_message("alice", messages[0][0])
    assert b"Subject: cli hello" in raw
    assert b"sent from the CLI" in raw


def test_send_cli_uses_default_config_file(open_env, tmp_path):
    """--config defaults to config.json in the working directory."""
    default_path = tmp_path / "config.json"
    default_path.write_text(
        open_env.config_path.read_text(encoding="utf-8"), encoding="utf-8"
    )
    result = _run_cli(
        "send",
        "--from", "outside@example.com",
        "--to", "bob@example.local",
        "--subject", "default config",
        "--body", "no --config passed",
        cwd=tmp_path,
    )
    assert result.returncode == 0
    assert len(open_env.storage.list_messages("bob")) == 1


def test_send_cli_auth_modes(auth_env):
    """Without credentials AUTH is required (exit 1); with them (exit 0)."""
    refused = _run_cli(
        "send",
        "--config", str(auth_env.config_path),
        "--from", "outside@example.com",
        "--to", "alice@example.local",
        "--subject", "needs auth",
        "--body", "no credentials",
    )
    assert refused.returncode == 1
    assert refused.stdout.isascii()
    assert auth_env.storage.list_messages("alice") == []

    accepted = _run_cli(
        "send",
        "--config", str(auth_env.config_path),
        "--from", "outside@example.com",
        "--to", "alice@example.local",
        "--subject", "with auth",
        "--body", "alice authenticated",
        "--user", "alice",
        "--password", "secret-alice",
    )
    assert accepted.returncode == 0
    assert accepted.stdout.isascii()
    assert "secret-alice".encode() not in accepted.stdout
    assert len(auth_env.storage.list_messages("alice")) == 1


# ---- fetch ---------------------------------------------------------------


def test_fetch_cli_prints_message(open_env):
    """Checklist: fetch through the CLI prints the Subject line."""

    assert clients.send_message(
        open_env.smtp.host,
        open_env.smtp.port,
        "outside@example.com",
        "alice@example.local",
        "cli fetch test",
        "body of the fetched message",
    ) == {}

    result = _run_cli(
        "fetch",
        "--config", str(open_env.config_path),
        "--user", "alice",
        "--password", "secret-alice",
    )
    assert result.returncode == 0
    assert result.stdout.isascii()
    assert b"Subject: cli fetch test" in result.stdout
    assert b"body of the fetched message" in result.stdout


def test_fetch_cli_list_only(open_env):
    """--list-only prints one line per message without the bodies."""

    for index in (1, 2):
        assert clients.send_message(
            open_env.smtp.host,
            open_env.smtp.port,
            "outside@example.com",
            "alice@example.local",
            f"listing {index}",
            f"secret body line {index}",
        ) == {}

    result = _run_cli(
        "fetch",
        "--config", str(open_env.config_path),
        "--user", "alice",
        "--list-only",
    )
    assert result.returncode == 0
    assert result.stdout.isascii()
    assert b"message 1 (" in result.stdout
    assert b"message 2 (" in result.stdout
    assert b"Subject: listing 1" in result.stdout
    assert b"Subject: listing 2" in result.stdout
    assert b"secret body line" not in result.stdout
    # Nothing is deleted by a plain listing.
    assert len(open_env.storage.list_messages("alice")) == 2


def test_fetch_cli_delete_removes_messages(open_env):
    """--delete removes the fetched messages from the storage."""

    assert clients.send_message(
        open_env.smtp.host,
        open_env.smtp.port,
        "outside@example.com",
        "alice@example.local",
        "delete me",
        "gone after fetch",
    ) == {}

    result = _run_cli(
        "fetch",
        "--config", str(open_env.config_path),
        "--user", "alice",
        "--delete",
    )
    assert result.returncode == 0
    assert open_env.storage.list_messages("alice") == []


def test_fetch_cli_wrong_password_exits_nonzero(auth_env):
    """A wrong POP3 password is exit code 1; the right one is 0."""

    assert clients.send_message(
        auth_env.smtp.host,
        auth_env.smtp.port,
        "outside@example.com",
        "alice@example.local",
        "auth fetch",
        "body",
        user="alice",
        password="secret-alice",
    ) == {}

    wrong = _run_cli(
        "fetch",
        "--config", str(auth_env.config_path),
        "--user", "alice",
        "--password", "wrong-password",
    )
    assert wrong.returncode == 1
    assert wrong.stdout.isascii()
    assert "wrong-password".encode() not in wrong.stdout
    # The message survives a failed login.
    assert len(auth_env.storage.list_messages("alice")) == 1

    right = _run_cli(
        "fetch",
        "--config", str(auth_env.config_path),
        "--user", "alice",
        "--password", "secret-alice",
    )
    assert right.returncode == 0


# ---- ASCII only output ---------------------------------------------------


def test_cli_output_stays_ascii_for_non_ascii_message(open_env):
    """Checklist: the whole CLI output is ASCII even for Cyrillic text."""
    sent = _run_cli(
        "send",
        "--config", str(open_env.config_path),
        "--from", "outside@example.com",
        "--to", "alice@example.local",
        "--subject", "Тема письма",
        "--body", "Первая строка",
    )
    assert sent.returncode == 0
    assert sent.stdout.isascii()
    assert sent.stderr.isascii()

    fetched = _run_cli(
        "fetch",
        "--config", str(open_env.config_path),
        "--user", "alice",
    )
    assert fetched.returncode == 0
    assert fetched.stdout.isascii()
    assert fetched.stderr.isascii()
    # The non-ASCII subject is escaped, never printed as raw UTF-8.
    assert b"Subject: \\u0422\\u0435\\u043c" in fetched.stdout
    assert "Тема".encode("utf-8") not in fetched.stdout
    assert "Первая".encode("utf-8") not in fetched.stdout
