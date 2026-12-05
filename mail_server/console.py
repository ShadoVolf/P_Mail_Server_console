"""Console output (ASCII only) with optional sink callback for DbLogger/WebSocket."""

from __future__ import annotations

import time
from typing import Callable

_SinkCallback = Callable[[str, str, str, str], None]
_sink: _SinkCallback | None = None


def set_sink(callback: _SinkCallback | None) -> None:
    """Register or clear an optional sink(level, component, event, details)."""
    global _sink
    _sink = callback


def _ascii(text: object) -> str:
    raw = str(text)
    if raw.isascii():
        return raw
    return raw.encode("ascii", "backslashreplace").decode("ascii")


def _emit_sink(level: str, text: str) -> None:
    if _sink is None:
        return
    try:
        clean = _ascii(text)
        component = "serve"
        event = clean
        details = ""
        if ":" in clean:
            head, rest = clean.split(":", 1)
            head_l = head.strip().lower()
            if head_l in ("serve", "smtp", "pop3", "storage", "web", "llm", "archive", "db"):
                component = head_l
                event = rest.strip()
        _sink(level, component, event[:64], details or clean)
    except Exception:
        pass


def log(text: object) -> None:
    msg = _ascii(text)
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)
    _emit_sink("INFO", msg)


def warn(text: object) -> None:
    msg = _ascii(text)
    print(f"[{time.strftime('%H:%M:%S')}] WARN {msg}", flush=True)
    _emit_sink("WARN", msg)


def err(text: object) -> None:
    msg = _ascii(text)
    print(f"[{time.strftime('%H:%M:%S')}] ERROR {msg}", flush=True)
    _emit_sink("ERROR", msg)
