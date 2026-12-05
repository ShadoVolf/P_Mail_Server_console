"""Console output (steps 4 and 7): one format, ASCII only.

Every line the program prints -- server, client or CLI -- goes
through this module. A line has the form ``[HH:MM:SS] TEXT``
(warnings and errors carry the extra ``WARN`` / ``ERROR`` tags)
where TEXT is guaranteed to be ASCII: any non-ASCII character is
escaped with ``backslashreplace``, so a subject or an address in a
national alphabet never breaks the console output requirement of
the project (ASCII only, no emoji). Passwords are never passed to
this module by the callers.
"""

from __future__ import annotations

import time


def _ascii(text: object) -> str:
    """Return the text as an ASCII-only string."""
    raw = str(text)
    if raw.isascii():
        return raw
    return raw.encode("ascii", "backslashreplace").decode("ascii")


def log(text: object) -> None:
    """Print a normal event line: ``[HH:MM:SS] TEXT``."""
    print(f"[{time.strftime('%H:%M:%S')}] {_ascii(text)}", flush=True)


def warn(text: object) -> None:
    """Print a warning line: ``[HH:MM:SS] WARN TEXT``."""
    print(f"[{time.strftime('%H:%M:%S')}] WARN {_ascii(text)}", flush=True)


def err(text: object) -> None:
    """Print an error line: ``[HH:MM:SS] ERROR TEXT``."""
    print(f"[{time.strftime('%H:%M:%S')}] ERROR {_ascii(text)}", flush=True)
