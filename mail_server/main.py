"""CLI entry point for P Mail Server: serve / send / fetch."""

from __future__ import annotations

import argparse
import asyncio
import poplib
import signal
import smtplib
import threading

import uvicorn

from mail_server import clients, console
from mail_server.config import Config, ConfigError, load_config
from mail_server.db_log import DbLogger
from mail_server.llm import LlmWorker
from mail_server.storage import MailStorage
from mail_server.supervisor import ServerSupervisor
from mail_server.webapp import create_app

DEFAULT_CONFIG = "config.json"
_POLL_SECONDS = 0.2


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
    serve.add_argument("--config", default=DEFAULT_CONFIG, metavar="FILE")
    serve.set_defaults(func=_cmd_serve)

    send = subparsers.add_parser("send", help="send one message over SMTP")
    send.add_argument("--config", default=DEFAULT_CONFIG, metavar="FILE")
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
    fetch.add_argument("--config", default=DEFAULT_CONFIG, metavar="FILE")
    fetch.add_argument("--user", required=True)
    fetch.add_argument("--password", default=None)
    fetch.add_argument("--host", default=None)
    fetch.add_argument("--port", type=int, default=None)
    fetch.add_argument("--limit", type=_non_negative_int, default=None)
    fetch.add_argument("--top", type=_non_negative_int, default=None)
    fetch.add_argument("--list", dest="list_only", action="store_true")
    fetch.add_argument("--delete", action="store_true")
    fetch.set_defaults(func=_cmd_fetch)
    return parser


def _load_config(path: str) -> Config | None:
    try:
        return load_config(path)
    except ConfigError as exc:
        console.err(f"config: {exc}")
        return None


def _cmd_serve(args: argparse.Namespace) -> int:
    config = _load_config(args.config)
    if config is None:
        return 2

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

    llm_worker = LlmWorker(config.llm, storage, logger)
    supervisor = ServerSupervisor(config, storage, logger=logger, on_message=llm_worker.enqueue)

    try:
        supervisor.start("serve")
    except Exception as exc:
        console.err(f"serve: {exc}")
        logger.shutdown()
        return 1

    if config.webui.enabled:
        app = create_app(args.config, supervisor, storage, logger, llm_worker)
        console.log(f"web listening on {config.webui.host}:{config.webui.port}")
        try:
            uvicorn.run(app, host=config.webui.host, port=config.webui.port, log_level="warning")
        finally:
            if supervisor.state == "RUNNING":
                supervisor.stop("serve")
            console.set_sink(None)
            logger.shutdown()
        return 0

    stop_requested = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, lambda _s, _f: stop_requested.set())
        except ValueError:
            pass
    try:
        console.log("serve: press Ctrl+C to stop")
        while not stop_requested.wait(timeout=_POLL_SECONDS):
            pass
    except KeyboardInterrupt:
        pass
    finally:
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
    for msg in messages:
        console.log(clients.describe_message(msg))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
