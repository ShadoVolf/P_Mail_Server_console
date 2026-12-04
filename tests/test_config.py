"""Tests for mail_server.config (step 2).

The first ten test groups follow the test checklist of step 2 in
PLAN.md; the tests after them are extra structure and type checks.
"""

import json

import pytest

from mail_server.config import (
    Config,
    ConfigError,
    Mailbox,
    ServerSettings,
    build_config,
    load_config,
)


def make_data():
    """Return a complete valid configuration as a plain dict."""
    return {
        "settings": {
            "smtp_host": "127.0.0.1",
            "smtp_port": 8025,
            "pop3_host": "127.0.0.1",
            "pop3_port": 8110,
            "smtp_auth_required": True,
            "pop3_auth_required": True,
            "storage_root": "mail_storage",
        },
        "mailboxes": [
            {"login": "alice", "password": "secret-alice", "domain": "example.local"},
            {"login": "bob", "password": "", "domain": "example.local"},
        ],
    }


def write_config(tmp_path, data, name="config.json"):
    """Write data as JSON into tmp_path and return the path string."""
    path = tmp_path / name
    path.write_text(json.dumps(data, ensure_ascii=True, indent=2), encoding="utf-8")
    return str(path)


def test_full_valid_config_loads(tmp_path):
    # 1. A complete correct configuration loads from a file.
    config = load_config(write_config(tmp_path, make_data()))
    assert isinstance(config, Config)
    assert config.settings == ServerSettings(
        smtp_host="127.0.0.1",
        smtp_port=8025,
        pop3_host="127.0.0.1",
        pop3_port=8110,
        smtp_auth_required=True,
        pop3_auth_required=True,
        storage_root="mail_storage",
    )
    assert len(config.mailboxes) == 2
    alice = config.mailbox("alice")
    assert alice.address == "alice@example.local"
    assert alice.password == "secret-alice"
    assert alice.open is False


def test_defaults_for_minimal_config():
    # 2. Only mailboxes given: all settings fall back to defaults.
    data = {"mailboxes": [{"login": "Alice", "password": "pw"}]}
    config = build_config(data)
    assert config.settings == ServerSettings()
    assert config.settings.smtp_host == "127.0.0.1"
    assert config.settings.smtp_port == 8025
    assert config.settings.pop3_host == "127.0.0.1"
    assert config.settings.pop3_port == 8110
    assert config.settings.smtp_auth_required is True
    assert config.settings.pop3_auth_required is True
    assert config.settings.storage_root == "mail_storage"
    # A missing domain falls back to the default "local".
    assert config.mailbox("alice").domain == "local"


def test_missing_file_error(tmp_path):
    # 3. The config file does not exist.
    missing = tmp_path / "no-such-file.json"
    with pytest.raises(ConfigError) as excinfo:
        load_config(str(missing))
    assert "not found" in str(excinfo.value)


def test_broken_json_error(tmp_path):
    # 4. The config file is not valid JSON.
    path = tmp_path / "broken.json"
    path.write_text("{ this is not json", encoding="utf-8")
    with pytest.raises(ConfigError) as excinfo:
        load_config(str(path))
    assert "invalid JSON" in str(excinfo.value)


def test_duplicate_login_case_insensitive():
    # 5. The same login twice in different case is an error.
    data = {
        "mailboxes": [
            {"login": "Alice", "password": "a"},
            {"login": "ALICE", "password": "b"},
        ]
    }
    with pytest.raises(ConfigError) as excinfo:
        build_config(data)
    assert "duplicate" in str(excinfo.value)


@pytest.mark.parametrize("login", ["", "a/b", "..", "a b", "."])
def test_invalid_login_error(login):
    # 6. Empty login or login with forbidden characters.
    data = {"mailboxes": [{"login": login, "password": ""}]}
    with pytest.raises(ConfigError):
        build_config(data)


@pytest.mark.parametrize(
    "field, value",
    [
        ("smtp_port", 0),
        ("smtp_port", 65536),
        ("smtp_port", "8025"),
        ("smtp_port", 8025.5),
        ("smtp_port", True),
        ("pop3_port", 0),
        ("pop3_port", 65536),
        ("pop3_port", None),
    ],
)
def test_invalid_port_error(field, value):
    # 7. Port 0, port above 65535, port that is not an integer.
    data = make_data()
    data["settings"][field] = value
    with pytest.raises(ConfigError) as excinfo:
        build_config(data)
    assert field in str(excinfo.value)


@pytest.mark.parametrize("field", ["smtp_auth_required", "pop3_auth_required"])
@pytest.mark.parametrize("value", ["true", 1, None])
def test_auth_flag_must_be_bool(field, value):
    # 8. Auth flags must be true or false.
    data = make_data()
    data["settings"][field] = value
    with pytest.raises(ConfigError):
        build_config(data)


def test_login_lowercased_and_lookup_case_insensitive():
    # 9. Login is stored lowercased; mailbox("ALICE") finds it.
    data = {"mailboxes": [{"login": "Alice", "password": "pw", "domain": "d.local"}]}
    config = build_config(data)
    assert config.mailboxes[0].login == "alice"
    assert config.mailbox("ALICE") is config.mailboxes[0]
    assert config.mailbox("Alice") is config.mailboxes[0]
    assert config.mailbox("carol") is None


def test_empty_password_means_open_mailbox():
    # 10. Empty password -> Mailbox.open is True.
    data = {
        "mailboxes": [
            {"login": "open", "password": ""},
            {"login": "closed", "password": "pw"},
        ]
    }
    config = build_config(data)
    assert config.mailbox("open").open is True
    assert config.mailbox("closed").open is False
    assert Mailbox("x", "", "local").open is True


# --- Extra structure and type checks beyond the plan checklist ---


def test_root_must_be_object():
    with pytest.raises(ConfigError):
        build_config([{"login": "alice"}])


def test_settings_must_be_object():
    data = {"settings": [], "mailboxes": []}
    with pytest.raises(ConfigError):
        build_config(data)


def test_mailboxes_must_be_array():
    with pytest.raises(ConfigError):
        build_config({"mailboxes": {"login": "alice"}})


def test_mailboxes_key_required():
    with pytest.raises(ConfigError) as excinfo:
        build_config({})
    assert "mailboxes" in str(excinfo.value)


def test_mailbox_entry_must_be_object():
    with pytest.raises(ConfigError):
        build_config({"mailboxes": ["alice"]})


@pytest.mark.parametrize("field", ["smtp_host", "pop3_host", "storage_root"])
def test_string_settings_must_be_strings(field):
    data = make_data()
    data["settings"][field] = 123
    with pytest.raises(ConfigError):
        build_config(data)


def test_password_must_be_string():
    data = {"mailboxes": [{"login": "alice", "password": 123}]}
    with pytest.raises(ConfigError):
        build_config(data)


def test_boundary_ports_accepted():
    data = make_data()
    data["settings"]["smtp_port"] = 1
    data["settings"]["pop3_port"] = 65535
    config = build_config(data)
    assert config.settings.smtp_port == 1
    assert config.settings.pop3_port == 65535
