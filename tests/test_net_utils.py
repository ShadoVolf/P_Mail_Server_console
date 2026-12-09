"""Tests for mail_server.net_utils (bind host normalization).

The user-facing scenario behind these checks: a config with the malformed
host "0.0.0." (a typo of the wildcard 0.0.0.0) must not reach getaddrinfo,
where it fails with "[Errno 11001] getaddrinfo failed" on Windows.
"""

from __future__ import annotations

from mail_server.net_utils import describe_bind_host, normalize_bind_host


def test_valid_addresses_pass_through():
    """Valid specific IPv4/IPv6 values are returned unchanged, no warning."""
    for value in ("127.0.0.1", "::1", "192.168.1.10", "10.0.0.5"):
        host, warning = normalize_bind_host(value)
        assert host == value
        assert warning is None


def test_wildcards_normalize_to_none():
    """Wildcard spellings mean "all interfaces" (None) and never warn."""
    for value in ("", "  ", "*", "0.0.0.0", "::"):
        host, warning = normalize_bind_host(value)
        assert host is None
        assert warning is None


def test_malformed_ipv4_becomes_wildcard_with_warning():
    """Digit-and-dot typos become the wildcard plus a clear warning."""
    for value in ("0.0.0.", "0.0.0.0.", "192.168..1", "...."):
        host, warning = normalize_bind_host(value)
        assert host is None
        assert warning is not None
        assert "0.0.0.0" in warning


def test_hostnames_pass_through():
    """RFC 1123 hostnames (with optional trailing dot) are kept as is."""
    for value in ("localhost", "morion.npk2", "MES1", "example.com."):
        host, warning = normalize_bind_host(value)
        assert host == value
        assert warning is None


def test_invalid_names_become_wildcard_with_warning():
    """Values that are neither addresses nor hostnames do not pass."""
    for value in ("-bad.example", "bad..example.com"):
        host, warning = normalize_bind_host(value)
        assert host is None
        assert warning is not None


def test_surrounding_whitespace_is_stripped():
    host, warning = normalize_bind_host("  127.0.0.1  ")
    assert host == "127.0.0.1"
    assert warning is None


def test_describe_bind_host_shows_wildcard_numerically():
    """Logs and the status endpoint show the wildcard as 0.0.0.0."""
    assert describe_bind_host(None) == "0.0.0.0"
    assert describe_bind_host("") == "0.0.0.0"
    assert describe_bind_host("*") == "0.0.0.0"
    assert describe_bind_host("127.0.0.1") == "127.0.0.1"
    assert describe_bind_host("localhost") == "localhost"
