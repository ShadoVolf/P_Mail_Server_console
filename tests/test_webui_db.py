from __future__ import annotations

import time
from sqlalchemy import inspect

from mail_server import console
from mail_server.db_log import DbLogger


def test_db_logger_tables_and_batch_write():
    logger = DbLogger(url="sqlite:///:memory:", enabled=True, write_interval=0.2)
    try:
        inspector = inspect(logger.engine)
        tables = inspector.get_table_names()
        assert "mail_server_log" in tables
        assert "mail_llm_class" in tables

        for i in range(50):
            logger.log_event("INFO", "smtp", f"evt_{i}", f"detail_{i}")
        logger.flush()
        items, total = logger.query_logs(limit=100)
        assert total == 50
        assert len(items) == 50
    finally:
        logger.shutdown()


def test_db_logger_degrades_gracefully_on_bad_url():
    logger = DbLogger(url="mysql+mysqlconnector://bad:bad@127.0.0.1:1/none", enabled=True, write_interval=0.2)
    try:
        logger.log_event("INFO", "serve", "test_evt", "should not crash")
        logger.flush()
        assert logger.dropped >= 1
    finally:
        logger.shutdown()


def test_console_sink_forwards_to_db():
    logger = DbLogger(url="sqlite:///:memory:", enabled=True, write_interval=0.2)
    console.set_sink(lambda lvl, comp, evt, det: logger.log_event(lvl, comp, evt, det))
    try:
        console.log("serve: console sink test")
        time.sleep(0.05)
        items, total = logger.query_logs(limit=10)
        assert total >= 1
        assert items[0]["component"] == "serve"
    finally:
        console.set_sink(None)
        logger.shutdown()
