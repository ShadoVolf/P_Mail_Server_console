from __future__ import annotations

from pathlib import Path
from fastapi.testclient import TestClient

from mail_server.config import build_config, save_config_atomic
from mail_server.db_log import DbLogger
from mail_server.storage import MailStorage
from mail_server.supervisor import ServerSupervisor
from mail_server.webapp import create_app


def test_static_ui_assets_served_and_local_only(tmp_path):
    cfg = build_config(
        {
            "settings": {"storage_root": str(tmp_path / "mail")},
            "mailboxes": [{"login": "alice", "password": "pw", "domain": "example.local"}],
            "database": {"enabled": False, "url": ""},
        }
    )
    cfg_path = tmp_path / "config.json"
    save_config_atomic(cfg_path, cfg)
    storage = MailStorage(cfg.settings.storage_root)
    logger = DbLogger(url="", enabled=False)
    sup = ServerSupervisor(cfg, storage, logger=logger)
    app = create_app(cfg_path, sup, storage, logger)
    try:
        with TestClient(app) as client:
            for asset in ("index.html", "style.css", "ws.js", "app.js"):
                resp = client.get(f"/static/{asset}")
                assert resp.status_code == 200
                text = resp.text
                assert "https://" not in text
                assert "http://" not in text

            html = client.get("/static/index.html").text
            for route in ("#/status", "#/settings", "#/mailboxes", "#/archives", "#/logs", "#/llm"):
                assert route in html

        static_dir = Path(__file__).resolve().parent.parent / "static"
        assert (static_dir / "app.js").is_file()
        assert (static_dir / "ws.js").is_file()
    finally:
        logger.shutdown()
