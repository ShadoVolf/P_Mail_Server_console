"""Message storage: one message -- one .eml file (step 3).

Public API:
    MailStorage(root)  -- storage rooted at the given directory
    StorageError       -- invalid login (path traversal attempt) or a
                          message file that cannot be read

Layout: every mailbox gets its own subdirectory under the root; the
directory name equals the mailbox login. A message lives in the file
``<uid>.eml`` where uid is a monotonically increasing integer built
from a nanosecond timestamp plus an in-process counter, so uids are
never reused inside one run of the server.

The storage never trusts a login coming from the network: only
``[A-Za-z0-9._-]+`` without "." and ".." is accepted, and the resolved
mailbox path must stay inside the root directory. All error messages
are ASCII-only to keep the console output ASCII.
"""

from __future__ import annotations

import re
import time
from pathlib import Path

_LOGIN_RE = re.compile(r"^[A-Za-z0-9._-]+$")


class StorageError(ValueError):
    """A storage level problem: bad login or unreadable message file."""


class MailStorage:
    """File based storage of messages, one directory per mailbox."""

    def __init__(self, root: str | Path):
        self._root = Path(root)
        self._root.mkdir(parents=True, exist_ok=True)
        # uid: nanosecond timestamp at startup plus a growing counter,
        # so uids only grow and are never reused in this process.
        self._next_uid = time.time_ns()

    @property
    def root(self) -> Path:
        """The storage root directory (already created)."""
        return self._root

    def _new_uid(self) -> int:
        self._next_uid += 1
        return self._next_uid

    def mailbox_dir(self, login: str) -> Path:
        """Return the mailbox directory, creating it when needed.

        Raises StorageError when the login could escape the storage
        root (path traversal) or contains forbidden characters.
        """
        if not login or not _LOGIN_RE.match(login) or login in (".", ".."):
            raise StorageError(f"invalid mailbox login: {login!r}")
        root_resolved = self._root.resolve()
        try:
            box = (root_resolved / login).resolve()
        except OSError as exc:  # pragma: no cover - defensive
            raise StorageError(f"invalid mailbox login: {login!r}") from exc
        if box.parent != root_resolved:
            raise StorageError(f"login escapes storage root: {login!r}")
        box.mkdir(parents=True, exist_ok=True)
        return box

    def _message_path(self, login: str, uid) -> Path:
        """Path of one message file; uid must be a plain integer."""
        uid_text = str(uid)
        if not uid_text.isdigit():
            raise StorageError(f"invalid message uid: {uid_text!r}")
        return self.mailbox_dir(login) / f"{uid_text}.eml"

    def save_message(self, login: str, data: bytes) -> int:
        """Save one message into the mailbox, return its new uid."""
        uid = self._new_uid()
        path = self._message_path(login, uid)
        path.write_bytes(data)
        return uid

    def list_messages(self, login: str) -> list[tuple[int, int]]:
        """Return [(uid, size in bytes)] of the mailbox, uid ascending."""
        box = self.mailbox_dir(login)
        result: list[tuple[int, int]] = []
        for entry in box.iterdir():
            if not entry.is_file():
                continue
            name = entry.name
            if not name.endswith(".eml"):
                continue
            uid_text = name[: -len(".eml")]
            if not uid_text.isdigit():
                continue
            result.append((int(uid_text), entry.stat().st_size))
        result.sort()
        return result

    def get_message(self, login: str, uid) -> bytes | None:
        """Return the raw bytes of one message, or None if it is absent."""
        path = self._message_path(login, uid)
        try:
            return path.read_bytes()
        except FileNotFoundError:
            return None

    def delete_messages(self, login: str, uids) -> list[int]:
        """Physically delete the given messages; return deleted uids.

        Called by the POP3 server on QUIT. Unknown uids are skipped
        without an error.
        """
        deleted: list[int] = []
        for uid in uids:
            path = self._message_path(login, uid)
            try:
                path.unlink()
            except FileNotFoundError:
                continue
            deleted.append(int(uid))
        return sorted(deleted)
