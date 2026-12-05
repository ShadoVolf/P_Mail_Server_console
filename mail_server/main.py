"""Command line entry point (step 7): ``python -m mail_server``.

Subcommands (PLAN.md, section 7, step 7):

* ``serve`` -- load the configuration, start the SMTP and POP3
  servers together and run until Ctrl+C (SIGINT) or SIGTERM; both
  servers are then stopped in reverse order and the process exits
  with code 0.
* ``send``  -- send one message through the console SMTP client
  (``clients.send_message``). ``--host`` and ``--port`` default to
  the SMTP settings of the configuration file.
* ``fetch`` -- download one mailbox through the console POP3 client
  (``clients.fetch_messages``) and print every message (or a one
  line listing with ``--list-only``). ``--host`` and ``--port``
  default to the POP3 settings of the configuration file.

``--config`` defaults to ``config.json`` in the current directory.
Exit codes: 0 on success, 1 on a runtime error (connection refused,
rejected AUTH, refused recipient, wrong POP3 password), 2 on a
configuration error (the server never starts, PLAN.md section 4.2).
All output goes through ``mail_server.console`` and is ASCII only.
"""

from __future__ import annotations

import argparse
import poplib
import signal
import smtplib
import threading

from mail_server import clients, console
from mail_server.config import Config, ConfigError, load_config
from mail_server.pop3_server import POP3Server
from mail_server.smtp_server import SMTPServer
from mail_server.storage import MailStorage

DEFAULT_CONFIG = "config.json"

# How long the serve loop sleeps between checks for a stop signal.
_POLL_SECONDS = 0.2


def _non_negative_int(value: str) -> int:
    """argparse type: an integer >= 0 (for --limit and --top)."""
    try:
        number = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{value!r} is not an integer") from None
    if number < 0:
        raise argparse.ArgumentTypeError(f"{number} is negative")
    return number


def build_parser() -> argparse.ArgumentParser:
    """Build the argparse parser with serve / send / fetch."""
    parser = argparse.ArgumentParser(
        prog="python -m mail_server",
        description=(
            "Simple training mail server: SMTP + POP3, "
            "local delivery only, ASCII console output."
        ),
    )
    subparsers = parser.add_subparsers(
        dest="command", required=True, metavar="COMMAND"
    )

    serve = subparsers.add_parser(
        "serve", help="run the SMTP and POP3 servers until Ctrl+C"
    )
    serve.add_argument(
        "--config",
        default=DEFAULT_CONFIG,
        metavar="FILE",
        help=f"configuration file (default: {DEFAULT_CONFIG})",
    )
    serve.set_defaults(func=_cmd_serve)

    send = subparsers.add_parser("send", help="send one message over SMTP")
    send.add_argument(
        "--config",
        default=DEFAULT_CONFIG,
        metavar="FILE",
        help=f"configuration file (default: {DEFAULT_CONFIG})",
    )
    send.add_argument(
        "--from",
        dest="sender",
        required=True,
        metavar="ADDRESS",
        help="envelope and header sender",
    )
    send.add_argument(
        "--to",
        dest="recipient",
        required=True,
        metavar="ADDRESS",
        help="recipient mailbox address",
    )
    send.add_argument("--subject", default="", help="Subject header (default: empty)")
    send.add_argument("--body", default="", help="message body text (default: empty)")
    send.add_argument(
        "--host",
        default=None,
        help="override settings.smtp_host of the config file",
    )
    send.add_argument(
        "--port",
        type=int,
        default=None,
        help="override settings.smtp_port of the config file",
    )
    send.add_argument("--user", default=None, help="login for SMTP AUTH")
    send.add_argument("--password", default=None, help="password for SMTP AUTH")
    send.set_defaults(func=_cmd_send)

    fetch = subparsers.add_parser("fetch", help="download and print one mailbox")
    fetch.add_argument(
        "--config",
        default=DEFAULT_CONFIG,
        metavar="FILE",
        help=f"configuration file (default: {DEFAULT_CONFIG})",
    )
    fetch.add_argument("--user", required=True, help="mailbox login")
    fetch.add_argument("--password", default=None, help="mailbox password")
    fetch.add_argument(
        "--host",
        default=None,
        help="override settings.pop3_host of the config file",
    )
    fetch.add_argument(
        "--port",
        type=int,
        default=None,
        help="override settings.pop3_port of the config file",
    )
    fetch.add_argument(
        "--limit",
        type=_non_negative_int,
        default=None,
        metavar="N",
        help="download only the first N messages",
    )
    fetch.add_argument(
        "--top",
        type=_non_negative_int,
        default=None,
        metavar="N",
        help="fetch headers and the first N body lines (TOP)",
    )
    fetch.add_argument(
        "--delete",
        action="store_true",
        help="delete the fetched messages on the server",
    )
    fetch.add_argument(
        "--list-only",
        dest="list_only",
        action="store_true",
        help="print one line per message instead of the full messages",
    )
    fetch.set_defaults(func=_cmd_fetch)

    return parser


def _load_config(path: str) -> Config | None:
    """Load the configuration; print a ConfigError and return None."""
    try:
        return load_config(path)
    except ConfigError as exc:
        console.err(f"config error: {exc}")
        return None


def _cmd_serve(args: argparse.Namespace) -> int:
    """Run the SMTP and POP3 servers until SIGINT or SIGTERM."""
    config = _load_config(args.config)
    if config is None:
        return 2

    console.log(
        f"serve: {len(config.mailboxes)} mailbox(es) from {args.config}"
    )
    storage = MailStorage(config.settings.storage_root)
    smtp = SMTPServer(config, storage)
    pop = POP3Server(config, storage)

    # Install the stop handlers before the servers start, so a signal
    # that arrives right after the ports open still shuts down cleanly.
    stop_requested = threading.Event()

    def _request_stop(_signum: int, _frame: object) -> None:
        stop_requested.set()

    previous_handlers: dict[int, object] = {}
    for signum in (signal.SIGINT, signal.SIGTERM):
        try:
            previous_handlers[signum] = signal.signal(signum, _request_stop)
        except ValueError:  # not the main thread; keep default behaviour
            pass

    try:
        try:
            smtp.start()
        except Exception as exc:
            console.err(f"serve: cannot start SMTP server: {exc}")
            return 1
        try:
            pop.start()
        except Exception as exc:
            smtp.stop()
            console.err(f"serve: cannot start POP3 server: {exc}")
            return 1

        console.log("serve: press Ctrl+C to stop")
        while not stop_requested.wait(timeout=_POLL_SECONDS):
            pass
        console.log("serve: stop signal received, shutting down")
    except KeyboardInterrupt:  # SIGINT before the handler was installed
        console.log("serve: interrupt received, shutting down")
    finally:
        for signum, handler in previous_handlers.items():
            signal.signal(signum, handler)

    pop.stop()
    smtp.stop()
    console.log("serve: mail server stopped")
    return 0


def _cmd_send(args: argparse.Namespace) -> int:
    """Send one message with the console SMTP client."""
    config = _load_config(args.config)
    if config is None:
        return 2
    host = args.host if args.host is not None else config.settings.smtp_host
    port = args.port if args.port is not None else config.settings.smtp_port
    try:
        refused = clients.send_message(
            host,
            port,
            args.sender,
            args.recipient,
            args.subject,
            args.body,
            user=args.user,
            password=args.password,
        )
    except (smtplib.SMTPException, OSError) as exc:
        console.err(f"send: {type(exc).__name__}: {exc}")
        return 1
    # send_message has already printed the details of every refused
    # recipient through console.err.
    return 1 if refused else 0


def _proto_error_text(exc: poplib.error_proto) -> str:
    """poplib.error_proto message as printable text (bytes or str)."""
    argument = exc.args[0] if exc.args else ""
    if isinstance(argument, bytes):
        return argument.decode("utf-8", "backslashreplace")
    return str(argument)


def _cmd_fetch(args: argparse.Namespace) -> int:
    """Download one mailbox with the console POP3 client and print it."""
    config = _load_config(args.config)
    if config is None:
        return 2
    host = args.host if args.host is not None else config.settings.pop3_host
    port = args.port if args.port is not None else config.settings.pop3_port
    try:
        messages = clients.fetch_messages(
            host,
            port,
            args.user,
            args.password,
            limit=args.limit,
            top_lines=args.top,
            delete=args.delete,
        )
    except poplib.error_proto as exc:
        console.err(f"fetch: {_proto_error_text(exc)}")
        return 1
    except OSError as exc:
        console.err(f"fetch: {type(exc).__name__}: {exc}")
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
    """Parse the command line and run the chosen subcommand."""
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except KeyboardInterrupt:
        console.err("interrupted")
        return 130


if __name__ == "__main__":  # pragma: no cover - python -m mail_server.main
    raise SystemExit(main())
