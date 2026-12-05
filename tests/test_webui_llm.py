from __future__ import annotations

from datetime import datetime, timezone

from mail_server.db_log import DbLogger, mail_llm_class
from mail_server.llm import get_llm_stats, normalize_signature


def test_normalize_signature_placeholders():
    s1 = normalize_signature("Ошибка 123 в /var/log/x: таймаут 30 с 10.0.0.5 2026-12-05")
    s2 = normalize_signature("Ошибка 456 в /var/log/y: таймаут 20 с 192.168.1.9 2026-12-06")
    assert s1 == s2
    assert "{num}" in s1
    assert "{path}" in s1
    assert "{ip}" in s1
    assert "{date}" in s1


def test_llm_stats_counts():
    logger = DbLogger(url="sqlite:///:memory:", enabled=True, write_interval=0.1)
    try:
        with logger.engine.begin() as conn:
            conn.execute(
                mail_llm_class.insert(),
                [
                    {
                        "ts": datetime.now(timezone.utc).replace(tzinfo=None),
                        "uid": "1",
                        "mailbox": "alice",
                        "category": "error",
                        "severity": 5,
                        "signature": "db timeout {num}",
                        "summary": "err",
                        "model": "mock",
                    },
                    {
                        "ts": datetime.now(timezone.utc).replace(tzinfo=None),
                        "uid": "2",
                        "mailbox": "alice",
                        "category": "unknown",
                        "severity": 0,
                        "signature": "raw line",
                        "summary": "fail",
                        "model": "regex-fallback",
                    },
                ],
            )
        stats = get_llm_stats(logger)
        assert stats["total"] == 2
        assert stats["counts"]["error"] == 1
        assert stats["unknown"] == 1
        assert stats["max_severity"] == 5
    finally:
        logger.shutdown()
