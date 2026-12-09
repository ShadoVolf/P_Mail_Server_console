from __future__ import annotations

from mail_server.auth import make_session_token, verify_session_token


def test_session_token_ascii_safe_for_cyrillic():
    """Cyrillic user/role names must yield an ASCII-only token.

    The browser sends the token in the X-Admin-Token HTTP header, whose values
    are restricted to ISO-8859-1; a raw Cyrillic payload (e.g. the DB role
    "Администратор") makes fetch fail with
    'String contains non ISO-8859-1 code point' before the request is sent.
    """
    token = make_session_token("Иванов", "Администратор", "secret-1", ttl=3600)
    token.encode("iso-8859-1")  # raises UnicodeEncodeError if not latin-1 safe
    payload_parts = token.split("|")
    assert len(payload_parts) == 4
    assert payload_parts[2].isdigit()
    # user and role round-trip through the encoding
    assert verify_session_token(token, "secret-1") == {
        "username": "Иванов",
        "role": "Администратор",
    }
    assert verify_session_token(token, "secret-2") is None


def test_session_token_ascii_names_unchanged():
    """Plain ASCII names keep the token format (backward compatible)."""
    token = make_session_token("admin", "local-admin", "secret-1", ttl=3600)
    username, role, expires, _signature = token.split("|")
    assert (username, role) == ("admin", "local-admin")
    assert expires.isdigit()
    assert verify_session_token(token, "secret-1") == {
        "username": "admin",
        "role": "local-admin",
    }
