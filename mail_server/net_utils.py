"""Bind host helpers shared by SMTP, POP3 and the web console.

The mail servers listen on the configured hosts, and the same values are
used as connection targets for the health checks. Hosts that merely LOOK
like addresses (``0.0.0.`` is a frequent typo of ``0.0.0.0``) or the
wildcards must not reach getaddrinfo unchecked: a malformed name fails
there with ``[Errno 11001] getaddrinfo failed`` (WSAHOST_NOT_FOUND on
Windows) even though the intent - "bind to all interfaces" - is perfectly
reasonable.
"""

from __future__ import annotations

import ipaddress
import re

WILDCARD_IPV4 = "0.0.0.0"

# Strings of digits and dots only, for example "0.0.0." or "192.168..1".
# Such strings never resolve as hostnames either.
_DIGITS_DOTS_RE = re.compile(r"^[\d.]+$")

# RFC 1123 hostname: dot-separated labels of letters, digits and hyphens,
# no empty labels, no leading or trailing hyphen inside a label. A single
# trailing dot (the DNS root) is allowed.
_HOSTNAME_RE = re.compile(
    r"^(?=.{1,253}\Z)(?!-)[A-Za-z0-9-]{1,63}(?<!-)"
    r"(?:\.(?!-)[A-Za-z0-9-]{1,63}(?<!-))*\.?\Z"
)


def is_wildcard_host(host: str | None) -> bool:
    """True when the host means "bind to all interfaces"."""
    if host is None:
        return True
    return str(host).strip() in ("", "*", WILDCARD_IPV4, "::")


def describe_bind_host(host: str | None) -> str:
    """Numeric form for logs and status: the wildcard is shown as 0.0.0.0."""
    if is_wildcard_host(host):
        return WILDCARD_IPV4
    return str(host)


def normalize_bind_host(host: str | None) -> tuple[str | None, str | None]:
    """Validate a configured bind host and normalize the wildcard.

    Returns ``(host, warning)``:

    * ``host is None`` means "bind to all interfaces";
    * ``warning is None`` when the configured value can be used as is.

    Malformed input (for example ``0.0.0.``) is replaced by the wildcard
    together with a warning, so the servers keep starting (the wildcard
    matches the intent behind such typos) instead of crashing getaddrinfo.
    """
    raw = "" if host is None else str(host).strip()
    if raw in ("", "*", WILDCARD_IPV4, "::"):
        return None, None
    try:
        ipaddress.ip_address(raw)
        return raw, None
    except ValueError:
        pass
    if _DIGITS_DOTS_RE.fullmatch(raw):
        return None, (
            f"{raw!r} is a malformed IPv4 address "
            f"(use {WILDCARD_IPV4} to bind all interfaces)"
        )
    if _HOSTNAME_RE.fullmatch(raw):
        return raw, None
    return None, f"{raw!r} is not a valid IP address or hostname"
