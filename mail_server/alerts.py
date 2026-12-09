"""Alert client: pushing warnings and errors to the chat bot (RoketBot).

The mail server talks to the alert HTTP server of the RoketBot project
(branch ``feature/alert-http-server``): a plain ``POST /alert`` with a JSON
body ``{"level", "source", "text"}`` and an optional ``X-Alert-Token``
header. The bot re-broadcasts the message into a Rocket.Chat channel, so
every LLM-detected problem and every server-side warning/error lands in the
ops chat in real time.

Two entry points feed the client:

1. ``handle_log_event`` -- registered as a DbLogger listener in ``main.py``.
   Every WARN/ERROR event of the server itself (SMTP/POP3/IMAP start
   failures, degraded DB, web errors, ...) passes the ``min_level`` threshold
   and is forwarded.
2. ``notify_llm`` -- called from ``LlmWorker`` for every classification
   result whose category is listed in ``alert.llm_categories`` (default:
   error, warning). The rich LLM summary/severity is included.

Delivery is fire-and-forget: ``send()`` only validates, deduplicates and
enqueues; a background daemon thread performs the HTTP POST with retries.
Nothing in the SMTP/POP3/IMAP/LLM paths ever blocks on chat delivery.

Loop protection: failures of the alert channel itself are reported through
``console.warn("alerts: ...")`` which becomes a DbLogger event with the
component ``alerts``; the listener skips that component, so a dead bot
cannot flood the queue with reports about its own failures. The listener
also skips the ``llm``/``classify_ok`` event, because the LLM path already
sends the rich version of the same fact.
"""

from __future__ import annotations

import queue
import socket
import threading
import time
from collections import deque
from typing import Callable

import httpx

from mail_server import console
from mail_server.config import AlertSettings

#: log-record level -> alert level understood by RoketBot.
_LEVEL_MAP: dict[str, str] = {
    "INFO": "info",
    "WARN": "warning",
    "WARNING": "warning",
    "ERROR": "error",
    "CRITICAL": "critical",
}

#: threshold ranking used by the ``alert.min_level`` filter.
_LEVEL_RANK: dict[str, int] = {"info": 0, "warning": 1, "error": 2, "critical": 3}

#: alerts longer than this are truncated before posting (chat-friendly size).
_MAX_TEXT = 2000

#: internal queue capacity; overflow is counted as dropped, never blocks.
_MAX_QUEUE = 1000


class AlertDeliveryError(RuntimeError):
    """Ошибка доставки алерта с человекочитаемым объяснением и подсказкой.

    ``message`` уже сформулирован по-русски и содержит настоящую причину
    (нет соединения / таймаут / HTTP-код / текст ошибки alert-сервера),
    ``hint`` — короткая подсказка оператору, что именно проверить.
    """

    def __init__(self, message: str, hint: str = "") -> None:
        super().__init__(message)
        self.hint = hint


class AlertClient:
    """Thread-safe fire-and-forget sender for the RoketBot alert server."""

    def __init__(self, settings: AlertSettings) -> None:
        self._settings = settings
        self._hostname = socket.gethostname()[:64]
        self._queue: queue.Queue[tuple[str, str, str] | None] = queue.Queue(maxsize=_MAX_QUEUE)
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._http: httpx.Client | None = None
        self._dedup: dict[tuple[str, str], float] = {}
        self._rate: deque[float] = deque()
        self._last_drop_warn = 0.0
        # counters surfaced by stats()
        self.sent = 0
        self.failed = 0
        self.dropped = 0
        self.suppressed = 0

    # ------------------------------------------------------------ lifecycle
    def reload(self, settings: AlertSettings) -> None:
        """Swap settings at runtime (web console PUT /api/settings)."""
        with self._lock:
            self._settings = settings

    @property
    def settings(self) -> AlertSettings:
        with self._lock:
            return self._settings

    def _ensure_thread(self) -> None:
        """Start the sender thread lazily on the first queued alert."""
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_event.clear()
            self._thread = threading.Thread(target=self._sender_loop, name="alert-sender", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        """Stop the sender; queued alerts are delivered best-effort first."""
        self._stop_event.set()
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=15.0)
        with self._lock:
            http, self._http = self._http, None
        if http is not None:
            try:
                http.close()
            except Exception:
                pass

    def stats(self) -> dict:
        """Counters for diagnostics (exposed as log events, not an API yet)."""
        s = self.settings
        return {
            "enabled": s.enabled,
            "url": s.url,
            "sent": self.sent,
            "failed": self.failed,
            "dropped": self.dropped,
            "suppressed": self.suppressed,
            "queued": self._queue.qsize(),
        }

    # ------------------------------------------------------- public senders
    def send(self, level: str, text: str, *, dedup: bool = True) -> bool:
        """Queue one alert; returns True when it was accepted for delivery.

        Never raises and never blocks for long: the queue is bounded and
        overflow is counted as dropped.
        """
        s = self.settings
        if not s.enabled:
            return False
        level = str(level or "info").lower()
        if level not in _LEVEL_RANK:
            level = "info"
        body = str(text or "").strip()
        if not body:
            return False
        if len(body) > _MAX_TEXT:
            body = body[:_MAX_TEXT] + " ... (текст обрезан)"
        now = time.monotonic()
        with self._lock:
            if dedup and s.dedup_seconds > 0:
                key = (level, body)
                last = self._dedup.get(key)
                if last is not None and now - last < s.dedup_seconds:
                    self.suppressed += 1
                    return False
                self._dedup[key] = now
                self._prune_dedup(now, s.dedup_seconds)
            if s.rate_limit_per_minute > 0:
                while self._rate and now - self._rate[0] >= 60.0:
                    self._rate.popleft()
                if len(self._rate) >= s.rate_limit_per_minute:
                    self.dropped += 1
                    self._warn_rate_limited()
                    return False
                self._rate.append(now)
            try:
                self._queue.put_nowait((level, s.source, body))
            except queue.Full:
                self.dropped += 1
                self._warn_queue_full()
                return False
        self._ensure_thread()
        return True

    def handle_log_event(self, record: dict) -> None:
        """DbLogger listener: forward the server's own warnings/errors.

        Registered in main.py via ``logger.add_ws_listener``; it runs on the
        calling thread, so everything here must stay cheap and must never
        raise (a broken listener would corrupt logging for every component).
        """
        try:
            self._handle_log_event(record)
        except Exception:
            pass

    def _handle_log_event(self, record: dict) -> None:
        s = self.settings
        if not s.enabled:
            return
        level_key = _LEVEL_MAP.get(str(record.get("level", "")).upper())
        if level_key is None:
            return
        if level_key == "info" or _LEVEL_RANK[level_key] < _LEVEL_RANK.get(s.min_level, 1):
            return
        component = str(record.get("component", ""))
        event = str(record.get("event", ""))
        if component == "alerts":
            # Own delivery failures: reporting them back would create an
            # alert loop when the bot is down.
            return
        if component == "llm" and event == "classify_ok":
            # The rich LLM alert is sent by notify_llm; the INFO echo is noise.
            return
        details = str(record.get("details") or "")
        if details.startswith(f"{component}: "):
            # console.warn/err messages carry a "component: text" prefix; the
            # supervisor logs the same fact twice (console echo + structured
            # event), stripping the prefix makes both dedup to one alert.
            details = details[len(component) + 2:]
        body = details or event
        if component == "llm" and event == "classify_fail":
            body = f"LLM не смог классифицировать письмо ({details or event})"
        self.send(level_key, body)

    def notify_llm(self, uid: int, mailbox: str, result: dict) -> None:
        """Forward an LLM classification result (category + summary)."""
        s = self.settings
        if not s.enabled:
            return
        category = str(result.get("category", "")).lower()
        if category not in s.llm_categories:
            return
        try:
            severity = int(result.get("severity", 0))
        except (TypeError, ValueError):
            severity = 0
        if severity < s.llm_min_severity:
            return
        summary = str(result.get("summary") or "").strip() or "(без описания)"
        model = str(result.get("model") or "")
        signature = str(result.get("signature") or "")
        body = (
            f"{summary}\n"
            f"категория: {category}; серьёзность: {severity}/5"
            + (f"; модель: {model}" if model else "")
            + f"\nписьмо: uid={uid} ящик={mailbox}"
            + (f"; подпись: {signature}" if signature else "")
        )
        self.send(category, body)

    def send_test(self, level: str = "info") -> dict:
        """Synchronous test POST used by the web console «Проверить» button.

        Bypasses the queue, dedup and rate limit so the operator always gets
        immediate feedback. Returns {"ok": bool, ...}; on failure the dict
        carries the real reason (``error``), an operator hint (``hint``) and
        the result of a GET probe (``probe``: "ok" | "fail" | "skipped"),
        which mirrors the browser check ``GET <url>`` (the alert server
        answers it without any token).
        """
        s = self.settings
        level = str(level or "info").lower()
        if level not in _LEVEL_RANK:
            level = "info"
        body = (
            "Тестовое сообщение почтового сервера: интеграция с "
            "alert-сервером RoketBot работает."
        )
        try:
            data = self._post(level, s.source, body)
            self.sent += 1
            return {"ok": True, "detail": f"alert-сервер принял сообщение ({data})"}
        except AlertDeliveryError as exc:
            self.failed += 1
            probe = self._probe()
            note = {
                True: " (GET-проверка /alert прошла: HTTP-сервер бота отвечает — "
                      "сеть в порядке, проблема в токене или доставке)",
                False: " (GET-проверка тоже не прошла: соединения нет)",
                None: "",
            }[probe]
            result = {"ok": False, "error": f"{exc}{note}"}
            if exc.hint:
                result["hint"] = exc.hint
            result["probe"] = {True: "ok", False: "fail", None: "skipped"}[probe]
            return result
        except Exception as exc:  # noqa: BLE001
            self.failed += 1
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    def _probe(self) -> bool | None:
        """GET-проверка живости HTTP-сервера бота (аналог браузера).

        Любой HTTP-ответ (даже 401/404) означает «сервер жив и отвечает»:
        у alert-сервера RoketBot ``GET /alert`` и ``GET /health`` работают
        без токена, в отличие от ``POST /alert``. Ошибка соединения — "мертв".
        """
        s = self.settings
        try:
            client = self._ensure_http()
            client.get(s.url, timeout=min(5.0, max(1.0, float(s.timeout_seconds))))
            return True
        except Exception:
            return False

    # ------------------------------------------------------------- delivery
    def _sender_loop(self) -> None:
        while True:
            try:
                item = self._queue.get(timeout=0.5)
            except queue.Empty:
                if self._stop_event.is_set():
                    break
                continue
            if item is None:
                break
            self._deliver(item)

    def _deliver(self, item: tuple[str, str, str]) -> None:
        level, source, body = item
        s = self.settings
        attempts = 1 + max(0, s.retries)
        last_exc: Exception | None = None
        for attempt in range(attempts):
            if self._stop_event.is_set():
                return
            try:
                self._post(level, source, body)
                self.sent += 1
                return
            except Exception as exc:  # noqa: BLE001
                last_exc = exc
                if attempt < attempts - 1:
                    time.sleep(min(0.5 * (2**attempt), 5.0))
        self.failed += 1
        # component "alerts" is skipped by the listener -> no alert loop.
        hint = getattr(last_exc, "hint", "")
        console.warn(
            f"alerts: не удалось отправить в чат-бот ({last_exc})"
            + (f"; подсказка: {hint}" if hint else "")
            + f"; сообщение отброшено: {body[:80]}"
        )

    def _post(self, level: str, source: str, body: str) -> dict:
        """Один POST /alert; любая ошибка -> AlertDeliveryError с причиной.

        Тело ответа разбирается ДО проверки статуса: alert-сервер RoketBot
        возвращает понятную причину в JSON (``{"ok": false, "error": ...}``)
        даже при 401/502, и именно её должен видеть оператор, а не только
        «Client error '401 Unauthorized'» от raise_for_status().
        """
        s = self.settings
        headers = {}
        if s.token:
            token = s.token.strip()
            if not token.isascii():
                # httpx не может закодировать не-ASCII значение заголовка:
                # запрос падает с UnicodeEncodeError ещё до отправки.
                raise AlertDeliveryError(
                    "alert.token содержит не-ASCII символы — такой токен "
                    "нельзя передать в HTTP-заголовке X-Alert-Token",
                    hint="задайте токен латиницей/цифрами (например "
                         "change-me-secret) и тот же ALERT_HTTP_TOKEN в .env RoketBot",
                )
            headers["X-Alert-Token"] = token
        client = self._ensure_http()
        try:
            resp = client.post(
                s.url,
                json={"level": level, "source": source, "text": body},
                headers=headers,
                timeout=s.timeout_seconds,
            )
        except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
            raise AlertDeliveryError(
                f"alert-сервер недоступен (соединение не установлено): {exc}",
                hint="проверьте alert.url (обычно http://<хост RoketBot>:8085/alert), "
                     "что alert-сервер запущен (python alert_server.py или кнопка "
                     "«Alert-сервер» в веб-консоли бота) и что порт открыт между машинами",
            ) from exc
        except httpx.TimeoutException as exc:
            raise AlertDeliveryError(
                f"alert-сервер не ответил за {s.timeout_seconds} с: {exc}",
                hint="увеличьте alert.timeout_seconds или проверьте загрузку хоста бота",
            ) from exc
        except httpx.HTTPError as exc:  # прочие ошибки транспорта
            raise AlertDeliveryError(
                f"ошибка запроса к alert-серверу: {type(exc).__name__}: {exc}",
                hint="проверьте alert.url в config.json",
            ) from exc
        # Тело ответа читаем ДО raise_for_status: причина — в JSON.
        server_error = ""
        data: dict | None = None
        try:
            parsed = resp.json()
            if isinstance(parsed, dict):
                data = parsed
                server_error = str(parsed.get("error") or "")
        except ValueError:
            data = None
        if resp.is_error:
            raise self._http_error(resp.status_code, server_error)
        if isinstance(data, dict) and data.get("ok") is False:
            raise AlertDeliveryError(
                f"alert-сервер вернул ok=false: {server_error or data}",
                hint="подробности в логе RoketBot (component rocketbot.alert)",
            )
        return data if isinstance(data, dict) else {"raw": resp.text[:200]}

    def _http_error(self, status: int, server_error: str) -> AlertDeliveryError:
        """Человекочитаемое объяснение HTTP-статуса от alert-сервера."""
        detail = server_error or "текст ошибки в ответе отсутствует"
        if status == 401:
            return AlertDeliveryError(
                f"alert-сервер отклонил токен (HTTP 401): {detail}",
                hint="сравните alert.token в config.json с ALERT_HTTP_TOKEN в .env "
                     "RoketBot; учтите: GET /alert токен не проверяет, поэтому «в "
                     "браузере сервер виден», а POST — нет",
            )
        if status == 404:
            return AlertDeliveryError(
                f"alert-сервер вернул HTTP 404 (путь не найден): {detail}",
                hint="alert.url должен указывать на /alert, например "
                     "http://<хост>:8085/alert",
            )
        if 400 <= status < 500:
            return AlertDeliveryError(
                f"alert-сервер отклонил запрос (HTTP {status}): {detail}",
                hint="проверьте alert.url и alert.token в config.json",
            )
        # 5xx: сервер принял запрос, но не смог доставить сообщение в чат
        return AlertDeliveryError(
            f"alert-сервер принял запрос, но не смог доставить сообщение "
            f"в Rocket.Chat (HTTP {status}): {detail}",
            hint="проверьте на стороне RoketBot: ALERT_CHANNEL в .env, "
                 "доступность RC_URL, RC_BOT_USER/RC_BOT_PASSWORD (лог бота)",
        )

    def _ensure_http(self) -> httpx.Client:
        with self._lock:
            if self._http is None:
                self._http = httpx.Client(
                    headers={"User-Agent": "P-Mail-Server-Alert/1.0"},
                    follow_redirects=False,
                )
            return self._http

    # ------------------------------------------------------------ utilities
    def _prune_dedup(self, now: float, window: float) -> None:
        """Drop stale dedup keys; called with the lock held."""
        if len(self._dedup) < 256:
            # cheap opportunistic cleanup for the common small case
            stale = [k for k, ts in self._dedup.items() if now - ts >= window]
            for k in stale:
                self._dedup.pop(k, None)
        else:
            self._dedup.clear()  # degenerate flood case: reset the window

    def _warn_rate_limited(self) -> None:
        now = time.monotonic()
        if now - self._last_drop_warn >= 60.0:
            self._last_drop_warn = now
            console.warn("alerts: превышен лимит отправки, сообщения отбрасываются")

    def _warn_queue_full(self) -> None:
        now = time.monotonic()
        if now - self._last_drop_warn >= 60.0:
            self._last_drop_warn = now
            console.warn("alerts: очередь переполнена, сообщения отбрасываются")


def make_listener(client: AlertClient) -> Callable[[dict], None]:
    """Return the DbLogger listener for the client (explicit wiring helper)."""
    return client.handle_log_event
