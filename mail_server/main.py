"""Entry point for P Mail Server.

The application runs WITHOUT command-line subcommands: launching it (the
frozen exe, ``python -m mail_server``) starts the SMTP, POP3 and web UI
servers right away. All management (mailboxes, messages, archives, logs,
settings) is done through the web interface; the console only shows its
link, for example::

    [12:00:00] Web console: http://127.0.0.1:8089

The config file is looked up next to the exe file in a frozen (PyInstaller)
build, or in the current working directory when running from source.
For backward compatibility a leading legacy "serve" argument is accepted
and ignored; there are no other commands any more.
"""

from __future__ import annotations

import argparse
import os
import signal
import sys
import threading
from pathlib import Path

import uvicorn

from mail_server import console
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


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="P Mail Server",
        description=(
            "Training mail server: SMTP + POP3 + web UI. The servers start "
            "automatically; manage them through the web interface whose link "
            "is printed to the console."
        ),
    )
    parser.add_argument(
        "--config",
        default=default_config_path(),
        metavar="FILE",
        help=(
            "path to config.json (default: next to the exe file in a frozen "
            "build, config.json in the current directory otherwise)"
        ),
    )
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
        console.log(f"Web console: http://{config.webui.host}:{config.webui.port}")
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


def main(argv: list[str] | None = None) -> int:
    exe_dir = _frozen_exe_dir()
    if exe_dir is not None:
        # Anchor the process to the directory that contains the exe file, so
        # relative paths from config.json (storage_root, archive.root, sqlite
        # URL) resolve next to the executable, never inside the PyInstaller
        # bundle or its temp directory.
        os.chdir(exe_dir)
    if argv is None:
        argv = sys.argv[1:]
    # Legacy compatibility: the old CLI required a "serve" subcommand. The
    # servers now start without any command, so a leading "serve" is
    # accepted and silently ignored instead of failing with
    # "unrecognized arguments".
    if argv and argv[0] == "serve":
        argv = argv[1:]
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return _cmd_serve(args)
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
