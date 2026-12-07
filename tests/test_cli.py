"""Tests for the entry point (steps 1 and 7, after the CLI cleanup).

Step 1 smoke test: the mail_server package imports. The entry point
no longer has subcommands: ``python -m mail_server`` (or the frozen
exe without arguments) starts the SMTP, POP3 and web UI servers right
away, and a leading legacy ``serve`` argument is still accepted.
Checked here:

* ``python -m mail_server --help`` exits with code 0;
* the default run prints ``SMTP listening`` and ``POP3 listening``
  lines plus the ``Web console:`` link and stops cleanly on SIGINT
  (and SIGTERM) with exit code 0;
* the legacy ``serve`` argument behaves exactly the same way;
* a missing config file is exit code 2 without starting any server;
* the whole output is ASCII only (``bytes.isascii()``).

Sending and receiving through the mail_server.clients module is
covered by tests/test_clients.py; the full cycle over real processes
lives in tests/test_e2e.py.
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

import pytest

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


def _start_serve(config_path: Path, *leading: str) -> subprocess.Popen:
    """Start the server process with piped output.

    ``leading`` allows the legacy ``serve`` argument to be exercised;
    by default the process starts without any command, the way the
    frozen exe is launched.
    """
    return subprocess.Popen(
        [sys.executable, "-m", "mail_server", *leading,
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


# ---- help ----------------------------------------------------------------


def test_help_exits_with_code_zero():
    """python -m mail_server --help exits with code 0."""
    result = _run_cli("--help")
    assert result.returncode == 0
    assert result.stdout
    assert b"usage" in result.stdout
    assert result.stdout.isascii()


# ---- serve (the default run) ---------------------------------------------


@pytest.mark.parametrize("leading", [[], ["serve"]])
@pytest.mark.parametrize("stop_signal", [signal.SIGINT, signal.SIGTERM])
def test_serve_listens_and_stops_on_signal(tmp_path, leading, stop_signal):
    """The default run prints the listening lines and stops on the signal.

    The same run must work with no arguments at all (the frozen exe
    case) and with the legacy leading ``serve`` argument. SIGTERM is a
    bonus check of the same shutdown path; Windows has no working
    SIGTERM, so it is skipped there.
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

    process = _start_serve(config_path, *leading)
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


def test_serve_prints_web_console_link(tmp_path):
    """The console shows the web interface link when webui is enabled."""
    smtp_port = _free_port()
    pop3_port = _free_port()
    data = _config_data(
        smtp_port,
        pop3_port,
        storage_root=str(tmp_path / "mail_storage"),
    )
    # The web UI is enabled by default in build_config; give it a free
    # port so the link points somewhere reachable.
    web_port = _free_port()
    data["webui"] = {
        "enabled": True,
        "auth_enabled": False,
        "host": HOST,
        "port": web_port,
    }
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps(data), encoding="utf-8")

    process = _start_serve(config_path)
    try:
        assert _wait_port(smtp_port), "SMTP port never opened"
        assert _wait_port(pop3_port), "POP3 port never opened"
        assert _wait_port(web_port), "web UI port never opened"
        process.send_signal(signal.SIGINT)
        stdout, _ = process.communicate(timeout=CLI_TIMEOUT)
        returncode = process.returncode
    finally:
        if process.poll() is None:  # pragma: no cover - failure cleanup
            process.kill()
            process.communicate()

    assert returncode == 0
    assert f"Web console: http://{HOST}:{web_port}".encode() in stdout
    assert stdout.isascii()


def test_missing_config_fails_without_starting(tmp_path):
    """A missing config file is exit code 2; no server is started."""
    result = _run_cli("--config", str(tmp_path / "missing.json"))
    assert result.returncode == 2
    assert b"config error" in result.stdout
    assert b"listening" not in result.stdout
    assert result.stdout.isascii()
    assert result.stderr.isascii()


def test_unknown_command_still_fails_cleanly(tmp_path):
    """Removed commands (send/fetch) are no longer available."""
    result = _run_cli("send", "--config", str(tmp_path / "missing.json"))
    assert result.returncode != 0
    assert result.stderr.isascii()
