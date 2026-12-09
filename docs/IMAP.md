# IMAP-сервер P Mail Server

IMAP-сервер (`mail_server/imap_server.py`) добавляет к SMTP и POP3 третий протокол доступа к письмам. Он обслуживает те же файлы `.eml`, что POP3 и веб-интерфейс, поэтому один ящик одновременно доступен и по POP3, и по IMAP — например, Thunderbird по IMAP и скрипт по POP3.

## Конфигурация

```json
{
  "settings": {
    "imap_host": "127.0.0.1",
    "imap_port": 8143,
    "imap_auth_required": true
  }
}
```

| Параметр | По умолчанию | Описание |
|---|---|---|
| `imap_host` | `127.0.0.1` | адрес, на котором слушает IMAP-сервер |
| `imap_port` | `8143` | порт IMAP-сервера (1-65535) |
| `imap_auth_required` | `true` | `true` — вход только с паролем ящика; `false` — любой пароль для существующего ящика |

Пароли проверяются так же, как в POP3: точное совпадение с `password` ящика; ящики с пустым паролем (`""`) — «открытые» и принимают любой пароль даже при `imap_auth_required = true`. Логин можно вводить и коротко (`alice`), и полным адресом (`alice@example.local`) — берётся локальная часть до последнего `@`.

Все три службы стартуют и останавливаются вместе (`supervisor.py`): отказ одной привязки порта не мешает остальным, а состояние каждой видно на странице «Статус» веб-интерфейса и в `/api/status`.

## Поддерживаемые команды

Подмножество IMAP4rev1 (RFC 3501), которого достаточно Thunderbird, Outlook и eM Client для чтения, разметки и удаления писем:

| Состояние | Команды |
|---|---|
| Любое | CAPABILITY, NOOP, ID, ENABLE, NAMESPACE, LOGOUT |
| NOT_AUTHENTICATED | LOGIN `user` `password`, AUTHENTICATE PLAIN (с начальным ответом или continuation `+`) |
| AUTHENTICATED | LIST, LSUB (единственная папка INBOX), STATUS (MESSAGES, RECENT, UIDNEXT, UIDVALIDITY, UNSEEN), SELECT, EXAMINE, APPEND (литералы `{n}` и `{n+}`), CREATE, DELETE, RENAME, SUBSCRIBE, UNSUBSCRIBE |
| SELECTED | CHECK, CLOSE, EXPUNGE, SEARCH, FETCH, STORE, COPY, UID FETCH/STORE/SEARCH/COPY/EXPUNGE (UIDPLUS) |

Поведение в деталях:

- сервер поддерживает ровно одну папку — INBOX; CREATE/DELETE/RENAME отвечают `NO` (ALREADYEXISTS/NONEXISTENT), APPEND и COPY в другую папку — `NO [TRYCREATE]`;
- SELECT/EXAMINE присылают обязательные ответы RFC 3501: FLAGS, EXISTS, RECENT, PERMANENTFLAGS, UIDVALIDITY, UIDNEXT; EXAMINE открывает ящик только для чтения (STORE и EXPUNGE запрещены, `\Seen` не ставится);
- новые письма, пришедшие во время сессии, объявляются командами NOOP/FETCH/STORE/... через `* n EXISTS`;
- CLOSE без `EXPUNGE` тихо удаляет сообщения с флагом `\Deleted` (RFC 3501), EXPUNGE присылает `* n EXPUNGE` для каждого удалённого номера.

## FETCH

Поддерживаемые элементы: FLAGS, UID, INTERNALDATE, RFC822.SIZE, ENVELOPE, BODY, BODYSTRUCTURE (одна часть или один уровень multipart), RFC822, RFC822.HEADER, RFC822.TEXT, `BODY[...]` / `BODY.PEEK[...]` с секциями HEADER, HEADER.FIELDS (…), HEADER.FIELDS.NOT (…), TEXT и частичными выборками `<start.count>`. Чтение `BODY[]` без PEEK неявно выставляет флаг `\Seen` (кроме EXAMINE); UID FETCH всегда включает UID в ответ (RFC 3501).

## SEARCH

Поддерживаются ключи: ALL, флаги SEEN/UNSEEN/ANSWERED/DELETED/DRAFT/FLAGGED и их UN*-варианты, NEW, OLD, RECENT, NOT, OR, скобочные группы, SUBJECT/FROM/TO/CC/BCC/TEXT/BODY «строка», HEADER «имя» «строка», KEYWORD/UNKEYWORD, LARGER/SMALLER n, ON/BEFORE/SINCE дата, множества номеров (`1:5,7,*`) и UID-множества (включая `UID SEARCH UID x:y`). Поиск по CHARSET игнорирует объявление кодировки (сравнение без учёта регистра).

## Флаги писем

Системные флаги `\Seen`, `\Answered`, `\Flagged`, `\Deleted`, `\Draft` хранятся в JSON-файле `<storage_root>/<mailbox>/.imap_flags.json` рядом с `.eml`-файлами (uid → список флагов). Файл пишется атомарно (через `.tmp` + replace) и переживает перезапуск сервера; повреждённый или отсутствующий файл означает «флагов нет». Удалённые вместе с письмом флаги стираются при EXPUNGE.

## Диагностика перепутанных портов

Типовой инцидент (виден и в журнале эксплуатации): в настройках клиента SMTP-сервер указан на POP3-порт, поэтому при «отправке тестового письма» клиент получает вместо `220 ... ESMTP` баннер `+OK POP3 server ready` — и показывает ошибку «SMTP-сервер выдал +OK POP3 server ready». Второй частый случай: IMAP-клиент (или автоопределение настроек) стучится IMAP-командами на POP3-порт — в журнале сервера это выглядит как `POP3 cmd: 68 capability` и `-ERR command 68 not valid in AUTHORIZATION state`.

Что сделано на стороне сервера, чтобы такие конфигурации находились сразу:

1. **healthcheck** (`POST /api/server/healthcheck`, кнопка «Проверить SMTP/POP3/IMAP» на странице «Настройки») теперь читает приветствие каждого порта и проверяет его протокол: SMTP — `220...`, POP3 — `+OK...`, IMAP — `* OK...`. Порт, отвечающий баннером чужого протокола, помечается `ok: false` с точным сообщением, например:
   `порт 8110 отвечает '+OK POP3 server ready' — это не SMTP (ожидалось '220...'); проверьте порт в клиенте/настройках`.
2. **POP3-сервер** узнаёт IMAP-пробы (тегированные команды с ключевыми словами CAPABILITY, LOGIN, FETCH и т.п.) и добавляет подсказку к ошибке:
   `-ERR command 68 not valid in AUTHORIZATION state; this port speaks POP3, IMAP is served on the imap_port`.
3. **IMAP-сервер** отвечает на IMAP-команды нормально, поэтому клиенту достаточно указать порт `imap_port`.

Правильные настройки клиента:

| Поле клиента | Значение |
|---|---|
| Входящая почта | IMAP, `imap_host:imap_port` (например `127.0.0.1:8143`) или POP3, `pop3_host:pop3_port` |
| Имя пользователя | `alice` или `alice@example.local` |
| Исходящая почта (SMTP) | `smtp_host:smtp_port` (например `127.0.0.1:8025`) |
| Аутентификация | обычный пароль; SSL/TLS не поддерживается |

## Проверка

- `tests/test_imap.py` — 34 теста: приветствие и CAPABILITY, LOGIN/AUTHENTICATE PLAIN (в том числе логин@домен, неверный пароль, неизвестный пользователь, открытый ящик), состояния протокола, LIST/STATUS/SELECT/EXAMINE, FETCH (тело, секции, ENVELOPE, PEEK и неявный `\Seen`), STORE/SEARCH/EXPUNGE/CLOSE/COPY/APPEND, UID-команды, изоляция ящиков и полный клиентский сценарий — всё через штатную библиотеку `imaplib` (тот же набор команд, что у реальных клиентов) и сырые сокеты;
- `tests/test_pop3.py` — подсказка для IMAP-проб на POP3-порту, её отсутствие для обычных POP3-команд, вход USER по логин@домен;
- `tests/test_webui_server.py` — регрессия healthcheck: несоответствие протокола на перепутанном порту обнаруживается и описывается точно;
- live-сценарий: сервер стартует, письмо отправляется по SMTP и читается по IMAP (`login@domain`, SELECT/SEARCH/FETCH), POP3 отвечает подсказкой на `68 capability`.
