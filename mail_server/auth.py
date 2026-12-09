"""Session tokens for web console authorization.

A token is a signed payload "username|role|expiry|hmac-sha256" so the server
stays stateless: no session storage is needed and tokens survive restarts as
long as the signing secret (admin password + database url) does not change.

Username and role are percent-encoded so the payload is always ASCII: browsers
refuse to send header values with non ISO-8859-1 code points (e.g. Cyrillic
user or role names from the users DB like "Администратор") and the whole fetch
fails with 'String contains non ISO-8859-1 code point'.
"""

from __future__ import annotations

import hashlib
import hmac
import time
from urllib.parse import quote, unquote

TOKEN_TTL_SECONDS = 12 * 3600


def make_session_token(username: str, role: str, secret: str, ttl: int = TOKEN_TTL_SECONDS) -> str:
    # Negative ttl produces an already-expired token (used by tests); the
    # expiry check happens in verify_session_token, not here.
    expires = int(time.time()) + int(ttl)
    # Percent-encode user and role so the token stays ASCII and is safe to
    # send in an HTTP header (X-Admin-Token). quote(safe="") also encodes
    # "|" as %7C, so splitting the payload on "|" stays unambiguous.
    payload = f"{quote(str(username), safe='')}|{quote(str(role), safe='')}|{expires}"
    signature = hmac.new(secret.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{payload}|{signature}"


def verify_session_token(token: str | None, secret: str) -> dict | None:
    if not token or not secret:
        return None
    parts = token.split("|")
    if len(parts) != 4:
        return None
    username, role, expires, signature = parts
    if not username or not role or not expires.isdigit():
        return None
    # The signature is computed over the stored (encoded) payload.
    payload = f"{username}|{role}|{expires}"
    expected = hmac.new(secret.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(signature, expected):
        return None
    if int(expires) < int(time.time()):
        return None
    # Decode back to the real user/role names. unquote() is a no-op for plain
    # ASCII names, so tokens issued before this encoding keep working.
    return {"username": unquote(username), "role": unquote(role)}
