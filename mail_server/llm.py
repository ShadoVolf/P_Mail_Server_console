"""LLM email classification, regex signature normalization, and background queue."""

from __future__ import annotations

import asyncio
import json
import re
from datetime import datetime, timezone
from email import policy
from email.parser import BytesParser
from typing import TYPE_CHECKING

import httpx
from sqlalchemy import func, select

from mail_server.config import LlmSettings
from mail_server.db_log import DbLogger, mail_llm_class
from mail_server.storage import MailStorage
from mail_server.system_boxes import CATEGORY_TO_MAILBOX

if TYPE_CHECKING:  # pragma: no cover - import cycle guard, runtime only
    from mail_server.alerts import AlertClient

SYSTEM_PROMPT = (
    "Ты — классификатор писем почтового сервера. Прочитай письмо и верни СТРОГО JSON без пояснений:\n"
    '{"category": "error|warning|report|junk", "severity": 0-5, "signature": "<канонический текст без переменных частей>", "summary": "<1-2 предложения>"}\n'
    "signature: приведи текст к канонической форме — замени ID, GUID, даты, пути, числа, имена хостов и IP на плейсхолдеры {ID} {GUID} {DATE} {PATH} {NUM} {HOST} {IP}."
)

_GUID_RE = re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b")
_ISO_DATE_RE = re.compile(r"\b\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?)?\b")
_DOT_DATE_RE = re.compile(r"\b\d{2}\.\d{2}\.\d{4}(?:[ T]\d{2}:\d{2}(?::\d{2})?)?\b")
_IP_RE = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
_WIN_PATH_RE = re.compile(r"[A-Za-z]:\\[^\s,;:'\"()[\]]+")
_UNIX_PATH_RE = re.compile(r"(^|\s)/[^\s,;:'\"()[\]]+")
_NUM_RE = re.compile(r"\b\d+(?:\.\d+)?\b")
_WS_RE = re.compile(r"\s+")


def normalize_signature(text: str) -> str:
    out = (text or "").strip()
    out = _GUID_RE.sub("{GUID}", out)
    out = _ISO_DATE_RE.sub("{DATE}", out)
    out = _DOT_DATE_RE.sub("{DATE}", out)
    out = _IP_RE.sub("{IP}", out)
    out = _WIN_PATH_RE.sub("{PATH}", out)
    out = _UNIX_PATH_RE.sub(r"\1{PATH}", out)
    out = _NUM_RE.sub("{NUM}", out)
    out = _WS_RE.sub(" ", out).lower().strip()
    return out[:255] or "empty"


def extract_subject_and_body(raw: bytes) -> tuple[str, str]:
    msg = BytesParser(policy=policy.default).parsebytes(raw)
    subject = str(msg.get("Subject", ""))
    body = ""
    if msg.is_multipart():
        for part in msg.walk():
            if part.get_content_type() == "text/plain":
                body = part.get_content()
                break
    else:
        try:
            body = msg.get_content()
        except Exception:
            body = raw.decode("utf-8", "replace")
    return subject, str(body)


class LlmClient:
    def __init__(self, base_url: str, api_key: str, model: str, timeout: int = 60) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.model = model
        self.timeout = timeout

    async def _post_chat(self, messages: list[dict]) -> str:
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        last_exc: Exception | None = None
        async with httpx.AsyncClient(timeout=self.timeout) as client:
            for _ in range(3):
                try:
                    resp = await client.post(
                        f"{self.base_url}/chat/completions",
                        headers=headers,
                        json={"model": self.model, "messages": messages, "temperature": 0.1},
                    )
                    resp.raise_for_status()
                    data = resp.json()
                    return str(data["choices"][0]["message"]["content"])
                except Exception as exc:
                    last_exc = exc
        raise RuntimeError(str(last_exc or "LLM request failed"))

    async def chat(self, messages: list[dict]) -> str:
        """One free-form chat request (descriptions, ad-hoc prompts)."""
        return await self._post_chat(messages)

    async def healthcheck(self) -> dict:
        """Connection test: GET /models on the configured endpoint."""
        headers: dict[str, str] = {}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        async with httpx.AsyncClient(timeout=max(5, self.timeout)) as client:
            resp = await client.get(f"{self.base_url}/models", headers=headers)
            resp.raise_for_status()
            data = resp.json()
        models = data.get("data") if isinstance(data, dict) else None
        count = len(models) if isinstance(models, list) else 0
        return {"ok": True, "models": count, "model": self.model, "base_url": self.base_url}

    @staticmethod
    def _parse_json(raw: str) -> dict:
        cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw.strip(), flags=re.IGNORECASE)
        obj = json.loads(cleaned)
        cat = str(obj.get("category", "unknown")).lower()
        if cat not in ("error", "warning", "report", "junk", "unknown"):
            cat = "unknown"
        sev = max(0, min(5, int(obj.get("severity", 0))))
        sig = normalize_signature(str(obj.get("signature", "")))
        summary = str(obj.get("summary", ""))[:500]
        return {"category": cat, "severity": sev, "signature": sig, "summary": summary}

    async def classify(self, text: str) -> dict:
        try:
            reply = await self._post_chat(
                [
                    {"role": "system", "content": SYSTEM_PROMPT},
                    {"role": "user", "content": text},
                ]
            )
            try:
                res = self._parse_json(reply)
                return {**res, "model": self.model}
            except Exception:
                retry_reply = await self._post_chat(
                    [
                        {"role": "system", "content": SYSTEM_PROMPT},
                        {"role": "user", "content": f"{text}\n\nВерни ТОЛЬКО валидный JSON."},
                    ]
                )
                res = self._parse_json(retry_reply)
                return {**res, "model": self.model}
        except Exception as exc:
            first_line = text.splitlines()[0] if text else ""
            return {
                "category": "unknown",
                "severity": 0,
                "signature": normalize_signature(first_line),
                "summary": f"Fallback: {exc}",
                "model": "regex-fallback",
            }


class LlmWorker:
    def __init__(
        self,
        settings: LlmSettings,
        storage: MailStorage,
        logger: DbLogger,
        alert_client: "AlertClient | None" = None,
    ) -> None:
        self.settings = settings
        self.storage = storage
        self.logger = logger
        # Optional RoketBot alert client: error/warning classifications are
        # pushed to the chat bot (see mail_server.alerts).
        self.alert_client = alert_client
        self.queue: asyncio.Queue[tuple[int, str, bytes]] | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._task: asyncio.Task | None = None

    def start(self, loop: asyncio.AbstractEventLoop) -> None:
        if not self.settings.enabled:
            return
        self._loop = loop
        self.queue = asyncio.Queue()
        self._task = loop.create_task(self._run())

    def enqueue(self, uid: int, mailbox: str, raw: bytes) -> None:
        if not self.settings.enabled or self.queue is None or self._loop is None:
            return
        self._loop.call_soon_threadsafe(self.queue.put_nowait, (uid, mailbox, raw))

    async def _run(self) -> None:
        assert self.queue is not None
        client = LlmClient(
            self.settings.base_url,
            self.settings.api_key,
            self.settings.model,
            self.settings.timeout_seconds,
        )
        while True:
            uid, mailbox, raw = await self.queue.get()
            subject, body = extract_subject_and_body(raw)
            snippet = f"{subject}\n{body}".strip()[: self.settings.max_text_length]
            res = await client.classify(snippet)
            if self.logger.engine is not None:
                with self.logger.engine.begin() as conn:
                    conn.execute(
                        mail_llm_class.insert().values(
                            ts=datetime.now(timezone.utc).replace(tzinfo=None),
                            uid=str(uid),
                            mailbox=mailbox,
                            category=res["category"],
                            severity=res["severity"],
                            signature=res["signature"],
                            summary=res["summary"],
                            model=res["model"],
                        )
                    )
            if res["category"] == "unknown":
                self.logger.log_event("WARN", "llm", "classify_fail", f"uid={uid} mailbox={mailbox}")
            else:
                self.logger.log_event("INFO", "llm", "classify_ok", f"uid={uid} category={res['category']}")
            # Push LLM-detected problems into the ops chat (RoketBot). The
            # client filters by alert.llm_categories / llm_min_severity and
            # is fire-and-forget, so this never blocks the worker loop.
            if self.alert_client is not None:
                self.alert_client.notify_llm(uid, mailbox, res)
            # copy the classified letter into the system mailbox of its
            # function (log / warnings / errors). The original stays in
            # the source mailbox; copies saved directly via storage do
            # not re-enter this queue (no recursion).
            target = CATEGORY_TO_MAILBOX.get(res["category"])
            if target and target != mailbox:
                try:
                    copy_uid = self.storage.save_message(target, raw)
                    self.logger.log_event(
                        "INFO",
                        "llm",
                        "copy_to_system",
                        f"uid={uid} mailbox={mailbox} -> {target} uid={copy_uid}",
                    )
                except Exception as exc:
                    self.logger.log_event(
                        "WARN",
                        "llm",
                        "copy_to_system_failed",
                        f"uid={uid} mailbox={mailbox} target={target}: {str(exc)[:80]}",
                    )


def get_llm_stats(logger: DbLogger) -> dict:
    counts = {"error": 0, "warning": 0, "report": 0, "junk": 0, "unknown": 0}
    if logger.engine is None:
        return {"total": 0, "counts": counts, "avg_severity": 0.0, "max_severity": 0, "unknown": 0}
    with logger.engine.connect() as conn:
        rows = conn.execute(select(mail_llm_class.c.category, func.count()).group_by(mail_llm_class.c.category)).all()
        total = 0
        for cat, cnt in rows:
            if cat in counts:
                counts[cat] = int(cnt)
            total += int(cnt)
        agg = conn.execute(
            select(func.coalesce(func.avg(mail_llm_class.c.severity), 0), func.coalesce(func.max(mail_llm_class.c.severity), 0))
        ).one()
    return {
        "total": total,
        "counts": counts,
        "avg_severity": round(float(agg[0]), 2),
        "max_severity": int(agg[1]),
        "unknown": counts["unknown"],
    }
