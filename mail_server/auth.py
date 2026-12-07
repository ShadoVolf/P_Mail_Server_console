"""Session tokens for web console authorization.

A token is a signed payload "username|role|expiry|hmac-sha256" so the server
stays stateless: no session storage is needed and tokens survive restarts as
long as the signing secret (admin password + database url) does not change.
"""

from __future__ import annotations

import hashlib
import hmac
import time

TOKEN_TTL_SECONDS = 12 * 3600


def make_session_token(username: str, role: str, secret: str, ttl: int = TOKEN_TTL_SECONDS) -> str:
    # Negative ttl produces an already-expired token (used by tests); the
    # expiry check happens in verify_session_token, not here.
    expires = int(time.time()) + int(ttl)
    payload = f"{username}|{role}|{expires}"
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
    payload = f"{username}|{role}|{expires}"
    expected = hmac.new(secret.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(signature, expected):
        return None
    if int(expires) < int(time.time()):
        return None
    return {"username": username, "role": role}
