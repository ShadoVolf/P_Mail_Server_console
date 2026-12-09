"""POP3 server (step 5): RFC 1939 mailbox access on top of asyncio.

The server listens on ``settings.pop3_host:settings.pop3_port`` and
serves messages from MailStorage for the mailboxes declared in
config.json.

Session states (RFC 1939):

* ``AUTHORIZATION`` -- accepts CAPA, USER, PASS, QUIT.
* ``TRANSACTION``   -- accepts CAPA, STAT, LIST, UIDL, RETR, TOP, DELE,
  RSET, NOOP, QUIT. The mailbox snapshot is taken on entering
  TRANSACTION.
* ``UPDATE``        -- entered only on QUIT from TRANSACTION; commits
  pending deletions via ``storage.delete_messages``. Disconnecting
  without QUIT leaves all messages untouched.

Access modes (PLAN.md, section 5):

* ``pop3_auth_required == false`` -- PASS accepts any password for an
  existing mailbox;
* ``pop3_auth_required == true`` -- PASS requires an exact password
  match, except for open mailboxes (password ``""``) which accept any
  password.

All events, commands and responses are printed through
``mail_server.console`` and are ASCII only. Passwords are never logged.
"""

from __future__ import annotations

import asyncio
from concurrent.futures import Future
import threading

from mail_server import console
from mail_server.config import Config, Mailbox
from mail_server.net_utils import describe_bind_host, normalize_bind_host
from mail_server.storage import MailStorage

_MAX_LINE_BYTES = 8192


def _byte_stuff(lines: list[bytes]) -> bytes:
    """Encode message lines with RFC 1939 dot-stuffing and terminator."""
    out = bytearray()
    for line in lines:
        if line.startswith(b"."):
            out.extend(b".")
        out.extend(line)
        out.extend(b"\r\n")
    out.extend(b".\r\n")
    return bytes(out)


def _split_message_lines(raw: bytes) -> list[bytes]:
    """Split raw message bytes into lines without trailing CRLF/LF."""
    if not raw:
        return []
    normalized = raw.replace(b"\r\n", b"\n")
    lines = normalized.split(b"\n")
    if lines and lines[-1] == b"":
        lines.pop()
    return lines


def _extract_top_lines(raw: bytes, body_limit: int) -> list[bytes]:
    """Return headers, blank separator line, and up to ``body_limit`` body lines."""
    lines = _split_message_lines(raw)
    try:
        sep_index = lines.index(b"")
    except ValueError:
        return lines
    headers = lines[:sep_index]
    body = lines[sep_index + 1 : sep_index + 1 + body_limit]
    return headers + [b""] + body


def _parse_int(text: str) -> int | None:
    """Parse a non-negative base-10 integer, or return None."""
    if not text or not text.isdigit():
        return None
    return int(text)


# IMAP command words: used to give a helpful hint when an IMAP-tagged
# probe arrives on the POP3 port (see _imap_hint).
_IMAP_WORDS = frozenset({
    "capability", "authenticate", "select", "examine", "list", "lsub",
    "status", "append", "create", "delete", "rename", "subscribe",
    "unsubscribe", "check", "close", "expunge", "search", "fetch",
    "store", "copy", "uid", "logout", "namespace", "idle",
})


def _imap_hint(cmd: str, args: list[str]) -> str:
    """Hint for IMAP-tagged commands arriving on the POP3 port.

    Some mail clients (and scripts) probe the server with IMAP commands
    like ``68 capability``; the numeric tag then shows up as the POP3
    command word and the generic error message confuses users. A short
    hint names the real problem: this port speaks POP3, not IMAP.
    """
    words = {cmd.lower()} | {arg.lower() for arg in args}
    if words & _IMAP_WORDS:
        return "; this port speaks POP3, IMAP is served on the imap_port"
    return ""


class _POP3Session:
    """State machine for one connected POP3 client."""

    def __init__(
        self,
        config: Config,
        storage: MailStorage,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        self._config = config
        self._storage = storage
        self._reader = reader
        self._writer = writer
        self._peer = writer.get_extra_info("peername")
        self._state = "AUTHORIZATION"
        self._pending_user: Mailbox | None = None
        self._mailbox: Mailbox | None = None
        self._entries: list[tuple[int, int]] = []
        self._deleted: set[int] = set()

    async def _send_line(self, line: str, log_as_warn: bool = False) -> None:
        payload = (line + "\r\n").encode("ascii", "backslashreplace")
        self._writer.write(payload)
        await self._writer.drain()
        if log_as_warn:
            console.warn(f"POP3 resp ({self._peer}): {line}")
        else:
            console.log(f"POP3 resp ({self._peer}): {line}")

    async def _send_ok(self, text: str = "") -> None:
        line = f"+OK {text}" if text else "+OK"
        await self._send_line(line)

    async def _send_err(self, text: str) -> None:
        await self._send_line(f"-ERR {text}", log_as_warn=True)

    async def _send_multiline(self, header: str, lines: list[bytes]) -> None:
        console.log(f"POP3 resp ({self._peer}): {header} ({len(lines)} lines)")
        self._writer.write((header + "\r\n").encode("ascii", "backslashreplace"))
        self._writer.write(_byte_stuff(lines))
        await self._writer.drain()

    def _active_entries(self) -> list[tuple[int, int, int]]:
        """Return [(msg_num, uid, size)] excluding messages marked deleted."""
        return [
            (index, uid, size)
            for index, (uid, size) in enumerate(self._entries, start=1)
            if index not in self._deleted
        ]

    def _resolve_msg(self, arg: str) -> tuple[int, int, int] | None:
        """Return (msg_num, uid, size) if valid and not deleted, else None."""
        num = _parse_int(arg)
        if num is None or num < 1 or num > len(self._entries):
            return None
        if num in self._deleted:
            return None
        uid, size = self._entries[num - 1]
        return num, uid, size

    async def run(self) -> None:
        """Serve commands for this client until QUIT or disconnect."""
        console.log(f"POP3 connection from {self._peer}")
        try:
            await self._send_ok("POP3 server ready")
            while True:
                raw_line = await self._reader.readline()
                if not raw_line:
                    console.log(f"POP3 disconnected ({self._peer})")
                    break
                if len(raw_line) > _MAX_LINE_BYTES:
                    await self._send_err("line too long")
                    continue
                line = raw_line.rstrip(b"\r\n").decode("utf-8", "backslashreplace")
                if not line.strip():
                    await self._send_err("empty command")
                    continue

                parts = line.split()
                cmd = parts[0].upper()
                if cmd == "PASS":
                    console.log(f"POP3 cmd ({self._peer}): PASS ***")
                else:
                    console.log(f"POP3 cmd ({self._peer}): {line}")

                should_quit = await self._dispatch(cmd, line, parts[1:])
                if should_quit:
                    break
        except (ConnectionResetError, BrokenPipeError, asyncio.IncompleteReadError):
            console.log(f"POP3 connection closed ({self._peer})")
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # pragma: no cover - defensive
            console.err(f"POP3 session error ({self._peer}): {type(exc).__name__}: {exc}")
        finally:
            try:
                self._writer.close()
                await self._writer.wait_closed()
            except OSError:
                pass

    async def _dispatch(self, cmd: str, raw_line: str, args: list[str]) -> bool:
        """Handle one POP3 command. Return True when the session should close."""
        if cmd == "CAPA":
            await self._handle_capa()
            return False

        if cmd == "QUIT":
            await self._handle_quit()
            return True

        if self._state == "AUTHORIZATION":
            if cmd == "USER":
                await self._handle_user(args)
            elif cmd == "PASS":
                await self._handle_pass(raw_line)
            else:
                hint = _imap_hint(cmd, args)
                await self._send_err(f"command {cmd} not valid in AUTHORIZATION state{hint}")
            return False

        # TRANSACTION state
        if cmd == "STAT":
            await self._handle_stat(args)
        elif cmd == "LIST":
            await self._handle_list(args)
        elif cmd == "UIDL":
            await self._handle_uidl(args)
        elif cmd == "RETR":
            await self._handle_retr(args)
        elif cmd == "TOP":
            await self._handle_top(args)
        elif cmd == "DELE":
            await self._handle_dele(args)
        elif cmd == "RSET":
            await self._handle_rset(args)
        elif cmd == "NOOP":
            await self._send_ok()
        else:
            await self._send_err(f"unknown or invalid command {cmd}")
        return False

    async def _handle_capa(self) -> None:
        caps = [b"USER", b"TOP", b"UIDL"]
        await self._send_multiline("+OK Capability list follows", caps)

    async def _handle_user(self, args: list[str]) -> None:
        if len(args) != 1 or not args[0]:
            self._pending_user = None
            await self._send_err("usage: USER <login>")
            return
        # Accept both the plain login and the full address
        # (login@domain): the local part before the last '@'.
        login = args[0]
        if "@" in login:
            login = login.rsplit("@", 1)[0]
        mailbox = self._config.mailbox(login)
        if mailbox is None:
            self._pending_user = None
            await self._send_err("no such mailbox")
            return
        self._pending_user = mailbox
        await self._send_ok(f"user {mailbox.login} accepted")

    async def _handle_pass(self, raw_line: str) -> None:
        mailbox = self._pending_user
        if mailbox is None:
            await self._send_err("send USER first")
            return
        # Extract everything after "PASS " verbatim so passwords with spaces work.
        if len(raw_line) >= 5 and raw_line[4] == " ":
            password = raw_line[5:]
        else:
            password = ""

        auth_required = self._config.settings.pop3_auth_required
        if auth_required and not mailbox.open and password != mailbox.password:
            self._pending_user = None
            await self._send_err("invalid password")
            return

        self._mailbox = mailbox
        self._entries = self._storage.list_messages(mailbox.login)
        self._deleted = set()
        self._state = "TRANSACTION"
        await self._send_ok(
            f"logged in ({len(self._entries)} messages)"
        )

    async def _handle_stat(self, args: list[str]) -> None:
        if args:
            await self._send_err("STAT takes no arguments")
            return
        active = self._active_entries()
        total_size = sum(size for _, _, size in active)
        await self._send_ok(f"{len(active)} {total_size}")

    async def _handle_list(self, args: list[str]) -> None:
        if not args:
            active = self._active_entries()
            total_size = sum(size for _, _, size in active)
            lines = [f"{num} {size}".encode("ascii") for num, _, size in active]
            await self._send_multiline(
                f"+OK {len(active)} messages ({total_size} octets)",
                lines,
            )
            return
        if len(args) != 1:
            await self._send_err("usage: LIST [msg]")
            return
        resolved = self._resolve_msg(args[0])
        if resolved is None:
            await self._send_err("no such message")
            return
        num, _, size = resolved
        await self._send_ok(f"{num} {size}")

    async def _handle_uidl(self, args: list[str]) -> None:
        if not args:
            active = self._active_entries()
            lines = [f"{num} {uid}".encode("ascii") for num, uid, _ in active]
            await self._send_multiline("+OK", lines)
            return
        if len(args) != 1:
            await self._send_err("usage: UIDL [msg]")
            return
        resolved = self._resolve_msg(args[0])
        if resolved is None:
            await self._send_err("no such message")
            return
        num, uid, _ = resolved
        await self._send_ok(f"{num} {uid}")

    async def _handle_retr(self, args: list[str]) -> None:
        if len(args) != 1:
            await self._send_err("usage: RETR <msg>")
            return
        resolved = self._resolve_msg(args[0])
        if resolved is None or self._mailbox is None:
            await self._send_err("no such message")
            return
        _, uid, _ = resolved
        raw = self._storage.get_message(self._mailbox.login, uid)
        if raw is None:
            await self._send_err("message not found")
            return
        lines = _split_message_lines(raw)
        await self._send_multiline(f"+OK {len(raw)} octets", lines)

    async def _handle_top(self, args: list[str]) -> None:
        if len(args) != 2:
            await self._send_err("usage: TOP <msg> <lines>")
            return
        resolved = self._resolve_msg(args[0])
        if resolved is None or self._mailbox is None:
            await self._send_err("no such message")
            return
        body_limit = _parse_int(args[1])
        if body_limit is None:
            await self._send_err("invalid line count")
            return
        _, uid, _ = resolved
        raw = self._storage.get_message(self._mailbox.login, uid)
        if raw is None:
            await self._send_err("message not found")
            return
        lines = _extract_top_lines(raw, body_limit)
        await self._send_multiline("+OK top of message follows", lines)

    async def _handle_dele(self, args: list[str]) -> None:
        if len(args) != 1:
            await self._send_err("usage: DELE <msg>")
            return
        num = _parse_int(args[0])
        if num is None or num < 1 or num > len(self._entries):
            await self._send_err("no such message")
            return
        if num in self._deleted:
            await self._send_err(f"message {num} already deleted")
            return
        self._deleted.add(num)
        await self._send_ok(f"message {num} deleted")

    async def _handle_rset(self, args: list[str]) -> None:
        if args:
            await self._send_err("RSET takes no arguments")
            return
        self._deleted.clear()
        total_size = sum(size for _, size in self._entries)
        await self._send_ok(
            f"maildrop has {len(self._entries)} messages ({total_size} octets)"
        )

    async def _handle_quit(self) -> None:
        if self._state == "TRANSACTION" and self._mailbox is not None:
            self._state = "UPDATE"
            if self._deleted:
                uids = [
                    self._entries[num - 1][0]
                    for num in sorted(self._deleted)
                ]
                deleted = self._storage.delete_messages(
                    self._mailbox.login, uids
                )
                console.log(
                    f"POP3 update ({self._mailbox.login}): "
                    f"deleted {len(deleted)} message(s)"
                )
        await self._send_ok("bye")


class POP3Server:
    """Asyncio POP3 server bound to settings.pop3_host:settings.pop3_port."""

    def __init__(self, config: Config, storage: MailStorage) -> None:
        self._config = config
        self._storage = storage
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._server: asyncio.Server | None = None
        self._tasks: set[asyncio.Task[None]] = set()
        self._bound_port: int = config.settings.pop3_port
        self._bound_host: str | None = None

    @property
    def host(self) -> str:
        """The host the server listens on."""
        return self._config.settings.pop3_host

    @property
    def bound_host(self) -> str:
        """The host actually bound after start; the config value before it."""
        if self._thread is not None:
            return describe_bind_host(self._bound_host)
        return self._config.settings.pop3_host

    @property
    def port(self) -> int:
        """The port the server listens on."""
        return self._bound_port

    def _client_connected(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        session = _POP3Session(self._config, self._storage, reader, writer)
        task = asyncio.create_task(session.run())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def start(self) -> None:
        """Start the POP3 server in a background asyncio thread."""
        if self._thread is not None:
            raise RuntimeError("POP3 server is already running")

        ready: Future[int] = Future()
        settings = self._config.settings
        # A malformed host (for example "0.0.0.") must never reach
        # getaddrinfo (errno 11001 on Windows), so it is normalized first;
        # host=None binds all interfaces (asyncio start_server).
        host, warning = normalize_bind_host(settings.pop3_host)
        if warning:
            console.warn(f"POP3 host {warning}; binding to all interfaces instead")

        def _thread_main() -> None:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            self._loop = loop
            bound_host = host
            try:
                server: asyncio.Server | None = None
                try:
                    server = loop.run_until_complete(
                        asyncio.start_server(
                            self._client_connected,
                            host=host,
                            port=settings.pop3_port,
                        )
                    )
                except OSError as first_error:
                    if host is None:
                        raise
                    # Same policy as SMTP: an unusable configured host must
                    # not kill the service - fall back to all interfaces.
                    server = loop.run_until_complete(
                        asyncio.start_server(
                            self._client_connected,
                            host=None,
                            port=settings.pop3_port,
                        )
                    )
                    bound_host = None
                    console.warn(
                        f"POP3 bind on {host} failed ({first_error}); "
                        "bound to all interfaces instead"
                    )
            except Exception as exc:
                ready.set_exception(exc)
                loop.close()
                self._loop = None
                return

            self._server = server
            self._bound_host = bound_host
            bound_port = settings.pop3_port
            if server.sockets:
                bound_port = server.sockets[0].getsockname()[1]
            ready.set_result(bound_port)

            try:
                loop.run_forever()
            finally:
                pending = list(self._tasks)
                for task in pending:
                    task.cancel()
                if pending:
                    loop.run_until_complete(
                        asyncio.gather(*pending, return_exceptions=True)
                    )
                server.close()
                loop.run_until_complete(server.wait_closed())
                loop.close()

        thread = threading.Thread(
            target=_thread_main,
            name="pop3-server",
            daemon=True,
        )
        self._thread = thread
        thread.start()
        try:
            self._bound_port = ready.result(timeout=5.0)
        except Exception:
            self._thread = None
            thread.join(timeout=2.0)
            raise

        console.log(
            f"POP3 listening on {describe_bind_host(self._bound_host)}:{self._bound_port}"
        )

    def stop(self) -> None:
        """Stop the POP3 server and wait for the background loop to exit."""
        if self._thread is None:
            return
        loop = self._loop
        thread = self._thread
        if loop is not None and not loop.is_closed():
            loop.call_soon_threadsafe(loop.stop)
        thread.join(timeout=5.0)
        self._thread = None
        self._loop = None
        self._server = None
        self._tasks.clear()
        console.log("POP3 stopped")
