"""Tests for mail_server.imap_server.

Covers the IMAP4rev1 subset served by the console using both
``imaplib.IMAP4`` (a realistic client: Thunderbird/Outlook speak the
same commands) and raw TCP sockets, plus the edge cases: greeting and
CAPABILITY, LOGIN (plain login and login@domain), AUTHENTICATE PLAIN,
wrong-password and unknown-user failures, LIST/STATUS/SELECT/EXAMINE,
FETCH (FLAGS, BODY[], BODY[HEADER], RFC822.SIZE, ENVELOPE, UID),
implicit and explicit \\Seen, STORE/SEARCH/EXPUNGE/CLOSE, APPEND with a
literal, UID variants and single-INBOX policy (CREATE/DELETE/RENAME).
"""

from __future__ import annotations

import base64
import imaplib
import socket

import pytest

from mail_server.config import build_config
from mail_server.imap_server import IMAPServer
from mail_server.storage import MailStorage

HOST = "127.0.0.1"

MSG_ALICE_1 = (
    b"From: sender@example.com\r\n"
    b"To: alice@example.local\r\n"
    b"Subject: first\r\n"
    b"Date: Mon, 09 Dec 2026 10:00:00 +0000\r\n"
    b"Message-ID: <m1@example.com>\r\n"
    b"\r\n"
    b"line one\r\n"
    b"line two\r\n"
)

MSG_ALICE_2 = (
    b"From: other@example.com\r\n"
    b"To: alice@example.local\r\n"
    b"Subject: second\r\n"
    b"\r\n"
    b"second payload\r\n"
)

MSG_BOB = (
    b"From: alice@example.local\r\n"
    b"To: bob@example.local\r\n"
    b"Subject: for bob\r\n"
    b"\r\n"
    b"Bob only payload\r\n"
)


def _free_port() -> int:
    """Pick a free TCP port on 127.0.0.1 for the test server."""
    with socket.socket() as sock:
        sock.bind((HOST, 0))
        return sock.getsockname()[1]


def _config(imap_auth_required: bool, port: int):
    """Config with alice (password) and bob (open) on a free IMAP port."""
    return build_config(
        {
            "settings": {
                "smtp_host": HOST,
                "pop3_host": HOST,
                "pop3_port": _free_port(),
                "imap_host": HOST,
                "imap_port": port,
                "smtp_auth_required": True,
                "pop3_auth_required": imap_auth_required,
                "imap_auth_required": imap_auth_required,
                "storage_root": "mail_storage",
            },
            "mailboxes": [
                {
                    "login": "alice",
                    "password": "secret-alice",
                    "domain": "example.local",
                },
                {
                    "login": "bob",
                    "password": "",
                    "domain": "example.local",
                },
            ],
        }
    )


@pytest.fixture()
def storage(tmp_path):
    """A message storage rooted in a temporary directory."""
    return MailStorage(tmp_path / "mail_storage")


@pytest.fixture()
def auth_server(storage):
    """IMAP server with imap_auth_required=true."""
    server = IMAPServer(_config(True, _free_port()), storage)
    server.start()
    yield server
    server.stop()


@pytest.fixture()
def open_server(storage):
    """IMAP server with imap_auth_required=false."""
    server = IMAPServer(_config(False, _free_port()), storage)
    server.start()
    yield server
    server.stop()


def _login_raw(sock: socket.socket, file, user: str, password: str) -> str:
    """Send LOGIN over a raw socket and return the tagged reply line."""
    sock.sendall(f"a1 LOGIN {user} {password}\r\n".encode("ascii"))
    lines: list[str] = []
    while True:
        line = file.readline().decode("ascii").rstrip("\r\n")
        lines.append(line)
        if line.startswith("a1 "):
            return line


# --- greeting, capability, logout ------------------------------------------


def test_greeting_and_capability(auth_server):
    with socket.create_connection((HOST, auth_server.port), timeout=5.0) as sock:
        file = sock.makefile("rb")
        greeting = file.readline().decode("ascii").rstrip("\r\n")
        assert greeting.startswith("* OK")
        assert "IMAP4rev1" in greeting
        sock.sendall(b"a1 CAPABILITY\r\n")
        lines = []
        while True:
            line = file.readline().decode("ascii").rstrip("\r\n")
            lines.append(line)
            if line.startswith("a1 "):
                break
        assert any(line.startswith("* CAPABILITY") for line in lines)
        assert lines[-1] == "a1 OK CAPABILITY completed"


def test_logout_sends_bye(auth_server):
    with socket.create_connection((HOST, auth_server.port), timeout=5.0) as sock:
        file = sock.makefile("rb")
        file.readline()  # greeting
        sock.sendall(b"a1 LOGOUT\r\n")
        lines = [file.readline().decode("ascii").rstrip("\r\n") for _ in range(2)]
        assert lines[0].startswith("* BYE")
        assert lines[1].startswith("a1 OK")


def test_unknown_command_is_bad(auth_server):
    with socket.create_connection((HOST, auth_server.port), timeout=5.0) as sock:
        file = sock.makefile("rb")
        file.readline()
        sock.sendall(b"a1 FROBNICATE\r\n")
        reply = file.readline().decode("ascii").rstrip("\r\n")
        assert reply.startswith("a1 BAD")


# --- authentication --------------------------------------------------------


def test_login_ok_and_mailbox_isolation(auth_server, storage):
    storage.save_message("alice", MSG_ALICE_1)
    with imaplib.IMAP4(HOST, auth_server.port, timeout=5.0) as imap:
        typ, _ = imap.login("alice", "secret-alice")
        assert typ == "OK"
        typ, folders = imap.list()
        assert typ == "OK"
        assert any(b"INBOX" in line for line in folders)


def test_login_accepts_full_address(auth_server):
    with imaplib.IMAP4(HOST, auth_server.port, timeout=5.0) as imap:
        typ, _ = imap.login("alice@example.local", "secret-alice")
        assert typ == "OK"


def test_login_wrong_password_fails(auth_server):
    with imaplib.IMAP4(HOST, auth_server.port, timeout=5.0) as imap:
        with pytest.raises(imaplib.IMAP4.error):
            imap.login("alice", "wrong")


def test_login_unknown_user_fails(auth_server):
    with imaplib.IMAP4(HOST, auth_server.port, timeout=5.0) as imap:
        with pytest.raises(imaplib.IMAP4.error):
            imap.login("mallory", "whatever")


def test_login_open_mailbox_any_password(auth_server):
    with imaplib.IMAP4(HOST, auth_server.port, timeout=5.0) as imap:
        typ, _ = imap.login("bob", "anything")
        assert typ == "OK"


def test_authenticate_plain(auth_server):
    with imaplib.IMAP4(HOST, auth_server.port, timeout=5.0) as imap:
        typ, _ = imap.authenticate(
            "PLAIN",
            lambda _challenge: b"\x00alice\x00secret-alice",
        )
        assert typ == "OK"


def test_authenticate_plain_bad_password(auth_server):
    with imaplib.IMAP4(HOST, auth_server.port, timeout=5.0) as imap:
        with pytest.raises(imaplib.IMAP4.error):
            imap.authenticate(
                "PLAIN",
                lambda _challenge: b"\x00alice\x00nope",
            )


def test_open_server_accepts_any_password(open_server):
    with imaplib.IMAP4(HOST, open_server.port, timeout=5.0) as imap:
        typ, _ = imap.login("alice", "not-the-password")
        assert typ == "OK"


# --- state machine ---------------------------------------------------------


def test_select_and_fetch_before_login_are_rejected(auth_server):
    with socket.create_connection((HOST, auth_server.port), timeout=5.0) as sock:
        file = sock.makefile("rb")
        file.readline()  # greeting
        sock.sendall(b"a1 SELECT INBOX\r\n")
        reply = file.readline().decode("ascii").rstrip("\r\n")
        assert reply.startswith("a1 NO")
        sock.sendall(b"a2 FETCH 1 (FLAGS)\r\n")
        reply = file.readline().decode("ascii").rstrip("\r\n")
        assert reply.startswith("a2 NO")


def test_login_twice_is_no(auth_server):
    with socket.create_connection((HOST, auth_server.port), timeout=5.0) as sock:
        file = sock.makefile("rb")
        file.readline()
        assert _login_raw(sock, file, "alice", "secret-alice").startswith("a1 OK")
        sock.sendall(b"a2 LOGIN alice secret-alice\r\n")
        reply = file.readline().decode("ascii").rstrip("\r\n")
        assert reply.startswith("a2 NO")


# --- mailbox level commands -------------------------------------------------


def test_list_and_lsub_show_inbox_only(auth_server):
    with imaplib.IMAP4(HOST, auth_server.port, timeout=5.0) as imap:
        imap.login("alice", "secret-alice")
        typ, folders = imap.list()
        assert typ == "OK"
        assert folders == [b'(\\HasNoChildren) "/" "INBOX"']
        typ, lsub = imap.lsub()
        assert typ == "OK"
        assert any(b"INBOX" in line for line in lsub)


def test_create_delete_rename_are_rejected(auth_server):
    with imaplib.IMAP4(HOST, auth_server.port, timeout=5.0) as imap:
        imap.login("alice", "secret-alice")
        assert imap.create("Archive")[0] == "NO"
        assert imap.delete("Archive")[0] == "NO"
        assert imap.rename("Archive", "Other")[0] == "NO"


def test_status_inbox(auth_server, storage):
    uid = storage.save_message("alice", MSG_ALICE_1)
    with imaplib.IMAP4(HOST, auth_server.port, timeout=5.0) as imap:
        imap.login("alice", "secret-alice")
        typ, data = imap.status("INBOX", "(MESSAGES UNSEEN UIDNEXT UIDVALIDITY RECENT)")
        assert typ == "OK"
        text = data[0].decode("ascii")
        assert "MESSAGES 1" in text
        assert "UNSEEN 1" in text
        assert "RECENT 0" in text
        assert "UIDVALIDITY 1" in text
        assert f"UIDNEXT {uid + 1}" in text


def test_status_other_mailbox_is_no(auth_server):
    with imaplib.IMAP4(HOST, auth_server.port, timeout=5.0) as imap:
        imap.login("alice", "secret-alice")
        typ, data = imap.status("Archive", "(MESSAGES)")
        assert typ == "NO"


# --- SELECT / EXAMINE / FETCH ------------------------------------------------


def _select_inbox(storage, imap, expected: int = 2):
    """Login alice and SELECT INBOX; storage must hold ``expected`` messages."""
    imap.login("alice", "secret-alice")
    typ, data = imap.select("INBOX")
    assert typ == "OK"
    assert data[0] == str(expected).encode("ascii")


def test_select_inbox_reports_two_messages(auth_server, storage):
    storage.save_message("alice", MSG_ALICE_1)
    storage.save_message("alice", MSG_ALICE_2)
    with imaplib.IMAP4(HOST, auth_server.port, timeout=5.0) as imap:
        _select_inbox(storage, imap)


def test_select_unknown_mailbox_is_no(auth_server):
    with imaplib.IMAP4(HOST, auth_server.port, timeout=5.0) as imap:
        imap.login("alice", "secret-alice")
        typ, data = imap.select("Archive")
        assert typ == "NO"
        # a failed select leaves the session usable: INBOX still selects
        typ, data = imap.select("INBOX")
        assert typ == "OK"


def test_fetch_full_body_and_flags(auth_server, storage):
    storage.save_message("alice", MSG_ALICE_1)
    storage.save_message("alice", MSG_ALICE_2)
    with imaplib.IMAP4(HOST, auth_server.port, timeout=5.0) as imap:
        _select_inbox(storage, imap)
        typ, data = imap.fetch("1", "(UID FLAGS RFC822.SIZE BODY[])")
        assert typ == "OK"
        meta = data[0][0]
        assert b"FLAGS (" in meta
        assert b"UID " in meta
        assert b"RFC822.SIZE" in meta
        body = data[0][1]
        assert b"Subject: first" in body
        assert b"line two" in body


def test_fetch_header_section_and_envelope(auth_server, storage):
    storage.save_message("alice", MSG_ALICE_1)
    with imaplib.IMAP4(HOST, auth_server.port, timeout=5.0) as imap:
        _select_inbox(storage, imap, expected=1)
        typ, data = imap.fetch("1", "(BODY[HEADER.FIELDS (SUBJECT FROM)] ENVELOPE)")
        assert typ == "OK"
        header = data[0][1]
        assert b"Subject: first" in header
        assert b"line one" not in header  # body must not leak into BODY[HEADER...]
        assert b" ENVELOPE " in data[1]
        assert b"m1@example.com" in data[1]  # Message-ID from the envelope


def test_fetch_marks_seen_implicitly(auth_server, storage):
    storage.save_message("alice", MSG_ALICE_1)
    with imaplib.IMAP4(HOST, auth_server.port, timeout=5.0) as imap:
        _select_inbox(storage, imap, expected=1)
        typ, data = imap.fetch("1", "(BODY.PEEK[])")
        assert typ == "OK"
        assert b"\\Seen" not in data[0][0]  # PEEK never sets the flag
        typ, data = imap.fetch("1", "(FLAGS BODY[])")
        assert typ == "OK"
        assert b"\\Seen" in data[0][0]  # plain BODY[] sets it implicitly


def test_examine_is_read_only(auth_server, storage):
    storage.save_message("alice", MSG_ALICE_1)
    with imaplib.IMAP4(HOST, auth_server.port, timeout=5.0) as imap:
        typ, data = imap.login("alice", "secret-alice")
        assert typ == "OK"
        typ, data = imap.select("INBOX", readonly=True)
        assert typ == "OK"
        typ, data = imap.store("1", "+FLAGS", "(\\Seen)")
        assert typ == "NO"  # EXAMINE is read-only
        imap.fetch("1", "(BODY[])")  # must not set \\Seen in read-only mode
        typ, data = imap.fetch("1", "(FLAGS)")
        assert b"\\Seen" not in data[0]


def test_mailbox_isolation_between_users(auth_server, storage):
    storage.save_message("alice", MSG_ALICE_1)
    storage.save_message("bob", MSG_BOB)
    with imaplib.IMAP4(HOST, auth_server.port, timeout=5.0) as imap:
        imap.login("bob", "any")
        typ, data = imap.select("INBOX")
        assert data[0] == b"1"
        typ, data = imap.fetch("1", "(BODY[])")
        assert b"Bob only payload" in data[0][1]


# --- STORE / SEARCH / EXPUNGE / CLOSE / COPY ---------------------------------


def test_store_search_and_flags(auth_server, storage):
    storage.save_message("alice", MSG_ALICE_1)
    storage.save_message("alice", MSG_ALICE_2)
    with imaplib.IMAP4(HOST, auth_server.port, timeout=5.0) as imap:
        _select_inbox(storage, imap)
        typ, data = imap.search(None, "UNSEEN")
        assert typ == "OK" and data[0].split() == [b"1", b"2"]
        typ, _ = imap.store("1", "+FLAGS", "\\Seen \\Flagged")
        assert typ == "OK"
        typ, data = imap.search(None, "SEEN")
        assert data[0].split() == [b"1"]
        typ, data = imap.search(None, "UNSEEN")
        assert data[0].split() == [b"2"]
        typ, data = imap.search(None, "FLAGGED")
        assert data[0].split() == [b"1"]
        typ, _ = imap.store("1", "-FLAGS", "\\Flagged")
        typ, data = imap.search(None, "UNFLAGGED")
        assert data[0].split() == [b"1", b"2"]


def test_search_by_subject_and_text(auth_server, storage):
    storage.save_message("alice", MSG_ALICE_1)
    storage.save_message("alice", MSG_ALICE_2)
    with imaplib.IMAP4(HOST, auth_server.port, timeout=5.0) as imap:
        _select_inbox(storage, imap)
        typ, data = imap.search(None, "SUBJECT", "second")
        assert data[0].split() == [b"2"]
        typ, data = imap.search(None, "BODY", "payload")
        assert data[0].split() == [b"2"]
        typ, data = imap.search(None, "ALL")
        assert data[0].split() == [b"1", b"2"]


def test_expunge_deletes_flagged_messages(auth_server, storage):
    uid1 = storage.save_message("alice", MSG_ALICE_1)
    storage.save_message("alice", MSG_ALICE_2)
    with imaplib.IMAP4(HOST, auth_server.port, timeout=5.0) as imap:
        _select_inbox(storage, imap)
        imap.store("1", "+FLAGS", "\\Deleted")
        typ, data = imap.expunge()
        assert typ == "OK"
        typ, data = imap.search(None, "ALL")
        assert data[0].split() == [b"1"]  # former message 2 renumbered
        assert storage.get_message("alice", uid1) is None
        assert storage.get_message("alice", uid1 + 1) == MSG_ALICE_2


def test_close_commits_pending_deletes(auth_server, storage):
    uid1 = storage.save_message("alice", MSG_ALICE_1)
    storage.save_message("alice", MSG_ALICE_2)
    with imaplib.IMAP4(HOST, auth_server.port, timeout=5.0) as imap:
        imap.login("alice", "secret-alice")
        imap.select("INBOX")
        imap.store("1", "+FLAGS", "\\Deleted")
        imap.close()
        typ, data = imap.select("INBOX")
        assert data[0] == b"1"
        assert storage.get_message("alice", uid1) is None


def test_uid_commands(auth_server, storage):
    uid1 = storage.save_message("alice", MSG_ALICE_1)
    uid2 = storage.save_message("alice", MSG_ALICE_2)
    with imaplib.IMAP4(HOST, auth_server.port, timeout=5.0) as imap:
        _select_inbox(storage, imap)
        typ, data = imap.uid("SEARCH", "ALL")
        assert typ == "OK"
        assert data[0].split() == [str(uid1).encode(), str(uid2).encode()]
        typ, data = imap.uid("FETCH", str(uid1), "(UID FLAGS)")
        assert typ == "OK"
        assert f"UID {uid1}".encode() in data[0]
        typ, data = imap.uid("STORE", str(uid1), "+FLAGS (\\Deleted)")
        assert typ == "OK"
        assert b"\\Deleted" in data[0]
        # UID EXPUNGE deletes exactly the given UID (UIDPLUS)
        with socket.create_connection((HOST, auth_server.port), timeout=5.0) as sock:
            file = sock.makefile("rb")
            file.readline()
            sock.sendall(
                f"a1 LOGIN alice secret-alice\r\n"
                f"a2 SELECT INBOX\r\n"
                f"a3 UID EXPUNGE {uid1}\r\n".encode("ascii")
            )
            replies = []
            while True:
                line = file.readline().decode("ascii").rstrip("\r\n")
                replies.append(line)
                if line.startswith("a3 "):
                    break
            assert replies[-1].startswith("a3 OK")
        assert storage.get_message("alice", uid1) is None
        assert storage.get_message("alice", uid2) == MSG_ALICE_2


def test_copy_to_inbox_duplicates_message(auth_server, storage):
    storage.save_message("alice", MSG_ALICE_1)
    with imaplib.IMAP4(HOST, auth_server.port, timeout=5.0) as imap:
        imap.login("alice", "secret-alice")
        imap.select("INBOX")
        typ, data = imap.copy("1", "INBOX")
        assert typ == "OK"
        typ, data = imap.select("INBOX")
        assert data[0] == b"2"
        typ, data = imap.fetch("2", "(BODY[])")
        assert b"line two" in data[0][1]


def test_copy_unknown_mailbox_is_no(auth_server, storage):
    storage.save_message("alice", MSG_ALICE_1)
    with imaplib.IMAP4(HOST, auth_server.port, timeout=5.0) as imap:
        imap.login("alice", "secret-alice")
        imap.select("INBOX")
        typ, data = imap.copy("1", "Archive")
        assert typ == "NO"


# --- APPEND ------------------------------------------------------------------


def test_append_stores_new_message(auth_server, storage):
    message = (
        b"From: appender@example.com\r\n"
        b"To: alice@example.local\r\n"
        b"Subject: appended\r\n"
        b"\r\n"
        b"appended body\r\n"
    )
    with imaplib.IMAP4(HOST, auth_server.port, timeout=5.0) as imap:
        imap.login("alice", "secret-alice")
        typ, data = imap.append("INBOX", "(\\Seen)", None, message)
        assert typ == "OK"
        entries = storage.list_messages("alice")
        assert len(entries) == 1
        uid = entries[0][0]
        assert storage.get_message("alice", uid) == message
        # flags from APPEND are persisted too
        imap.select("INBOX")
        typ, data = imap.fetch("1", "(FLAGS)")
        assert typ == "OK"
        assert b"\\Seen" in data[0]


def test_append_other_mailbox_is_no(auth_server):
    with imaplib.IMAP4(HOST, auth_server.port, timeout=5.0) as imap:
        imap.login("alice", "secret-alice")
        typ, data = imap.append("Archive", None, None, b"Subject: x\r\n\r\nbody\r\n")
        assert typ == "NO"


# --- full client scenario ----------------------------------------------------


def test_thunderbird_style_roundtrip(auth_server, storage):
    """A realistic client session: login, select, read unread, flag, quit."""
    storage.save_message("alice", MSG_ALICE_1)
    storage.save_message("alice", MSG_ALICE_2)
    with imaplib.IMAP4(HOST, auth_server.port, timeout=5.0) as imap:
        imap.login("alice@example.local", "secret-alice")
        imap.select("INBOX")
        typ, data = imap.search(None, "UNSEEN")
        unread = data[0].split()
        assert len(unread) == 2
        typ, data = imap.fetch("1", "(BODY.PEEK[HEADER.FIELDS (SUBJECT)])")
        assert b"Subject: first" in data[0][1]
        imap.store("1", "+FLAGS", "\\Seen")
        typ, data = imap.search(None, "UNSEEN")
        assert data[0].split() == [b"2"]
        imap.logout()
