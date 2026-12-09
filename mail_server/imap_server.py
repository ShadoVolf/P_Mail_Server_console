"""IMAP server (RFC 3501 subset) on top of asyncio and MailStorage.

The server listens on ``settings.imap_host:settings.imap_port`` and gives
IMAP4rev1 access to the very same ``.eml`` files that POP3 and the web UI
serve, so one mailbox can be used by SMTP+POP3 clients and by IMAP clients
(Thunderbird, Outlook, eM Client, ...) at the same time.

Session states (RFC 3501):

* ``NOT_AUTHENTICATED`` -- CAPABILITY, NOOP, ID, LOGIN, AUTHENTICATE
  PLAIN, LOGOUT.
* ``AUTHENTICATED``     -- mailbox level commands: LIST, LSUB, NAMESPACE,
  STATUS, SELECT, EXAMINE, APPEND, CREATE/DELETE/RENAME/SUBSCRIBE/
  UNSUBSCRIBE (a single INBOX exists, so CREATE/DELETE/RENAME answer NO).
* ``SELECTED``          -- CHECK, CLOSE, EXPUNGE, SEARCH, FETCH, STORE,
  COPY, UID FETCH/STORE/SEARCH/COPY/EXPUNGE.

Storage model: this is a training server with a flat one-directory store,
so exactly one folder -- INBOX -- exists and maps to the mailbox
directory. IMAP message flags live in a sidecar JSON file
``<mailbox>/.imap_flags.json`` (uid -> flag list); a damaged or missing
file means "no flags yet" and flags of vanished messages are dropped on
save. Sequence numbers refer to the storage snapshot taken at SELECT
time; messages arriving later extend the snapshot and are announced with
``* n EXISTS``.

Authentication follows the same two-level policy as POP3:

* ``imap_auth_required == false`` -- LOGIN accepts any password for an
  existing mailbox;
* ``imap_auth_required == true``  -- LOGIN requires an exact password
  match, except for open mailboxes (password ``""``) which accept any
  password.

The LOGIN user name may be either the plain login (``alice``) or the full
address (``alice@example.local``): the local part before the last ``@`` is
looked up in the configured mailboxes.

All events, commands and responses are printed through
``mail_server.console`` and are ASCII only. Passwords (LOGIN and
AUTHENTICATE arguments) are never logged.
"""

from __future__ import annotations

import asyncio
import base64
import json
import re
import threading
import time
from concurrent.futures import Future
from email.utils import getaddresses
from pathlib import Path

from mail_server import console
from mail_server.config import Config, Mailbox
from mail_server.net_utils import describe_bind_host, normalize_bind_host
from mail_server.storage import MailStorage

_MAX_LINE_BYTES = 16384
_MAX_LITERAL_BYTES = 64 * 1024 * 1024

_CAPABILITIES = "IMAP4rev1 AUTH=PLAIN UIDPLUS LITERAL+"

_SYSTEM_FLAGS = (r"\Answered", r"\Flagged", r"\Deleted", r"\Seen", r"\Draft")

_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun",
           "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")

_FLAGS_FILE = ".imap_flags.json"

_CMD_RE = re.compile(r"^(\S+)\s+(\S+)(?:\s+(.*))?$", re.S)
_LITERAL_RE = re.compile(r"\{(\d+)(\+)?\}\s*$")

# Every command word the server knows. A known word in the wrong state
# gets a NO, an unknown word gets a BAD (RFC 3501).
_KNOWN_COMMANDS = frozenset({
    "CAPABILITY", "NOOP", "ID", "LOGOUT", "ENABLE", "NAMESPACE",
    "LOGIN", "AUTHENTICATE",
    "SELECT", "EXAMINE", "LIST", "LSUB", "STATUS", "APPEND", "CREATE",
    "DELETE", "RENAME", "SUBSCRIBE", "UNSUBSCRIBE",
    "CHECK", "CLOSE", "EXPUNGE", "SEARCH", "FETCH", "STORE", "COPY", "UID",
})

# Message set: 1, 1:5, 1:*, 9:*
_SET_MEMBER_RE = re.compile(r"^(\*|\d+)(?::(\*|\d+))?$")

# FETCH items with a section: BODY[...], BODY.PEEK[...] and an optional
# <start.count> partial.
_BODY_ITEM_RE = re.compile(r"^BODY(\.PEEK)?(\[[^\]]*\])?(<[^>]*>)?$", re.I | re.S)


# --- small wire helpers ----------------------------------------------------


def _nstring(text: str | None) -> str:
    """NIL for None/empty, otherwise an IMAP quoted string."""
    if text is None or text == "":
        return "NIL"
    escaped = text.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _nstring_bytes(text: str | None) -> bytes:
    return _nstring(text).encode("utf-8", "backslashreplace")


def _flags_bytes(flags: set[str]) -> bytes:
    if not flags:
        return b""
    return " ".join(sorted(flags)).encode("ascii", "backslashreplace")


def _literal(data: bytes) -> bytes:
    return b"{" + str(len(data)).encode("ascii") + b"}\r\n" + data


def _is_inbox(name: str) -> bool:
    return name.strip().strip('"').lower() == "inbox"


def _split_header_body(raw: bytes) -> tuple[list[bytes], bytes]:
    """Split a raw message into header lines and body bytes (CRLF)."""
    normalized = raw.replace(b"\r\n", b"\n")
    if b"\n\n" in normalized:
        head, body = normalized.split(b"\n\n", 1)
    else:
        head, body = normalized, b""
    lines = head.split(b"\n")
    return lines, body.replace(b"\n", b"\r\n")


def _parse_header_values(lines: list[bytes]) -> dict[str, str]:
    """Folded header lines -> {lowercase name: unfolded value}."""
    values: dict[str, str] = {}
    current: str | None = None
    for line in lines:
        if line.startswith((b" ", b"\t")) and current is not None:
            values[current] += " " + line.decode("utf-8", "backslashreplace").strip()
            continue
        name, sep, value = line.decode("utf-8", "backslashreplace").partition(":")
        if not sep:
            current = None
            continue
        current = name.strip().lower()
        values[current] = value.strip()
    return values


def _internaldate(path: Path) -> str:
    """RFC 3501 date-time of a message file: 07-Feb-2026 10:20:30 +0000."""
    try:
        ts = time.gmtime(path.stat().st_mtime)
    except OSError:
        ts = time.gmtime()
    return "{:02d}-{}-{:04d} {:02d}:{:02d}:{:02d} +0000".format(
        ts.tm_mday, _MONTHS[ts.tm_mon - 1], ts.tm_year,
        ts.tm_hour, ts.tm_min, ts.tm_sec,
    )


def _apply_partial(data: bytes, partial: str | None) -> bytes:
    """Apply a <start.count> partial spec to literal data."""
    if not partial:
        return data
    match = re.match(r"^<(\d*)\.(\d*)>$", partial)
    if match is None:
        return data
    start = int(match.group(1) or 0)
    count = int(match.group(2) or len(data))
    if start >= len(data):
        return b""
    return data[start:start + count]


def _implicit_seen(item: str) -> bool:
    """True when the FETCH item implicitly sets \\Seen."""
    plain = item.upper()
    if plain in ("RFC822", "RFC822.TEXT"):
        return True
    return plain.startswith("BODY[") or plain == "BODY[]"


def _section_bytes(section: str, raw: bytes) -> bytes | None:
    """Body bytes for one BODY[...] section request, or None if absent."""
    inner = section.strip()[1:-1].strip()
    header_lines, body = _split_header_body(raw)
    if inner == "":
        return raw
    upper = inner.upper()
    if upper == "HEADER" or upper == "MIME":
        return b"\r\n".join(header_lines) + b"\r\n\r\n"
    if upper == "TEXT":
        return body
    fields = re.match(r"^(HEADER\.FIELDS(?:\.NOT)?)\s*\((.*)\)\s*$", inner, re.I | re.S)
    if fields:
        negate = fields.group(1).upper().endswith(".NOT")
        wanted = {f.strip().strip('"').lower() for f in fields.group(2).split() if f.strip()}
        chosen = []
        for line in header_lines:
            if b":" not in line:
                continue
            name = line.split(b":", 1)[0].strip().decode("ascii", "ignore").lower()
            if bool(name in wanted) != negate:
                chosen.append(line)
        return b"\r\n".join(chosen) + b"\r\n\r\n"
    return None


def _envelope_bytes(raw: bytes) -> bytes:
    """Minimal ENVELOPE structure built from the raw message headers."""
    header_lines, _ = _split_header_body(raw)
    values = _parse_header_values(header_lines)

    def addr_group(*names: str) -> bytes:
        collected: list[tuple[str, str]] = []
        for name in names:
            for display, address in getaddresses([values.get(name, "")]):
                if address:
                    collected.append((display, address))
        if not collected:
            return b"NIL"
        parts = []
        for display, address in collected:
            local, _, host = address.rpartition("@")
            parts.append(
                b"(" + _nstring_bytes(display) + b" NIL "
                + _nstring_bytes(local or address) + b" "
                + _nstring_bytes(host if host else None) + b")"
            )
        return b"(" + b" ".join(parts) + b")"

    def header(name: str) -> bytes:
        return _nstring_bytes(values.get(name))

    return (
        b"(" + header("date") + b" " + header("subject") + b" "
        + addr_group("from") + b" " + addr_group("sender", "from") + b" "
        + addr_group("reply-to", "from") + b" "
        + addr_group("to") + b" " + addr_group("cc") + b" " + addr_group("bcc") + b" "
        + header("in-reply-to") + b" " + header("message-id") + b")"
    )


def _bodystructure_bytes(raw: bytes) -> bytes:
    """BODYSTRUCTURE: a single part or one level of multipart children."""
    header_lines, body = _split_header_body(raw)
    values = _parse_header_values(header_lines)

    def single(content_type: str, size: int, line_count: int) -> bytes:
        main, _, params = content_type.partition("/")
        sub = params.split(";")[0].strip() or "plain"
        match = re.search(r'charset\s*=\s*"?([0-9a-z._-]+)"?', params, re.I)
        charset = match.group(1) if match else "us-ascii"
        return (
            b'("' + main.strip().encode("ascii", "backslashreplace") + b'" "'
            + sub.encode("ascii", "backslashreplace") + b'" ("CHARSET" "'
            + charset.encode("ascii", "backslashreplace") + b'") NIL NIL NIL '
            + str(line_count).encode("ascii") + b" " + str(size).encode("ascii") + b")"
        )

    content_type = values.get("content-type", "text/plain; charset=us-ascii").lower()
    main_type, _, params = content_type.partition("/")
    if main_type != "multipart":
        line_count = body.count(b"\r\n") if body else 0
        return single(content_type, len(raw), line_count)

    boundary_match = re.search(r'boundary\s*=\s*"?([^";]+)"?', params)
    boundary = boundary_match.group(1).strip() if boundary_match else ""
    children: list[bytes] = []
    if boundary and body:
        marker = b"--" + boundary.encode("ascii", "backslashreplace")
        for part in body.split(marker)[1:]:
            part = part.replace(b"\r\n", b"\n").lstrip(b"\n")
            if part.startswith(b"--"):  # the closing boundary
                continue
            head, sep, tail = part.partition(b"\n\n")
            part_bytes = (sep + tail).replace(b"\n", b"\r\n")
            part_values = _parse_header_values(head.split(b"\n"))
            children.append(
                single(part_values.get("content-type", "text/plain").lower(),
                       len(part_bytes), part_bytes.count(b"\r\n"))
            )
    if children:
        return (
            b"(" + b" ".join(children) + b' "' + main_type.encode("ascii")
            + b'" ("BOUNDARY" "' + boundary.encode("ascii", "backslashreplace")
            + b'"))'
        )
    return single("text/plain", len(raw), body.count(b"\r\n") if body else 0)


# --- argument tokenizing ---------------------------------------------------


def _tokenize(line: str) -> list[str]:
    """Split arguments into tokens; quoted strings are unquoted."""
    tokens: list[str] = []
    i, length = 0, len(line)
    while i < length:
        while i < length and line[i] == " ":
            i += 1
        if i >= length:
            break
        if line[i] == '"':
            i += 1
            value: list[str] = []
            while i < length and line[i] != '"':
                if line[i] == "\\" and i + 1 < length:
                    i += 1
                value.append(line[i])
                i += 1
            i += 1
            tokens.append("".join(value))
            continue
        start = i
        while i < length and line[i] != " ":
            i += 1
        tokens.append(line[start:i])
    return tokens


def _search_tokens(line: str) -> list[str]:
    """SEARCH keys: parens are standalone tokens, quoted strings unquoted."""
    tokens: list[str] = []
    i, length = 0, len(line)
    while i < length:
        ch = line[i]
        if ch == " ":
            i += 1
            continue
        if ch in "()":
            tokens.append(ch)
            i += 1
            continue
        if ch == '"':
            i += 1
            value: list[str] = []
            while i < length and line[i] != '"':
                if line[i] == "\\" and i + 1 < length:
                    i += 1
                value.append(line[i])
                i += 1
            i += 1
            tokens.append("".join(value))
            continue
        start = i
        while i < length and line[i] not in ' ()"':
            i += 1
        tokens.append(line[start:i])
    return tokens


def _parse_fetch_items(text: str) -> list[str]:
    """Split FETCH data items, keeping BODY[...] sections in one item."""
    text = text.strip()
    if text.startswith("(") and text.endswith(")"):
        text = text[1:-1]
    items: list[str] = []
    i, length = 0, len(text)
    while i < length:
        while i < length and text[i] == " ":
            i += 1
        if i >= length:
            break
        start = i
        if text[i] == "(":
            depth = 0
            while i < length:
                if text[i] == "(":
                    depth += 1
                elif text[i] == ")":
                    depth -= 1
                    if depth == 0:
                        i += 1
                        break
                i += 1
            items.append(text[start:i])
            continue
        while i < length and text[i] != " ":
            if text[i] == "[":
                depth = 0
                while i < length:
                    if text[i] == "[":
                        depth += 1
                    elif text[i] == "]":
                        depth -= 1
                        if depth == 0:
                            i += 1
                            break
                    i += 1
                continue
            if text[i] == "<":
                while i < length and text[i] != ">":
                    i += 1
                if i < length:
                    i += 1
                continue
            i += 1
        items.append(text[start:i].strip())
    return [item for item in items if item]


def _expand_set(spec: str, total: int, uid_mode: bool, entries: list[tuple[int, int]]) -> list[int]:
    """Expand a message set (1:5,7,9:*) into sequence numbers.

    In ``uid_mode`` the set members are UIDs: a range selects every
    existing UID inside the numeric range (RFC 3501, UID command).
    """
    selected: set[int] = set()
    for chunk in spec.split(","):
        chunk = chunk.strip().strip('"')
        if not chunk:
            continue
        member = _SET_MEMBER_RE.match(chunk)
        if member is None:
            continue
        lo = member.group(1)
        hi = member.group(2) or lo
        if uid_mode:
            lo_num = None if lo == "*" else int(lo)
            hi_num = None if hi == "*" else int(hi)
            uids = [uid for uid, _ in entries]
            if lo_num is None:
                lo_num = uids[-1] if uids else 0
            if hi_num is None:
                hi_num = uids[-1] if uids else 0
            if lo_num > hi_num:
                lo_num, hi_num = hi_num, lo_num
            wanted = {uid for uid, _ in entries if lo_num <= uid <= hi_num}
            for index, (uid, _) in enumerate(entries, start=1):
                if uid in wanted:
                    selected.add(index)
        else:
            lo_num = total if lo == "*" else int(lo)
            hi_num = total if hi == "*" else int(hi)
            if lo_num > hi_num:
                lo_num, hi_num = hi_num, lo_num
            for seq in range(max(lo_num, 1), min(hi_num, total) + 1):
                selected.add(seq)
    return sorted(selected)


# --- flag storage ----------------------------------------------------------


class _FlagStore:
    """IMAP flags of one mailbox persisted next to the .eml files."""

    def __init__(self, box_dir: Path) -> None:
        self._path = box_dir / _FLAGS_FILE
        self._flags: dict[int, set[str]] = {}
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                for uid_text, flag_list in data.items():
                    if uid_text.isdigit() and isinstance(flag_list, list):
                        self._flags[int(uid_text)] = {
                            str(flag) for flag in flag_list if str(flag).startswith("\\")
                        }
        except (OSError, ValueError):
            self._flags = {}

    def get(self, uid: int) -> set[str]:
        return set(self._flags.get(uid, ()))

    def set(self, uid: int, flags: set[str]) -> None:
        self._flags[uid] = set(flags)
        self._save()

    def discard(self, uid: int) -> None:
        if uid in self._flags:
            del self._flags[uid]
            self._save()

    def _save(self) -> None:
        payload = {str(uid): sorted(flags) for uid, flags in sorted(self._flags.items())}
        try:
            tmp = self._path.with_name(self._path.name + ".tmp")
            tmp.write_text(json.dumps(payload), encoding="utf-8")
            tmp.replace(self._path)
        except OSError:
            pass  # flags are best effort; mail delivery itself never fails


# --- SEARCH ----------------------------------------------------------------


class _MsgCtx:
    """Everything one SEARCH/FETCH predicate needs to know about a message."""

    def __init__(self, seq: int, uid: int, size: int, raw: bytes, flags: set[str], path: Path) -> None:
        self.seq = seq
        self.uid = uid
        self.size = size
        self.raw = raw
        self.flags = set(flags)
        header_lines, self.body = _split_header_body(raw)
        self.values = _parse_header_values(header_lines)
        self.date = _internaldate(path)[:11]  # dd-Mon-yyyy


def _compile_search(tokens: list[str], uid_mode: bool, entries: list[tuple[int, int]]):
    """Compile SEARCH keys into one predicate(ctx) -> bool.

    Supported keys: ALL, ANSWERED/DELETED/DRAFT/FLAGGED/SEEN and the UN*
    variants, NEW, OLD, RECENT (always false here), OR, NOT, parenthesized
    groups, SUBJECT/FROM/TO/CC/BCC/TEXT/BODY "string",
    HEADER "name" "string", KEYWORD/UNKEYWORD flag, LARGER/SMALLER n,
    ON/BEFORE/SINCE date, bare sequence sets and UID sets.
    """

    def key(tokens: list[str], index: int) -> tuple[object, int]:
        if index >= len(tokens):
            return (lambda ctx: True), index
        token = tokens[index]
        upper = token.upper()
        no_arg = {
            "ALL": lambda ctx: True,
            "ANSWERED": lambda ctx: "\\Answered" in ctx.flags,
            "DELETED": lambda ctx: "\\Deleted" in ctx.flags,
            "DRAFT": lambda ctx: "\\Draft" in ctx.flags,
            "FLAGGED": lambda ctx: "\\Flagged" in ctx.flags,
            "SEEN": lambda ctx: "\\Seen" in ctx.flags,
            "UNANSWERED": lambda ctx: "\\Answered" not in ctx.flags,
            "UNDELETED": lambda ctx: "\\Deleted" not in ctx.flags,
            "UNDRAFT": lambda ctx: "\\Draft" not in ctx.flags,
            "UNFLAGGED": lambda ctx: "\\Flagged" not in ctx.flags,
            "UNSEEN": lambda ctx: "\\Seen" not in ctx.flags,
            "NEW": lambda ctx: "\\Seen" not in ctx.flags,
            "OLD": lambda ctx: "\\Seen" in ctx.flags,
            "RECENT": lambda ctx: False,
        }
        if upper in no_arg:
            return no_arg[upper], index + 1
        if token == "(":
            predicates: list[object] = []
            cursor = index + 1
            while cursor < len(tokens) and tokens[cursor] != ")":
                predicate, cursor = key(tokens, cursor)
                predicates.append(predicate)
            combined = _all_of(predicates)
            return combined, cursor + 1 if cursor < len(tokens) else cursor
        if upper == "NOT":
            inner, after = key(tokens, index + 1)
            return (lambda ctx, inner=inner: not inner(ctx)), after
        if upper == "OR":
            left, mid = key(tokens, index + 1)
            right, after = key(tokens, mid)
            return (lambda ctx, l=left, r=right: l(ctx) or r(ctx)), after
        one_string = {"SUBJECT", "FROM", "TO", "CC", "BCC", "TEXT", "BODY"}
        if upper in one_string:
            arg = tokens[index + 1] if index + 1 < len(tokens) else ""
            lowered = arg.lower()
            if upper == "TEXT" or upper == "BODY":
                return (lambda ctx, a=lowered: a in ctx.raw.decode("utf-8", "replace").lower()), index + 2
            header = "subject" if upper == "SUBJECT" else upper.lower()
            return (lambda ctx, h=header, a=lowered: a in ctx.values.get(h, "").lower()), index + 2
        if upper == "HEADER":
            name = (tokens[index + 1] if index + 1 < len(tokens) else "").lower()
            value = (tokens[index + 2] if index + 2 < len(tokens) else "").lower()
            return (
                lambda ctx, n=name, v=value: v in ctx.values.get(n, "").lower()
            ), index + 3
        if upper in ("KEYWORD", "UNKEYWORD"):
            flag = tokens[index + 1] if index + 1 < len(tokens) else ""
            if not flag.startswith("\\"):
                flag = "\\" + flag
            wanted = upper == "KEYWORD"
            return (lambda ctx, f=flag, w=wanted: (f in ctx.flags) == w), index + 2
        if upper in ("LARGER", "SMALLER"):
            bound = tokens[index + 1] if index + 1 < len(tokens) else ""
            if not bound.isdigit():
                return (lambda ctx: False), index + 2
            wanted_larger = upper == "LARGER"
            return (
                lambda ctx, b=int(bound), w=wanted_larger: (ctx.size > b) if w else (ctx.size < b)
            ), index + 2
        if upper in ("ON", "BEFORE", "SINCE"):
            arg = tokens[index + 1] if index + 1 < len(tokens) else ""
            mode = upper
            return (
                lambda ctx, a=arg, m=mode:
                    (ctx.date == a) if m == "ON"
                    else (ctx.date < a) if m == "BEFORE"
                    else (ctx.date > a)
            ), index + 2
        if upper == "UID":
            spec = tokens[index + 1] if index + 1 < len(tokens) else ""
            indexes = _expand_set(spec, len(entries), True, entries)
            wanted = {entries[i - 1][0] for i in indexes}
            return (lambda ctx, w=wanted: ctx.uid in w), index + 2
        if _SET_MEMBER_RE.match(token):
            indexes = _expand_set(token, len(entries), uid_mode, entries)
            numbers = {entries[i - 1][0] for i in indexes} if uid_mode else set(indexes)
            return (lambda ctx, n=numbers: (ctx.uid if uid_mode else ctx.seq) in n), index + 1
        # Unknown key: the whole search matches nothing (RFC 3501: NO would
        # be fine too, but staying permissive keeps clients working).
        return (lambda ctx: False), index + 1

    def _all_of(predicates: list) -> object:
        def combined(ctx, preds=tuple(predicates)) -> bool:
            return all(predicate(ctx) for predicate in preds)
        return combined

    predicate, _ = key(tokens, 0)
    return predicate


# --- one client session ----------------------------------------------------


class _IMAPSession:
    """State machine for one connected IMAP client."""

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
        self._state = "NOT_AUTHENTICATED"
        self._mailbox: Mailbox | None = None
        self._read_only = False
        self._entries: list[tuple[int, int]] = []
        self._flags: _FlagStore | None = None

    # --- low level I/O ---------------------------------------------------

    async def _send_raw(self, data: bytes) -> None:
        self._writer.write(data)
        await self._writer.drain()

    async def _send_line(self, line: str, warn: bool = False) -> None:
        payload = (line + "\r\n").encode("ascii", "backslashreplace")
        await self._send_raw(payload)
        if warn:
            console.warn(f"IMAP resp ({self._peer}): {line[:96]}")
        else:
            console.log(f"IMAP resp ({self._peer}): {line[:96]}")

    # --- helpers ---------------------------------------------------------

    def _log_cmd(self, cmd: str, line: str) -> None:
        if cmd in ("LOGIN", "AUTHENTICATE"):
            console.log(f"IMAP cmd ({self._peer}): {cmd} ***")
        else:
            console.log(f"IMAP cmd ({self._peer}): {line[:96]}")

    def _message_path(self, uid: int) -> Path:
        assert self._mailbox is not None
        return self._storage.mailbox_dir(self._mailbox.login) / f"{uid}.eml"

    def _refresh_entries(self) -> int | None:
        """Re-read the mailbox; announce growth with the new count."""
        if self._mailbox is None:
            return None
        fresh = self._storage.list_messages(self._mailbox.login)
        if len(fresh) > len(self._entries):
            self._entries = fresh
            return len(fresh)
        return None

    # --- main loop --------------------------------------------------------

    async def run(self) -> None:
        """Serve commands for this client until LOGOUT or disconnect."""
        console.log(f"IMAP connection from {self._peer}")
        try:
            await self._send_line("* OK IMAP4rev1 ready")
            while True:
                raw_line = await self._reader.readline()
                if not raw_line:
                    console.log(f"IMAP disconnected ({self._peer})")
                    break
                if len(raw_line) > _MAX_LINE_BYTES:
                    await self._send_line("* BAD line too long", warn=True)
                    continue
                line = raw_line.rstrip(b"\r\n").decode("utf-8", "backslashreplace")
                if not line.strip():
                    continue
                match = _CMD_RE.match(line)
                if match is None:
                    await self._send_line("* BAD invalid command line", warn=True)
                    continue
                tag, cmd, rest = match.group(1), match.group(2).upper(), match.group(3) or ""
                self._log_cmd(cmd, f"{tag} {cmd} {rest}".strip())
                should_close = await self._dispatch(tag, cmd, rest)
                if should_close:
                    break
        except (ConnectionResetError, BrokenPipeError, asyncio.IncompleteReadError):
            console.log(f"IMAP connection closed ({self._peer})")
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # pragma: no cover - defensive
            console.err(f"IMAP session error ({self._peer}): {type(exc).__name__}: {exc}")
        finally:
            try:
                self._writer.close()
                await self._writer.wait_closed()
            except OSError:
                pass

    # --- dispatch ---------------------------------------------------------

    async def _dispatch(self, tag: str, cmd: str, rest: str) -> bool:
        """Handle one command. Return True when the session must close."""
        try:
            if cmd == "CAPABILITY":
                await self._send_line(f"* CAPABILITY {_CAPABILITIES}")
                await self._send_line(f"{tag} OK CAPABILITY completed")
            elif cmd == "NOOP":
                await self._handle_noop(tag)
            elif cmd == "ID":
                await self._send_line('* ID ("name" "P_Mail_Server")')
                await self._send_line(f"{tag} OK ID completed")
            elif cmd == "LOGOUT":
                await self._send_line("* BYE IMAP server logging out")
                await self._send_line(f"{tag} OK LOGOUT completed")
                return True
            elif cmd == "ENABLE":
                await self._send_line(f"{tag} OK ENABLE completed")
            elif cmd == "NAMESPACE":
                await self._send_line('* NAMESPACE (("" "/")) NIL NIL')
                await self._send_line(f"{tag} OK NAMESPACE completed")
            elif self._state == "NOT_AUTHENTICATED":
                await self._handle_preauth(tag, cmd, rest)
            elif cmd in ("LOGIN", "AUTHENTICATE"):
                await self._send_line(f"{tag} NO [ALREADYAUTHENTICATED] already authenticated", warn=True)
            elif cmd in ("SELECT", "EXAMINE", "LIST", "LSUB", "STATUS", "APPEND",
                         "CREATE", "DELETE", "RENAME", "SUBSCRIBE", "UNSUBSCRIBE"):
                await self._handle_mailbox_cmd(tag, cmd, rest)
            elif cmd == "UID":
                await self._handle_uid(tag, rest)
            elif cmd in ("CHECK", "CLOSE", "EXPUNGE", "SEARCH", "FETCH", "STORE", "COPY"):
                await self._require_selected(tag, cmd, rest, uid_mode=False)
            else:
                await self._send_line(f"{tag} BAD unknown command {cmd}", warn=True)
        except asyncio.CancelledError:
            raise
        except (ConnectionResetError, BrokenPipeError):
            raise
        except Exception as exc:  # pragma: no cover - defensive
            console.err(f"IMAP command error ({self._peer}): {cmd}: {type(exc).__name__}: {exc}")
            await self._send_line(f"{tag} NO internal server error", warn=True)
        return False

    # --- NOT_AUTHENTICATED state -----------------------------------------

    async def _handle_preauth(self, tag: str, cmd: str, rest: str) -> None:
        if cmd == "LOGIN":
            await self._handle_login(tag, rest)
        elif cmd == "AUTHENTICATE":
            await self._handle_authenticate(tag, rest)
        elif cmd in _KNOWN_COMMANDS:
            await self._send_line(f"{tag} NO {cmd} not valid in NOT_AUTHENTICATED state", warn=True)
        else:
            await self._send_line(f"{tag} BAD unknown command {cmd}", warn=True)

    def _resolve_login(self, user: str) -> Mailbox | None:
        login = user.strip()
        if "@" in login:
            login = login.rsplit("@", 1)[0]
        return self._config.mailbox(login)

    def _check_password(self, mailbox: Mailbox, password: str) -> bool:
        if not self._config.settings.imap_auth_required:
            return True
        if mailbox.password == "":
            return True
        return mailbox.password == password

    async def _handle_login(self, tag: str, rest: str) -> None:
        args = _tokenize(rest)
        if len(args) != 2:
            await self._send_line(f"{tag} BAD LOGIN requires user and password", warn=True)
            return
        user, password = args
        mailbox = self._resolve_login(user)
        if mailbox is None or not self._check_password(mailbox, password):
            console.warn(f"IMAP auth failed ({self._peer}): no such mailbox or bad password")
            await self._send_line(f"{tag} NO [AUTHENTICATIONFAILED] invalid credentials", warn=True)
            return
        self._mailbox = mailbox
        self._state = "AUTHENTICATED"
        console.log(f"IMAP auth OK ({self._peer}): mailbox={mailbox.login}")
        await self._send_line(f"{tag} OK LOGIN completed")

    async def _handle_authenticate(self, tag: str, rest: str) -> None:
        parts = rest.split(None, 1)
        mechanism = parts[0].upper() if parts else ""
        if mechanism != "PLAIN":
            await self._send_line(f"{tag} NO [CANNOT] only AUTHENTICATE PLAIN is supported", warn=True)
            return
        encoded = parts[1].strip() if len(parts) > 1 else ""
        if not encoded:
            await self._send_raw(b"+ \r\n")
            raw_line = await self._reader.readline()
            if not raw_line:
                raise ConnectionResetError("client gone during AUTHENTICATE")
            encoded = raw_line.strip().decode("ascii", "ignore")
        if encoded == "*":
            await self._send_line(f"{tag} BAD AUTHENTICATE cancelled", warn=True)
            return
        try:
            decoded = base64.b64decode(encoded, validate=True)
        except (ValueError, base64.binascii.Error):
            await self._send_line(f"{tag} BAD invalid base64 in AUTHENTICATE", warn=True)
            return
        parts_of_plain = decoded.split(b"\x00")
        if len(parts_of_plain) != 3:
            await self._send_line(f"{tag} BAD malformed PLAIN response", warn=True)
            return
        user = parts_of_plain[1].decode("utf-8", "backslashreplace")
        password = parts_of_plain[2].decode("utf-8", "backslashreplace")
        mailbox = self._resolve_login(user)
        if mailbox is None or not self._check_password(mailbox, password):
            console.warn(f"IMAP auth failed ({self._peer}): no such mailbox or bad password")
            await self._send_line(f"{tag} NO [AUTHENTICATIONFAILED] invalid credentials", warn=True)
            return
        self._mailbox = mailbox
        self._state = "AUTHENTICATED"
        console.log(f"IMAP auth OK ({self._peer}): mailbox={mailbox.login}")
        await self._send_line(f"{tag} OK AUTHENTICATE PLAIN completed")

    # --- mailbox level commands -------------------------------------------

    async def _handle_noop(self, tag: str) -> None:
        count = self._refresh_entries() if self._state == "SELECTED" else None
        if count is not None:
            await self._send_line(f"* {count} EXISTS")
        await self._send_line(f"{tag} OK NOOP completed")

    async def _handle_mailbox_cmd(self, tag: str, cmd: str, rest: str) -> None:
        if cmd in ("SELECT", "EXAMINE"):
            await self._handle_select(tag, cmd, rest)
        elif cmd in ("LIST", "LSUB"):
            await self._handle_list(tag, cmd, rest)
        elif cmd == "STATUS":
            await self._handle_status(tag, rest)
        elif cmd == "APPEND":
            await self._handle_append(tag, rest)
        elif cmd == "CREATE":
            await self._send_line(f"{tag} NO [ALREADYEXISTS] this server supports only INBOX", warn=True)
        elif cmd in ("DELETE", "RENAME"):
            await self._send_line(f"{tag} NO cannot delete or rename INBOX in this server", warn=True)
        elif cmd in ("SUBSCRIBE", "UNSUBSCRIBE"):
            args = _tokenize(rest)
            if args and _is_inbox(args[0]):
                await self._send_line(f"{tag} OK {cmd} completed")
            else:
                await self._send_line(f"{tag} NO no such mailbox", warn=True)

    async def _handle_select(self, tag: str, cmd: str, rest: str) -> None:
        args = _tokenize(rest)
        if not args:
            await self._send_line(f"{tag} BAD {cmd} requires a mailbox name", warn=True)
            return
        if not _is_inbox(args[0]):
            await self._send_line(f"{tag} NO [NONEXISTENT] this server supports only INBOX", warn=True)
            return
        assert self._mailbox is not None
        self._entries = self._storage.list_messages(self._mailbox.login)
        self._flags = _FlagStore(self._storage.mailbox_dir(self._mailbox.login))
        self._read_only = cmd == "EXAMINE"
        self._state = "SELECTED"
        count = len(self._entries)
        unseen = sum(1 for uid, _ in self._entries if "\\Seen" not in self._flags.get(uid))
        next_uid = (self._entries[-1][0] + 1) if self._entries else 1
        await self._send_line("* FLAGS (" + " ".join(_SYSTEM_FLAGS) + ")")
        await self._send_line(f"* {count} EXISTS")
        await self._send_line("* 0 RECENT")
        if unseen:
            await self._send_line(f"* OK [UNSEEN {next_uid - 1}] first unseen")
        permission = "READ-ONLY" if self._read_only else "READ-WRITE"
        permanent = "()" if self._read_only else " ".join(_SYSTEM_FLAGS)
        await self._send_line(f"* OK [PERMANENTFLAGS ({permanent})] flags permitted")
        await self._send_line("* OK [UIDVALIDITY 1] UIDs valid")
        await self._send_line(f"* OK [UIDNEXT {next_uid}] predicted next UID")
        await self._send_line(f"{tag} OK [{permission}] {cmd} INBOX completed")

    async def _handle_list(self, tag: str, cmd: str, rest: str) -> None:
        args = _tokenize(rest)
        pattern = args[1] if len(args) >= 2 else "*"
        if pattern == "":
            await self._send_line('* LIST (\\Noselect) "/" ""')
        elif pattern in ("*", "%") or _is_inbox(pattern):
            await self._send_line(f'* {cmd} (\\HasNoChildren) "/" "INBOX"')
        await self._send_line(f"{tag} OK {cmd} completed")

    async def _handle_status(self, tag: str, rest: str) -> None:
        args = _tokenize(rest)
        if not args or not _is_inbox(args[0]):
            await self._send_line(f"{tag} NO [NONEXISTENT] this server supports only INBOX", warn=True)
            return
        assert self._mailbox is not None
        entries = self._storage.list_messages(self._mailbox.login)
        flags = _FlagStore(self._storage.mailbox_dir(self._mailbox.login))
        wanted = {a.strip('()\"').upper() for a in args[1:]}
        parts: list[str] = []
        if "MESSAGES" in wanted or not wanted:
            parts.append(f"MESSAGES {len(entries)}")
        if "RECENT" in wanted:
            parts.append("RECENT 0")
        if "UIDNEXT" in wanted:
            parts.append(f"UIDNEXT {(entries[-1][0] + 1) if entries else 1}")
        if "UIDVALIDITY" in wanted:
            parts.append("UIDVALIDITY 1")
        if "UNSEEN" in wanted:
            unseen = sum(1 for uid, _ in entries if "\\Seen" not in flags.get(uid))
            parts.append(f"UNSEEN {unseen}")
        await self._send_line('* STATUS "INBOX" (' + " ".join(parts) + ")")
        await self._send_line(f"{tag} OK STATUS completed")

    async def _handle_append(self, tag: str, rest: str) -> None:
        assert self._mailbox is not None
        if self._read_only and self._state == "SELECTED":
            await self._send_line(f"{tag} NO mailbox is read-only", warn=True)
            return
        literal = _LITERAL_RE.search(rest)
        if literal is None:
            await self._send_line(f"{tag} BAD APPEND requires a literal {{size}}", warn=True)
            return
        head = rest[:literal.start()].strip()
        if not _is_inbox(head.split(None, 1)[0] if head.split() else ""):
            await self._send_line(f"{tag} NO [TRYCREATE] this server supports only INBOX", warn=True)
            return
        flag_words: list[str] = []
        flags_match = re.search(r"\(([^()]*)\)\s*$", head)
        if flags_match:
            flag_words = [w for w in flags_match.group(1).split() if w.startswith("\\")]
        size = int(literal.group(1))
        if size > _MAX_LITERAL_BYTES:
            await self._send_line(f"{tag} NO literal too large", warn=True)
            return
        if literal.group(2) != "+":
            await self._send_raw(b"+ Ready for literal data\r\n")
        data = await self._reader.readexactly(size)
        await self._reader.readline()  # CRLF terminating the command
        uid = self._storage.save_message(self._mailbox.login, data)
        if flag_words:
            _FlagStore(self._storage.mailbox_dir(self._mailbox.login)).set(uid, set(flag_words))
        console.log(f"IMAP append ({self._mailbox.login}): uid={uid} size={size}")
        await self._send_line(f"{tag} OK [APPENDUID 1 {uid}] APPEND completed")

    # --- SELECTED state ----------------------------------------------------

    async def _require_selected(self, tag: str, cmd: str, rest: str, uid_mode: bool) -> None:
        if self._state != "SELECTED":
            await self._send_line(f"{tag} NO no mailbox selected", warn=True)
            return
        await self._handle_selected_cmd(tag, cmd, rest, uid_mode)

    async def _handle_uid(self, tag: str, rest: str) -> None:
        parts = rest.split(None, 1)
        if not parts:
            await self._send_line(f"{tag} BAD UID requires a command", warn=True)
            return
        sub_cmd = parts[0].upper()
        sub_rest = parts[1] if len(parts) > 1 else ""
        if sub_cmd not in ("FETCH", "STORE", "SEARCH", "COPY", "EXPUNGE"):
            await self._send_line(f"{tag} BAD UID does not support {sub_cmd}", warn=True)
            return
        await self._require_selected(tag, sub_cmd, sub_rest, uid_mode=True)

    async def _handle_selected_cmd(self, tag: str, cmd: str, rest: str, uid_mode: bool) -> None:
        count = self._refresh_entries()
        if count is not None:
            await self._send_line(f"* {count} EXISTS")
        if cmd == "CHECK":
            await self._send_line(f"{tag} OK CHECK completed")
        elif cmd == "CLOSE":
            if not self._read_only:
                await self._expunge(announce=False)
            self._state = "AUTHENTICATED"
            self._read_only = False
            self._entries = []
            await self._send_line(f"{tag} OK CLOSE completed")
        elif cmd == "EXPUNGE":
            if uid_mode and rest.strip():
                target = set(self._expand_uids(rest.strip()))
                await self._expunge(announce=True, target_uids=target)
            else:
                await self._expunge(announce=True)
            await self._send_line(f"{tag} OK {'UID ' if uid_mode else ''}EXPUNGE completed")
        elif cmd == "SEARCH":
            await self._handle_search(tag, rest, uid_mode)
        elif cmd == "FETCH":
            await self._handle_fetch(tag, rest, uid_mode)
        elif cmd == "STORE":
            await self._handle_store(tag, rest, uid_mode)
        elif cmd == "COPY":
            await self._handle_copy(tag, rest, uid_mode)

    def _expand_uids(self, spec: str) -> list[int]:
        indexes = _expand_set(spec, len(self._entries), True, self._entries)
        return [self._entries[i - 1][0] for i in indexes]

    async def _expunge(self, announce: bool, target_uids: set[int] | None = None) -> None:
        """Delete messages flagged \\Deleted; emit untagged EXPUNGE lines."""
        assert self._mailbox is not None and self._flags is not None
        removed: list[int] = []
        for seq in range(len(self._entries), 0, -1):
            uid = self._entries[seq - 1][0]
            if "\\Deleted" not in self._flags.get(uid):
                continue
            if target_uids is not None and uid not in target_uids:
                continue
            if announce:
                await self._send_line(f"* {seq} EXPUNGE")
            removed.append(uid)
        if not removed:
            return
        self._storage.delete_messages(self._mailbox.login, removed)
        for uid in removed:
            self._flags.discard(uid)
        gone = set(removed)
        self._entries = [entry for entry in self._entries if entry[0] not in gone]
        console.log(f"IMAP expunge ({self._mailbox.login}): deleted={len(removed)}")

    async def _handle_search(self, tag: str, rest: str, uid_mode: bool) -> None:
        tokens = _search_tokens(rest)
        if tokens and tokens[0].upper() == "CHARSET":
            tokens = tokens[2:]
        predicate = _compile_search(tokens, uid_mode, self._entries)
        found: list[int] = []
        for seq, (uid, size) in enumerate(self._entries, start=1):
            raw = self._storage.get_message(self._mailbox.login, uid)
            if raw is None:
                continue
            flags = self._flags.get(uid) if self._flags else set()
            ctx = _MsgCtx(seq, uid, size, raw, flags, self._message_path(uid))
            if predicate(ctx):
                found.append(uid if uid_mode else seq)
        key = "UID" if uid_mode else "seq"
        console.log(f"IMAP search ({self._peer}): {key} matched={len(found)}")
        await self._send_line("* SEARCH" + (" " + " ".join(str(v) for v in found) if found else ""))
        await self._send_line(f"{tag} OK {'UID ' if uid_mode else ''}SEARCH completed")

    async def _handle_fetch(self, tag: str, rest: str, uid_mode: bool) -> None:
        parts = rest.split(None, 1)
        if len(parts) < 2:
            await self._send_line(f"{tag} BAD FETCH requires a message set and items", warn=True)
            return
        spec, items_raw = parts
        items = _parse_fetch_items(items_raw)
        if not items:
            await self._send_line(f"{tag} BAD FETCH requires at least one item", warn=True)
            return
        if uid_mode and not any(item.upper() == "UID" for item in items):
            # RFC 3501: UID FETCH responses always include the UID item.
            items = ["UID"] + items
        for seq in _expand_set(spec, len(self._entries), uid_mode, self._entries):
            response = self._fetch_one(seq, items, uid_mode)
            if response is None:
                continue
            await self._send_raw(response)
        await self._send_line(f"{tag} OK {'UID ' if uid_mode else ''}FETCH completed")

    def _fetch_one(self, seq: int, items: list[str], uid_mode: bool) -> bytes | None:
        """Build one '* n FETCH (...)' response as raw bytes."""
        assert self._mailbox is not None and self._flags is not None
        uid, size = self._entries[seq - 1]
        raw = self._storage.get_message(self._mailbox.login, uid)
        if raw is None:
            return None
        flags = self._flags.get(uid)
        if not self._read_only and "\\Seen" not in flags:
            if any(_implicit_seen(item) for item in items):
                flags = set(flags) | {"\\Seen"}
                self._flags.set(uid, flags)
                console.log(f"IMAP seen ({self._mailbox.login}): uid={uid}")
        pieces: list[bytes] = [f"* {seq} FETCH (".encode("ascii")]
        first = True
        for item in items:
            chunk = self._fetch_item_bytes(item, uid, size, raw, flags)
            if chunk is None:
                continue
            if not first:
                pieces.append(b" ")
            pieces.append(chunk)
            first = False
        pieces.append(b")\r\n")
        return b"".join(pieces)

    def _fetch_item_bytes(self, item: str, uid: int, size: int, raw: bytes, flags: set[str]) -> bytes | None:
        plain = item.upper()
        if plain == "FLAGS":
            return b"FLAGS (" + _flags_bytes(flags) + b")"
        if plain == "UID":
            return f"UID {uid}".encode("ascii")
        if plain == "INTERNALDATE":
            return f"INTERNALDATE {_internaldate(self._message_path(uid))}".encode("ascii")
        if plain == "RFC822.SIZE":
            return f"RFC822.SIZE {size}".encode("ascii")
        if plain == "ENVELOPE":
            return b"ENVELOPE " + _envelope_bytes(raw)
        if plain in ("BODY", "BODYSTRUCTURE"):
            return plain.encode("ascii") + b" " + _bodystructure_bytes(raw)
        if plain == "RFC822":
            return b"RFC822 " + _literal(raw)
        if plain == "RFC822.HEADER":
            header_lines, _ = _split_header_body(raw)
            return b"RFC822.HEADER " + _literal(b"\r\n".join(header_lines) + b"\r\n\r\n")
        if plain == "RFC822.TEXT":
            _, body = _split_header_body(raw)
            return b"RFC822.TEXT " + _literal(body)
        body_item = _BODY_ITEM_RE.match(item)
        if body_item is None:
            return None
        section, partial = body_item.group(2), body_item.group(3)
        if section is None:
            header_lines, _ = _split_header_body(raw)
            data = b"\r\n".join(header_lines) + b"\r\n\r\n"
        else:
            data = _section_bytes(section, raw)
            if data is None:
                return item.encode("ascii") + b" NIL"
        data = _apply_partial(data, partial)
        return item.encode("ascii") + b" " + _literal(data)

    async def _handle_store(self, tag: str, rest: str, uid_mode: bool) -> None:
        if self._read_only:
            await self._send_line(f"{tag} NO mailbox is read-only", warn=True)
            return
        parts = rest.split(None, 2)
        if len(parts) < 3:
            await self._send_line(f"{tag} BAD STORE requires set, item and flags", warn=True)
            return
        spec, item_raw, flags_raw = parts
        item = item_raw.upper()
        silent = item.endswith(".SILENT")
        if silent:
            item = item[:-7]
        if item not in ("FLAGS", "+FLAGS", "-FLAGS"):
            await self._send_line(f"{tag} BAD STORE item must be FLAGS, +FLAGS or -FLAGS", warn=True)
            return
        flag_words = [w for w in re.split(r"[()\s]+", flags_raw) if w]
        if not flag_words:
            await self._send_line(f"{tag} BAD STORE requires flags", warn=True)
            return
        assert self._flags is not None
        for seq in _expand_set(spec, len(self._entries), uid_mode, self._entries):
            uid = self._entries[seq - 1][0]
            current = self._flags.get(uid)
            if item == "FLAGS":
                updated = set(flag_words)
            elif item == "+FLAGS":
                updated = current | set(flag_words)
            else:
                updated = current - set(flag_words)
            self._flags.set(uid, updated)
            if silent:
                continue
            response = (
                f"* {seq} FETCH (UID {uid} FLAGS (".encode("ascii")
                + _flags_bytes(updated)
                + b"))\r\n"
            )
            await self._send_raw(response)
        await self._send_line(f"{tag} OK {'UID ' if uid_mode else ''}STORE completed")

    async def _handle_copy(self, tag: str, rest: str, uid_mode: bool) -> None:
        parts = rest.split(None, 1)
        if len(parts) < 2:
            await self._send_line(f"{tag} BAD COPY requires a set and a mailbox", warn=True)
            return
        spec, mailbox_name = parts
        args = _tokenize(mailbox_name)
        if not args or not _is_inbox(args[0]):
            await self._send_line(f"{tag} NO [TRYCREATE] this server supports only INBOX", warn=True)
            return
        if self._read_only:
            await self._send_line(f"{tag} NO mailbox is read-only", warn=True)
            return
        assert self._mailbox is not None
        source_uids: list[int] = []
        new_uids: list[int] = []
        for seq in _expand_set(spec, len(self._entries), uid_mode, self._entries):
            uid = self._entries[seq - 1][0]
            raw = self._storage.get_message(self._mailbox.login, uid)
            if raw is None:
                continue
            source_uids.append(uid)
            new_uids.append(self._storage.save_message(self._mailbox.login, raw))
        if not source_uids:
            await self._send_line(f"{tag} NO no messages copied", warn=True)
            return
        console.log(f"IMAP copy ({self._mailbox.login}): copied={len(source_uids)}")
        source_set = f"{source_uids[0]}:{source_uids[-1]}" if len(source_uids) > 1 else f"{source_uids[0]}"
        target_set = f"{new_uids[0]}:{new_uids[-1]}" if len(new_uids) > 1 else f"{new_uids[0]}"
        await self._send_line(f"{tag} OK [COPYUID 1 {source_set} {target_set}] COPY completed")


# --- server ----------------------------------------------------------------


class IMAPServer:
    """Asyncio IMAP server bound to settings.imap_host:settings.imap_port."""

    def __init__(self, config: Config, storage: MailStorage) -> None:
        self._config = config
        self._storage = storage
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._server: asyncio.Server | None = None
        self._tasks: set[asyncio.Task[None]] = set()
        self._bound_port: int = config.settings.imap_port
        self._bound_host: str | None = None

    @property
    def host(self) -> str:
        """The host the server listens on."""
        return self._config.settings.imap_host

    @property
    def bound_host(self) -> str:
        """The host actually bound after start; the config value before it."""
        if self._thread is not None:
            return describe_bind_host(self._bound_host)
        return self._config.settings.imap_host

    @property
    def port(self) -> int:
        """The port the server listens on."""
        return self._bound_port

    def _client_connected(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        session = _IMAPSession(self._config, self._storage, reader, writer)
        task = asyncio.create_task(session.run())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def start(self) -> None:
        """Start the IMAP server in a background asyncio thread."""
        if self._thread is not None:
            raise RuntimeError("IMAP server is already running")

        ready: Future[int] = Future()
        settings = self._config.settings
        host, warning = normalize_bind_host(settings.imap_host)
        if warning:
            console.warn(f"IMAP host {warning}; binding to all interfaces instead")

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
                            port=settings.imap_port,
                        )
                    )
                except OSError as first_error:
                    if host is None:
                        raise
                    # Same policy as SMTP/POP3: an unusable configured host
                    # must not kill the service - fall back to all
                    # interfaces.
                    server = loop.run_until_complete(
                        asyncio.start_server(
                            self._client_connected,
                            host=None,
                            port=settings.imap_port,
                        )
                    )
                    bound_host = None
                    console.warn(
                        f"IMAP bind on {host} failed ({first_error}); "
                        "bound to all interfaces instead"
                    )
            except Exception as exc:
                ready.set_exception(exc)
                loop.close()
                self._loop = None
                return

            self._server = server
            self._bound_host = bound_host
            bound_port = settings.imap_port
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
            name="imap-server",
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
            f"IMAP listening on {describe_bind_host(self._bound_host)}:{self._bound_port}"
        )

    def stop(self) -> None:
        """Stop the IMAP server and wait for the background loop to exit."""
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
        console.log("IMAP stopped")
