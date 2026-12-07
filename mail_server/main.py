"""CLI entry point for P Mail Server: serve / send / fetch."""

from __future__ import annotations

import argparse
import asyncio
import os
import poplib
import signal
import smtplib
import sys
import threading
from pathlib import Path

import uvicorn

from mail_server import clients, console
from mail_server.config import Config, ConfigError, load_config, save_config_atomic
from mail_server.db_log import DbLogger
from mail_server.db_users import sync_mailboxes_from_db
from mail_server.llm import LlmWorker
from mail_server.storage import MailStorage
from mail_server.supervisor import ServerSupervisor
from mail_server.webapp import create_app

DEFAULT_CONFIG = "config.json"
_POLL_SECONDS = 0.2


def _frozen_exe_dir() -> Path | None:
    """Directory of the frozen executable, or None when running unpackaged."""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return None


def default_config_path() -> str:
    """Default config location.

    In a frozen (PyInstaller) build the config lives next to the exe file
    itself, never inside the PyInstaller bundle/temp directory. When running
    from source the previous behaviour is kept: config.json in the current
    working directory.
    """
    exe_dir = _frozen_exe_dir()
    if exe_dir is not None:
        return str(exe_dir / DEFAULT_CONFIG)
    return DEFAULT_CONFIG


def _non_negative_int(value: str) -> int:
    try:
        number = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{value!r} is not an integer") from None
    if number < 0:
        raise argparse.ArgumentTypeError(f"{number} is negative")
    return number


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m mail_server",
        description="Simple training mail server: SMTP + POP3, local delivery only, ASCII console output.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    serve = subparsers.add_parser("serve", help="run the SMTP, POP3, and optional web UI servers")
    serve.add_argument("--config", default=default_config_path(), metavar="FILE")
    serve.set_defaults(func=_cmd_serve)

    send = subparsers.add_parser("send", help="send one message over SMTP")
    send.add_argument("--config", default=default_config_path(), metavar="FILE")
    send.add_argument("--from", dest="sender", required=True, metavar="ADDRESS")
    send.add_argument("--to", dest="recipient", required=True, metavar="ADDRESS")
    send.add_argument("--subject", default="")
    send.add_argument("--body", default="")
    send.add_argument("--host", default=None)
    send.add_argument("--port", type=int, default=None)
    send.add_argument("--user", default=None)
    send.add_argument("--password", default=None)
    send.set_defaults(func=_cmd_send)

    fetch = subparsers.add_parser("fetch", help="download and print one mailbox")
    fetch.add_argument("--config", default=default_config_path(), metavar="FILE")
    fetch.add_argument("--user", required=True)
    fetch.add_argument("--password", default=None)
    fetch.add_argument("--host", default=None)
    fetch.add_argument("--port", type=int, default=None)
    fetch.add_argument("--limit", type=_non_negative_int, default=None)
    fetch.add_argument("--top", type=_non_negative_int, default=None)
    fetch.add_argument("--list-only", "--list", dest="list_only", action="store_true",
                       help="print the listing only, without message bodies")
    fetch.add_argument("--delete", action="store_true")
    fetch.set_defaults(func=_cmd_fetch)
    return parser


def _load_config(path: str) -> Config | None:
    try:
        return load_config(path)
    except ConfigError as exc:
        console.err(f"config error: {exc}")
        return None


def _cmd_serve(args: argparse.Namespace) -> int:
    config = _load_config(args.config)
    if config is None:
        return 2

    # First start / migration: import mailboxes from the users DB when it is
    # reachable, otherwise keep the locally configured mailboxes unchanged.
    db_cfg = config.database
    sync_report: dict = {"connected": False, "added": [], "reason": ""}
    if db_cfg.enabled and db_cfg.url:
        new_cfg, sync_report = sync_mailboxes_from_db(
            db_cfg.url, config, connect_timeout=db_cfg.connect_timeout_seconds
        )
        if new_cfg is not None:
            save_config_atomic(args.config, new_cfg)
            config = new_cfg
        if sync_report.get("connected"):
            console.log(f"serve: db sync done, mailboxes imported: {len(sync_report['added'])}")
        else:
            console.warn(f"serve: db sync skipped ({str(sync_report.get('reason', ''))[:80]}); using local mailboxes")

    storage = MailStorage(config.settings.storage_root)
    for box in config.mailboxes:
        storage.mailbox_dir(box.login)

    logger = DbLogger(
        url=config.database.url,
        enabled=config.database.enabled,
        write_interval=config.database.write_interval_seconds,
        connect_timeout=config.database.connect_timeout_seconds,
    )
    console.set_sink(lambda lvl, comp, evt, det: logger.log_event(lvl, comp, evt, det))

    if db_cfg.enabled and db_cfg.url:
        logger.log_event(
            "INFO",
            "serve",
            "db_mailbox_sync",
            f"table={sync_report.get('source_table', 'n/a')} connected={sync_report.get('connected')}"
            f" added={len(sync_report.get('added', []))} reason={str(sync_report.get('reason', ''))[:80]}",
        )
        for item in sync_report.get("added", []):
            logger.log_event("INFO", "serve", "mailbox_imported", f"login={item['login']} domain={item['domain']}")

    llm_worker = LlmWorker(config.llm, storage, logger)
    supervisor = ServerSupervisor(config, storage, logger=logger, on_message=llm_worker.enqueue)

    web_server = None
    if config.webui.enabled:
        app = create_app(args.config, supervisor, storage, logger, llm_worker)
        web_server = uvicorn.Server(
            uvicorn.Config(
                app,
                host=config.webui.host,
                port=config.webui.port,
                log_level="warning",
            )
        )

    stop_requested = threading.Event()

    def _on_stop_signal(sig, frame):
        console.log("serve: stop signal received, shutting down")
        if web_server is not None:
            web_server.handle_exit(sig, frame)
        else:
            stop_requested.set()

    # Signal handlers are installed BEFORE the servers start, so an early
    # SIGINT/SIGTERM cannot kill the process between "ports open" and
    # "handlers installed" (uvicorn installs its own handlers only inside
    # run(); plan_ui.md, section 1: console mode behaviour must not change).
    previous_handlers: dict[int, object] = {}
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            previous_handlers[sig] = signal.signal(sig, _on_stop_signal)
        except ValueError:  # not the main thread; keep default behaviour
            pass

    try:
        supervisor.start("serve")
    except Exception as exc:
        console.err(f"serve: {exc}")
        logger.shutdown()
        return 1

    if web_server is not None:
        console.log(f"web listening on {config.webui.host}:{config.webui.port}")
        try:
            web_server.run()
        finally:
            if supervisor.state == "RUNNING":
                supervisor.stop("serve")
            console.set_sink(None)
            logger.shutdown()
        return 0

    try:
        console.log("serve: press Ctrl+C to stop")
        while not stop_requested.wait(timeout=_POLL_SECONDS):
            pass
    except KeyboardInterrupt:  # SIGINT before the handler was installed
        console.log("serve: interrupt received, shutting down")
    finally:
        for signum, handler in previous_handlers.items():
            signal.signal(signum, handler)
        if supervisor.state == "RUNNING":
            supervisor.stop("serve")
        console.set_sink(None)
        logger.shutdown()
    return 0


def _cmd_send(args: argparse.Namespace) -> int:
    config = _load_config(args.config)
    if config is None:
        return 2
    host = args.host if args.host is not None else config.settings.smtp_host
    port = args.port if args.port is not None else config.settings.smtp_port
    try:
        refused = clients.send_message(host, port, args.sender, args.recipient, args.subject, args.body, user=args.user, password=args.password)
    except (smtplib.SMTPException, OSError) as exc:
        console.err(f"send: {type(exc).__name__}: {exc}")
        return 1
    return 1 if refused else 0


def _cmd_fetch(args: argparse.Namespace) -> int:
    config = _load_config(args.config)
    if config is None:
        return 2
    host = args.host if args.host is not None else config.settings.pop3_host
    port = args.port if args.port is not None else config.settings.pop3_port
    try:
        messages = clients.fetch_messages(host, port, args.user, args.password, limit=args.limit, top_lines=args.top, delete=args.delete)
    except (poplib.error_proto, OSError) as exc:
        console.err(f"fetch: {exc}")
        return 1
    if not messages:
        console.log(f"fetch: mailbox {args.user} is empty")
        return 0

    if args.list_only:
        for message in messages:
            console.log(
                f"message {message.number} ({message.size} bytes) "
                f"From: {message.from_ or '-'} "
                f"Subject: {message.subject or '-'}"
            )
    else:
        for message in messages:
            console.log(clients.describe_message(message))
    return 0


def main(argv: list[str] | None = None) -> int:
    exe_dir = _frozen_exe_dir()
    if exe_dir is not None:
        # Anchor the process to the directory that contains the exe file, so
        # relative paths from config.json (storage_root, archive.root, sqlite
        # URL) resolve next to the executable, never inside the PyInstaller
        # bundle or its temp directory.
        os.chdir(exe_dir)
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
