"""Tests for mail_server.pop3_server (step 5).

Covers every scenario from the step 5 checklist in PLAN.md using both
``poplib.POP3`` and raw TCP sockets, plus RFC 1939 edge cases:
byte-stuffing of lines starting with '.', CAPA/NOOP/unknown commands,
session states, disconnect without QUIT, and ASCII-only console logs
without password leaks.
"""

from __future__ import annotations

import poplib
import socket

import pytest

from mail_server.config import build_config
from mail_server.pop3_server import POP3Server
from mail_server.storage import MailStorage

HOST = "127.0.0.1"

MSG_ALICE_1 = (
    b"From: sender@example.com\r\n"
    b"To: alice@example.local\r\n"
    b"Subject: first\r\n"
    b"\r\n"
    b"line one\r\n"
    b"line two\r\n"
    b"line three\r\n"
    b"line four\r\n"
)

MSG_ALICE_2 = (
    b"From: other@example.com\r\n"
    b"To: alice@example.local\r\n"
    b"Subject: dot stuffing\r\n"
    b"\r\n"
    b".leading dot\r\n"
    b".\r\n"
    b"..double dot\r\n"
    b"normal end\r\n"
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


def _config(pop3_auth_required: bool, port: int):
    """Config with alice (password) and bob (open) on a free port."""
    return build_config(
        {
            "settings": {
                "smtp_host": HOST,
                "pop3_host": HOST,
                "pop3_port": port,
                "smtp_auth_required": True,
                "pop3_auth_required": pop3_auth_required,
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
    """POP3 server with pop3_auth_required=true."""
    server = POP3Server(_config(True, _free_port()), storage)
    server.start()
    yield server
    server.stop()


@pytest.fixture()
def open_server(storage):
    """POP3 server with pop3_auth_required=false."""
    server = POP3Server(_config(False, _free_port()), storage)
    server.start()
    yield server
    server.stop()


def _raw_exchange(host: str, port: int, commands: list[str]) -> list[str]:
    """Connect via raw socket, read greeting, send commands, read single-line replies."""
    replies: list[str] = []
    with socket.create_connection((host, port), timeout=5.0) as sock:
        reader = sock.makefile("rb")
        replies.append(reader.readline().decode("ascii").rstrip("\r\n"))
        for cmd in commands:
            sock.sendall((cmd + "\r\n").encode("ascii"))
            replies.append(reader.readline().decode("ascii").rstrip("\r\n"))
    return replies


# --- authorization -------------------------------------------------------


def test_unknown_user_rejected(auth_server):
    """USER for a non-existent mailbox must return -ERR."""
    pop = poplib.POP3(auth_server.host, auth_server.port)
    try:
        with pytest.raises(poplib.error_proto) as excinfo:
            pop.user("carol")
        assert "-ERR" in str(excinfo.value)
    finally:
        pop.close()


def test_wrong_password_rejected_when_auth_required(auth_server):
    """Wrong password with pop3_auth_required=true must return -ERR."""
    pop = poplib.POP3(auth_server.host, auth_server.port)
    try:
        pop.user("alice")
        with pytest.raises(poplib.error_proto) as excinfo:
            pop.pass_("wrong-password")
        assert "-ERR" in str(excinfo.value)
    finally:
        pop.close()


def test_valid_password_allows_stat(auth_server, storage):
    """Valid password logs in and allows STAT."""
    storage.save_message("alice", MSG_ALICE_1)
    pop = poplib.POP3(auth_server.host, auth_server.port)
    try:
        pop.user("alice")
        pop.pass_("secret-alice")
        count, total_size = pop.stat()
        assert count == 1
        assert total_size == len(MSG_ALICE_1)
    finally:
        pop.quit()


def test_open_server_accepts_any_password(open_server, storage):
    """With pop3_auth_required=false any password works for existing mailbox."""
    storage.save_message("alice", MSG_ALICE_1)
    pop = poplib.POP3(open_server.host, open_server.port)
    try:
        pop.user("alice")
        pop.pass_("not-the-real-password")
        assert pop.stat() == (1, len(MSG_ALICE_1))
    finally:
        pop.quit()


def test_open_mailbox_accepts_any_password_when_auth_required(
    auth_server, storage
):
    """An open mailbox (empty password) accepts any password even in auth mode."""
    storage.save_message("bob", MSG_BOB)
    pop = poplib.POP3(auth_server.host, auth_server.port)
    try:
        pop.user("bob")
        pop.pass_("arbitrary-password")
        assert pop.stat() == (1, len(MSG_BOB))
    finally:
        pop.quit()


# --- STAT, LIST, UIDL, RETR, TOP -----------------------------------------


def test_stat_counts_and_sizes(auth_server, storage):
    """STAT returns exact message count and byte total."""
    storage.save_message("alice", MSG_ALICE_1)
    storage.save_message("alice", MSG_ALICE_2)
    pop = poplib.POP3(auth_server.host, auth_server.port)
    try:
        pop.user("alice")
        pop.pass_("secret-alice")
        count, total_size = pop.stat()
        assert count == 2
        assert total_size == len(MSG_ALICE_1) + len(MSG_ALICE_2)
    finally:
        pop.quit()


def test_list_all_and_single(auth_server, storage):
    """LIST returns all messages; LIST n returns size for message n."""
    storage.save_message("alice", MSG_ALICE_1)
    storage.save_message("alice", MSG_ALICE_2)
    pop = poplib.POP3(auth_server.host, auth_server.port)
    try:
        pop.user("alice")
        pop.pass_("secret-alice")
        _resp, listing, _octets = pop.list()
        assert listing == [
            f"1 {len(MSG_ALICE_1)}".encode("ascii"),
            f"2 {len(MSG_ALICE_2)}".encode("ascii"),
        ]
        single = pop.list(2)
        assert single == f"+OK 2 {len(MSG_ALICE_2)}".encode("ascii")
    finally:
        pop.quit()


def test_list_out_of_range_returns_err(auth_server, storage):
    """LIST n for a non-existent index must return -ERR."""
    storage.save_message("alice", MSG_ALICE_1)
    pop = poplib.POP3(auth_server.host, auth_server.port)
    try:
        pop.user("alice")
        pop.pass_("secret-alice")
        with pytest.raises(poplib.error_proto) as excinfo:
            pop.list(99)
        assert "-ERR" in str(excinfo.value)
    finally:
        pop.quit()


def test_uidl_matches_storage_uids(auth_server, storage):
    """UIDL lists storage UIDs in ascending order."""
    uid1 = storage.save_message("alice", MSG_ALICE_1)
    uid2 = storage.save_message("alice", MSG_ALICE_2)
    pop = poplib.POP3(auth_server.host, auth_server.port)
    try:
        pop.user("alice")
        pop.pass_("secret-alice")
        _resp, listing, _octets = pop.uidl()
        assert listing == [
            f"1 {uid1}".encode("ascii"),
            f"2 {uid2}".encode("ascii"),
        ]
        assert pop.uidl(1) == f"+OK 1 {uid1}".encode("ascii")
    finally:
        pop.quit()


def test_retr_exact_content_and_byte_stuffing(auth_server, storage):
    """RETR returns the stored message and unstuffs dot-prefixed lines cleanly."""
    storage.save_message("alice", MSG_ALICE_1)
    storage.save_message("alice", MSG_ALICE_2)
    pop = poplib.POP3(auth_server.host, auth_server.port)
    try:
        pop.user("alice")
        pop.pass_("secret-alice")
        _resp1, lines1, _ = pop.retr(1)
        assert b"\r\n".join(lines1) + b"\r\n" == MSG_ALICE_1
        _resp2, lines2, _ = pop.retr(2)
        assert b"\r\n".join(lines2) + b"\r\n" == MSG_ALICE_2
    finally:
        pop.quit()


def test_top_headers_only_and_k_body_lines(auth_server, storage):
    """TOP n 0 returns headers only; TOP n k returns headers + k body lines."""
    storage.save_message("alice", MSG_ALICE_1)
    pop = poplib.POP3(auth_server.host, auth_server.port)
    try:
        pop.user("alice")
        pop.pass_("secret-alice")
        _resp0, lines0, _ = pop.top(1, 0)
        assert lines0 == [
            b"From: sender@example.com",
            b"To: alice@example.local",
            b"Subject: first",
            b"",
        ]
        _resp2, lines2, _ = pop.top(1, 2)
        assert lines2 == [
            b"From: sender@example.com",
            b"To: alice@example.local",
            b"Subject: first",
            b"",
            b"line one",
            b"line two",
        ]
    finally:
        pop.quit()


# --- DELE, RSET, QUIT, isolation -----------------------------------------


def test_dele_and_quit_removes_from_storage(auth_server, storage):
    """DELE followed by QUIT permanently removes the message from storage."""
    uid1 = storage.save_message("alice", MSG_ALICE_1)
    uid2 = storage.save_message("alice", MSG_ALICE_2)
    pop = poplib.POP3(auth_server.host, auth_server.port)
    try:
        pop.user("alice")
        pop.pass_("secret-alice")
        pop.dele(1)
        # Before QUIT, file is still in storage; STAT hides deleted message.
        assert storage.get_message("alice", uid1) == MSG_ALICE_1
        assert pop.stat() == (1, len(MSG_ALICE_2))
        pop.quit()
    except Exception:
        pop.close()
        raise

    assert storage.get_message("alice", uid1) is None
    assert storage.get_message("alice", uid2) == MSG_ALICE_2


def test_dele_rset_quit_keeps_message(auth_server, storage):
    """RSET unmarks deletions so QUIT keeps all messages intact."""
    uid1 = storage.save_message("alice", MSG_ALICE_1)
    pop = poplib.POP3(auth_server.host, auth_server.port)
    try:
        pop.user("alice")
        pop.pass_("secret-alice")
        pop.dele(1)
        assert pop.stat() == (0, 0)
        pop.rset()
        assert pop.stat() == (1, len(MSG_ALICE_1))
        pop.quit()
    except Exception:
        pop.close()
        raise

    assert storage.get_message("alice", uid1) == MSG_ALICE_1


def test_mailboxes_independent(auth_server, storage):
    """alice and bob only see messages in their own mailboxes."""
    storage.save_message("alice", MSG_ALICE_1)
    storage.save_message("bob", MSG_BOB)

    pop_alice = poplib.POP3(auth_server.host, auth_server.port)
    try:
        pop_alice.user("alice")
        pop_alice.pass_("secret-alice")
        assert pop_alice.stat() == (1, len(MSG_ALICE_1))
        _, lines, _ = pop_alice.retr(1)
        assert b"\r\n".join(lines) + b"\r\n" == MSG_ALICE_1
    finally:
        pop_alice.quit()

    pop_bob = poplib.POP3(auth_server.host, auth_server.port)
    try:
        pop_bob.user("bob")
        pop_bob.pass_("anything")
        assert pop_bob.stat() == (1, len(MSG_BOB))
        _, lines, _ = pop_bob.retr(1)
        assert b"\r\n".join(lines) + b"\r\n" == MSG_BOB
    finally:
        pop_bob.quit()


# --- raw socket, CAPA, NOOP, disconnect, console -------------------------


def test_capa_noop_and_unknown_command_via_raw_socket(auth_server, storage):
    """CAPA lists USER/TOP/UIDL, NOOP returns +OK, unknown commands return -ERR."""
    storage.save_message("alice", MSG_ALICE_1)
    pop = poplib.POP3(auth_server.host, auth_server.port)
    try:
        caps = pop.capa()
        assert "USER" in caps
        assert "TOP" in caps
        assert "UIDL" in caps
    finally:
        pop.quit()

    replies = _raw_exchange(
        auth_server.host,
        auth_server.port,
        [
            "STAT",
            "USER alice",
            "PASS secret-alice",
            "NOOP",
            "FOOBAR",
            "QUIT",
        ],
    )
    assert replies[0].startswith("+OK")
    assert replies[1].startswith("-ERR")  # STAT in AUTHORIZATION
    assert replies[2].startswith("+OK")   # USER
    assert replies[3].startswith("+OK")   # PASS
    assert replies[4].startswith("+OK")   # NOOP
    assert replies[5].startswith("-ERR")  # FOOBAR
    assert replies[6].startswith("+OK")   # QUIT


def test_disconnect_without_quit_does_not_delete(auth_server, storage):
    """Dropping the socket after DELE without QUIT must not delete messages."""
    uid = storage.save_message("alice", MSG_ALICE_1)
    _raw_exchange(
        auth_server.host,
        auth_server.port,
        ["USER alice", "PASS secret-alice", "DELE 1"],
    )
    assert storage.get_message("alice", uid) == MSG_ALICE_1


def test_console_output_ascii_and_redacts_password(storage, capsys):
    """All POP3 console output is ASCII-only and never leaks passwords."""
    storage.save_message("alice", MSG_ALICE_1)
    server = POP3Server(_config(True, _free_port()), storage)
    server.start()
    try:
        pop = poplib.POP3(server.host, server.port)
        try:
            pop.user("alice")
            pop.pass_("secret-alice")
            pop.stat()
            pop.quit()
        except Exception:
            pop.close()
            raise
    finally:
        server.stop()

    out = capsys.readouterr().out
    lines = out.splitlines()
    assert lines
    assert all(line.isascii() for line in lines)
    assert "secret-alice" not in out
    assert any("POP3 listening on" in line for line in lines)
    assert any("POP3 cmd" in line and "STAT" in line for line in lines)
    assert any("POP3 stopped" in line for line in lines)

# --- malformed / wildcard bind hosts -------------------------------------


def test_malformed_host_typo_binds_all_interfaces(storage, capsys):
    """The typo "0.0.0." must not crash getaddrinfo (errno 11001/Windows).

    It is normalized to the wildcard with a warning; the server then
    starts, serves POP3 over the loopback and reports 0.0.0.0.
    """
    config = _config(True, _free_port())
    config = build_config(
        {
            "settings": {
                "smtp_host": HOST,
                "pop3_host": "0.0.0.",
                "pop3_port": config.settings.pop3_port,
                "smtp_auth_required": True,
                "pop3_auth_required": True,
                "storage_root": "mail_storage",
            },
            "mailboxes": [
                {"login": "alice", "password": "secret-alice", "domain": "example.local"},
            ],
        }
    )
    server = POP3Server(config, storage)
    server.start()
    try:
        pop = poplib.POP3("127.0.0.1", server.port)
        try:
            pop.user("alice")
            pop.pass_("secret-alice")
            count, _octets = pop.stat()
            assert count == 0
            pop.quit()
        except Exception:
            pop.close()
            raise
        assert server.bound_host == "0.0.0.0"
    finally:
        server.stop()
    out = capsys.readouterr().out.splitlines()
    assert any("malformed IPv4" in line for line in out)
    assert any("POP3 listening on 0.0.0.0:" in line for line in out)


# --- wrong-protocol hints and address logins (IMAP client support) --------


def test_imap_probe_on_pop3_port_gets_hint(auth_server):
    """An IMAP-tagged probe like ``68 capability`` on the POP3 port gets
    an error that names the real problem instead of a generic state error.

    This is the exact pattern a mail client left in the production log:
    it pointed its IMAP settings at the POP3 port, received the POP3
    greeting and sent "68 capability" into the session.
    """
    replies = _raw_exchange(auth_server.host, auth_server.port, ["68 capability"])
    assert replies[0].startswith("+OK POP3 server ready")
    assert replies[1].startswith("-ERR command 68 not valid")
    assert "speaks POP3" in replies[1]
    assert "imap_port" in replies[1]


def test_smtp_word_on_pop3_port_gets_no_hint(auth_server):
    """A POP3 command in the wrong state must keep the plain error text."""
    replies = _raw_exchange(auth_server.host, auth_server.port, ["RETR 1"])
    assert replies[1] == "-ERR command RETR not valid in AUTHORIZATION state"


def test_user_accepts_full_address(auth_server, storage):
    """USER login@domain logs in the local part of the address."""
    storage.save_message("alice", MSG_ALICE_1)
    replies = _raw_exchange(
        auth_server.host,
        auth_server.port,
        ["USER alice@example.local", "PASS secret-alice", "STAT"],
    )
    assert replies[1] == "+OK user alice accepted"
    assert replies[2].startswith("+OK logged in")
    assert replies[3] == f"+OK 1 {len(MSG_ALICE_1)}"
