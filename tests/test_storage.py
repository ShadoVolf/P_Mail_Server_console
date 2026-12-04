"""Tests for mail_server.storage (step 3).

The first seven test groups follow the test checklist of step 3 in
PLAN.md; the tests after them cover extra edge cases of the same API.
"""

import pytest

from mail_server.storage import MailStorage, StorageError


@pytest.fixture()
def storage(tmp_path):
    """A storage rooted in a temporary directory."""
    return MailStorage(tmp_path / "mail_storage")


def test_save_and_read_back(storage):
    """A saved message must be readable back byte for byte."""
    data = (
        b"From: alice@example.local\r\n"
        b"To: bob@example.local\r\n"
        b"Subject: hi\r\n"
        b"\r\n"
        b"Hello Bob\r\n"
    )
    uid = storage.save_message("bob", data)
    assert storage.get_message("bob", uid) == data


def test_list_messages_sizes_and_order(storage):
    """list_messages returns (uid, size) pairs sorted by uid."""
    first = storage.save_message("bob", b"first message")
    second = storage.save_message("bob", b"second message, longer")
    third = storage.save_message("bob", b"third")
    listing = storage.list_messages("bob")
    assert listing == [
        (first, len(b"first message")),
        (second, len(b"second message, longer")),
        (third, len(b"third")),
    ]
    uids = [uid for uid, _ in listing]
    assert uids == sorted(uids)


def test_get_message_missing_uid(storage):
    """A missing uid must give None, not an exception."""
    storage.save_message("bob", b"data")
    assert storage.get_message("bob", 123456789) is None
    assert storage.get_message("bob", "123456789") is None


def test_mailbox_dir_created_automatically(storage):
    """A mailbox directory appears on first use."""
    assert not (storage.root / "carol").exists()
    storage.save_message("carol", b"hello")
    assert (storage.root / "carol").is_dir()


def test_delete_messages_removes_only_given(storage):
    """delete_messages removes exactly the requested uids."""
    keep = storage.save_message("bob", b"keep me")
    drop1 = storage.save_message("bob", b"drop me one")
    drop2 = storage.save_message("bob", b"drop me two")
    deleted = storage.delete_messages("bob", [drop1, drop2])
    assert deleted == sorted([drop1, drop2])
    assert storage.get_message("bob", keep) == b"keep me"
    assert storage.get_message("bob", drop1) is None
    assert storage.get_message("bob", drop2) is None
    assert [uid for uid, _ in storage.list_messages("bob")] == [keep]


def test_delete_messages_skips_unknown_uids(storage):
    """Unknown uids in delete_messages are skipped without an error."""
    uid = storage.save_message("bob", b"message")
    deleted = storage.delete_messages("bob", [uid, 987654321])
    assert deleted == [uid]
    assert storage.list_messages("bob") == []


def test_path_traversal_login_rejected(storage):
    """Logins that could escape the root must be rejected."""
    for bad in ("../etc", "a/b", "..", ".", "a b", "", "a\\b"):
        with pytest.raises(StorageError):
            storage.mailbox_dir(bad)


def test_mailboxes_isolated(storage):
    """A message saved to alice must not be visible to bob."""
    data = b"From: bob@example.local\r\n\r\nprivate\r\n"
    storage.save_message("alice", data)
    assert storage.list_messages("alice") != []
    assert storage.list_messages("bob") == []
    alice_uid = storage.list_messages("alice")[0][0]
    assert storage.get_message("alice", alice_uid) == data
    assert storage.get_message("bob", alice_uid) is None


def test_uids_never_reused(storage):
    """Two saves must never produce the same uid."""
    first = storage.save_message("bob", b"one")
    second = storage.save_message("bob", b"two")
    third = storage.save_message("alice", b"three")
    uids = [first, second, third]
    assert len(set(uids)) == len(uids)
    assert second > first  # monotonically increasing


def test_root_created_automatically(tmp_path):
    """The storage root is created by the constructor when missing."""
    root = tmp_path / "deep" / "nested" / "mail_storage"
    assert not root.exists()
    storage = MailStorage(root)
    assert root.is_dir()
    storage.save_message("bob", b"data")
    assert storage.list_messages("bob") != []


def test_invalid_uid_rejected(storage):
    """A uid that is not a plain integer must be rejected."""
    storage.save_message("bob", b"data")
    with pytest.raises(StorageError):
        storage.get_message("bob", "../../etc/passwd")
    with pytest.raises(StorageError):
        storage.get_message("bob", "1.5")
    with pytest.raises(StorageError):
        storage.delete_messages("bob", ["../x"])


def test_saved_file_layout(storage):
    """A message lives in <root>/<login>/<uid>.eml."""
    uid = storage.save_message("bob", b"payload")
    path = storage.root / "bob" / f"{uid}.eml"
    assert path.is_file()
    assert path.read_bytes() == b"payload"
    listing = storage.list_messages("bob")
    assert listing == [(uid, len(b"payload"))]
