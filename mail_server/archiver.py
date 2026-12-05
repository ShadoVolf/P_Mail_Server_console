"""ZIP archive creation, listing, download validation, retention, and daily auto-archiving."""

from __future__ import annotations

import json
import re
import time
import zipfile
from datetime import datetime, timedelta, timezone
from email import policy
from email.parser import BytesParser
from pathlib import Path

from mail_server.storage import MailStorage

_SAFE_ZIP_RE = re.compile(r"^[A-Za-z0-9._-]+\.zip$")


def _parse_eml_meta(raw: bytes) -> dict:
    msg = BytesParser(policy=policy.default).parsebytes(raw)
    return {
        "from": str(msg.get("From", "")),
        "to": str(msg.get("To", "")),
        "subject": str(msg.get("Subject", "")),
        "date": str(msg.get("Date", "")),
    }


def resolve_archive_path(archive_root: str | Path, name: str) -> Path:
    if not name or not _SAFE_ZIP_RE.fullmatch(name) or ".." in name:
        raise FileNotFoundError(f"invalid archive name: {name!r}")
    root = Path(archive_root).resolve()
    target = (root / name).resolve()
    if target.parent != root:
        raise FileNotFoundError(f"invalid archive path: {name!r}")
    return target


def create_archive(
    storage: MailStorage,
    archive_root: str | Path,
    mailboxes: list[str],
    mailbox: str = "all",
    since: datetime | None = None,
    until: datetime | None = None,
    delete_source: bool = False,
) -> dict:
    root = Path(archive_root)
    root.mkdir(parents=True, exist_ok=True)
    scope = "all" if not mailbox or mailbox == "all" else mailbox.lower()
    targets = mailboxes if scope == "all" else [m for m in mailboxes if m == scope]
    if scope != "all" and not targets:
        raise ValueError(f"mailbox '{scope}' not found")

    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    zip_name = f"archive_{scope}_{stamp}.zip"
    zip_path = root / zip_name
    if zip_path.exists():
        zip_name = f"archive_{scope}_{stamp}_{int(time.time() * 1000) % 1000}.zip"
        zip_path = root / zip_name

    manifest_items: list[dict] = []
    to_delete: dict[str, list[int]] = {}
    total_bytes = 0

    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for login in targets:
            for uid, size in storage.list_messages(login):
                eml_path = storage.mailbox_dir(login) / f"{uid}.eml"
                mtime = datetime.fromtimestamp(eml_path.stat().st_mtime, tz=timezone.utc)
                if since and mtime < since:
                    continue
                if until and mtime > until:
                    continue
                raw = storage.get_message(login, uid)
                if raw is None:
                    continue
                meta = _parse_eml_meta(raw)
                arcname = f"{login}/{uid}.eml" if scope == "all" else f"{uid}.eml"
                zf.writestr(arcname, raw)
                total_bytes += size
                manifest_items.append(
                    {
                        "uid": str(uid),
                        "mailbox": login,
                        "size": size,
                        **meta,
                    }
                )
                to_delete.setdefault(login, []).append(uid)

        created_at = datetime.now(timezone.utc).isoformat()
        manifest = {
            "created_at": created_at,
            "mailbox": scope,
            "since": since.isoformat() if since else None,
            "until": until.isoformat() if until else None,
            "delete_source": delete_source,
            "letters": len(manifest_items),
            "total_bytes": total_bytes,
            "items": manifest_items,
        }
        zf.writestr("manifest.json", json.dumps(manifest, indent=2, ensure_ascii=False))

    if delete_source:
        for login, uids in to_delete.items():
            storage.delete_messages(login, uids)

    return {
        "name": zip_name,
        "size": zip_path.stat().st_size,
        "letters": len(manifest_items),
        "created_at": created_at,
        "mailbox": scope,
    }


def list_archives(archive_root: str | Path) -> list[dict]:
    root = Path(archive_root)
    root.mkdir(parents=True, exist_ok=True)
    result: list[dict] = []
    for entry in root.iterdir():
        if not entry.is_file() or not _SAFE_ZIP_RE.fullmatch(entry.name):
            continue
        stat = entry.stat()
        letters = 0
        mailbox = "all"
        created_at = datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc).isoformat()
        try:
            with zipfile.ZipFile(entry, "r") as zf:
                if "manifest.json" in zf.namelist():
                    manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
                    letters = int(manifest.get("letters", 0))
                    mailbox = str(manifest.get("mailbox", "all"))
                    created_at = str(manifest.get("created_at", created_at))
        except Exception:
            pass
        result.append(
            {
                "name": entry.name,
                "size": stat.st_size,
                "letters": letters,
                "created_at": created_at,
                "mailbox": mailbox,
            }
        )
    result.sort(key=lambda item: item["created_at"], reverse=True)
    return result


def cleanup_retention(archive_root: str | Path, retention_days: int) -> int:
    if retention_days <= 0:
        return 0
    root = Path(archive_root)
    root.mkdir(parents=True, exist_ok=True)
    cutoff = datetime.now(timezone.utc) - timedelta(days=retention_days)
    removed = 0
    for entry in root.iterdir():
        if not entry.is_file() or not _SAFE_ZIP_RE.fullmatch(entry.name):
            continue
        mtime = datetime.fromtimestamp(entry.stat().st_mtime, tz=timezone.utc)
        if mtime < cutoff:
            entry.unlink()
            removed += 1
    return removed
