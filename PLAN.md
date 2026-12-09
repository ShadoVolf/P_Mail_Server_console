# PLAN.md — план работ: простой почтовый сервер (SMTP + POP3) на Python

**Репозиторий:** https://github.com/ShadoVolf/P_Mail_Server_console
**Дата составления плана:** 2026-12-04
**Версия плана:** 1.0
**Язык реализации:** Python 3.10+ (проверено на Python 3.12)

---

## 1. Постановка задачи

Разработать на Python простой почтовый сервер с выводом работы в консоль.

Требования:

1. Приём писем по протоколу SMTP.
2. Выдача писем по протоколу POP3.
3. Поддержка двух режимов доступа: без пароля и с паролем.
4. Почтовые ящики добавляются конфигурационным файлом (config.json), без изменения кода.
5. Весь вывод в консоль — только ASCII-символы (без emoji и спецсимволов).
6. Работа выполняется по шагам; каждый шаг закрывается проверкой (pytest) и отметкой в этом файле.

Уточнение к постановке: в исходном задании протокол был назван «snmp» — это опечатка, имеется в виду SMTP (отправка писем) совместно с POP3 (получение писем).

Сервер учебный: предназначен для локального использования и тестов. TLS не поддерживается, пересылка писем на внешние серверы не реализуется — только локальная доставка в ящики из конфигурации.

## 2. Технологические решения

| Компонент | Решение | Обоснование |
|---|---|---|
| Язык | Python 3.10+ | стандартная библиотека покрывает задачи: asyncio, json, email, smtplib, poplib |
| SMTP-сервер | aiosmtpd | зрелая библиотека, встроенная поддержка AUTH PLAIN / AUTH LOGIN |
| POP3-сервер | asyncio, собственная реализация | протокол простой, нужен полный контроль над командами и выводом |
| Клиент отправки | smtplib (stdlib) | стандартная библиотека |
| Клиент приёма | poplib (stdlib) | стандартная библиотека |
| Конфигурация | JSON (config.json) | читаемость, простая валидация |
| Хранилище писем | файлы .eml | одно письмо — один файл, легко проверять вручную и в тестах |
| Тестирование | pytest | проверка каждого шага; временные каталоги и свободные порты для изоляции |
| Консольный вывод | собственный модуль console.py | единый формат, контроль «только ASCII» |

## 3. Итоговая структура репозитория

```
P_Mail_Server_console/
├── PLAN.md                  — этот файл: план + отметки о выполнении
├── README.md                — инструкция по установке и запуску
├── config.json              — рабочая конфигурация (ящики, порты, режимы)
├── config.example.json      — пример конфигурации
├── requirements.txt         — зависимости для работы: aiosmtpd
├── requirements-dev.txt     — зависимости для разработки: pytest
├── .gitignore               — __pycache__/, *.pyc, mail_storage/, .pytest_cache/
├── mail_server/
│   ├── __init__.py
│   ├── __main__.py          — точка входа: python -m mail_server
│   ├── main.py              — разбор аргументов, подкоманды serve / send / fetch
│   ├── console.py           — единый ASCII-вывод с отметками времени
│   ├── config.py            — загрузка и проверка config.json
│   ├── storage.py           — хранилище писем (файлы .eml)
│   ├── smtp_server.py       — SMTP-сервер
│   ├── pop3_server.py       — POP3-сервер
│   └── clients.py           — консольные клиенты отправки и приёма
└── tests/
    ├── __init__.py
    ├── test_cli.py          — smoke-тест (шаг 1), затем тесты CLI (шаг 7)
    ├── test_config.py       — тесты конфигурации (шаг 2)
    ├── test_storage.py      — тесты хранилища (шаг 3)
    ├── test_smtp.py         — тесты SMTP (шаг 4)
    ├── test_pop3.py         — тесты POP3 (шаг 5)
    ├── test_clients.py      — тесты клиентов (шаг 6)
    └── test_e2e.py          — сквозные тесты (шаг 8)
```

## 4. Конфигурационный файл

### 4.1. Формат config.json

```json
{
  "settings": {
    "smtp_host": "127.0.0.1",
    "smtp_port": 8025,
    "pop3_host": "127.0.0.1",
    "pop3_port": 8110,
    "smtp_auth_required": true,
    "pop3_auth_required": true,
    "storage_root": "mail_storage"
  },
  "mailboxes": [
    {"login": "alice", "password": "secret-alice", "domain": "example.local"},
    {"login": "bob",   "password": "",             "domain": "example.local"}
  ]
}
```

### 4.2. Правила конфигурации

- `settings.smtp_host`, `settings.pop3_host` — адрес прослушивания; по умолчанию `127.0.0.1`.
- `settings.smtp_port`, `settings.pop3_port` — целые числа от 1 до 65535; по умолчанию 8025 и 8110.
- `settings.smtp_auth_required`, `settings.pop3_auth_required` — true/false; по умолчанию true.
- `settings.storage_root` — каталог хранения писем; по умолчанию `mail_storage`.
- `mailboxes[].login` — имя ящика; приводится к нижнему регистру; допустимы символы `a-z 0-9 . _ -` (шаблон `^[a-z0-9._-]+$`); повторяющиеся логины (в любом регистре) запрещены.
- `mailboxes[].password` — пароль ящика; пустая строка `""` означает «ящик без пароля».
- `mailboxes[].domain` — домен для адресов вида `login@domain`; по умолчанию `local`.
- Любое нарушение — понятная ошибка конфигурации (класс `ConfigError`); сервер не стартует.

## 5. Модель доступа без пароля и с паролем

Управление паролями выполняется на двух уровнях.

Уровень 1 — глобальные флаги в `settings`:

| Флаг | false | true |
|---|---|---|
| `smtp_auth_required` | SMTP принимает письма без AUTH (открытый режим) | перед отправкой обязателен AUTH PLAIN или AUTH LOGIN |
| `pop3_auth_required` | POP3 пускает без проверки пароля | вход только с паролем ящика |

Уровень 2 — пароль конкретного ящика:

- пароль не пустой — пароль обязателен и должен совпадать точно;
- пароль пустой (`""`) — «открытый» ящик: для него POP3 (PASS) и SMTP AUTH принимают любой пароль.

Так одновременно поддерживаются: полностью открытый сервер, полностью закрытый и смешанный режим (часть ящиков открытых, часть с паролем).

## 6. Регламент выполнения шагов

Каждый шаг выполняется в одном и том же порядке:

1. Написать код шага (только файлы, перечисленные в шаге).
2. Написать тесты шага.
3. Запустить `python -m pytest` — должны проходить ВСЕ тесты, включая тесты предыдущих шагов.
4. Сделать коммит в main с сообщением «Шаг N: краткое описание».
5. В этом файле: отметить `[x]` выполненные пункты шага, сменить статус шага на ВЫПОЛНЕН, добавить запись в раздел 9 «Журнал выполнения».
6. Перейти к следующему шагу.

Статусы шагов: НЕ НАЧАТ / В РАБОТЕ / ВЫПОЛНЕН.

Правка самого плана по ходу работ фиксируется коммитом с префиксом `docs(plan):`.

## 7. Шаги работ

### Шаг 0. Планирование — статус: ВЫПОЛНЕН

Цель: зафиксировать подробный план работ на GitHub до начала кодинга.

- [x] Разбить задание на шаги 0–8.
- [x] Описать требования, технологии, структуру репозитория, формат конфигурации.
- [x] Описать каждый шаг с чек-листами и критериями приёмки.
- [x] Опубликовать PLAN.md в ветке main.

Приёмка: файл открывается по ссылке https://github.com/ShadoVolf/P_Mail_Server_console/blob/main/PLAN.md и соответствует постановке задачи.

### Шаг 1. Каркас репозитория — статус: ВЫПОЛНЕН

Цель: подготовить пустой каркас проекта, чтобы дальше добавлять модули по шагам.

Состав работ:

- [x] Создать каталоги `mail_server/` и `tests/` с пустыми `__init__.py`.
- [x] Создать `requirements.txt` (aiosmtpd).
- [x] Создать `requirements-dev.txt` (pytest).
- [x] Создать `.gitignore`: `__pycache__/`, `*.pyc`, `mail_storage/`, `.pytest_cache/`.
- [x] Создать `config.example.json` — пример из раздела 4.1.
- [x] Добавить smoke-тест `tests/test_cli.py`: пакет `mail_server` импортируется.

Приёмка: `python -m pytest` проходит (1 тест); дерево каталогов соответствует разделу 3; коммит «Шаг 1: каркас репозитория».

### Шаг 2. Конфигурация — mail_server/config.py — статус: ВЫПОЛНЕН

Цель: загрузка, разбор и валидация config.json.

Состав работ:

- [x] Класс `ConfigError(Exception)` — понятные сообщения об ошибках конфигурации.
- [x] Класс `Mailbox`: поля login, password, domain; свойство `address` -> `login@domain`; свойство `open` -> True, если пароль пустой.
- [x] Класс `ServerSettings`: 7 полей из раздела 4.2 со значениями по умолчанию.
- [x] Класс `Config`: settings + mailboxes; метод `mailbox(login)` -> Mailbox или None (логин приводится к нижнему регистру).
- [x] Функция `build_config(data: dict) -> Config` — из словаря со всеми проверками раздела 4.2.
- [x] Функция `load_config(path: str) -> Config` — чтение файла + build_config.

Тесты (tests/test_config.py):

- [x] полный корректный конфиг загружается;
- [x] значения по умолчанию при минимальном конфиге (только mailboxes);
- [x] ошибка: файл не существует;
- [x] ошибка: битый JSON;
- [x] ошибка: повторяющийся логин (в разном регистре);
- [x] ошибка: пустой логин и логин с недопустимыми символами («a/b», «..», «a b»);
- [x] ошибка: порт 0, порт 65536, порт не целое число;
- [x] ошибка: smtp_auth_required не bool;
- [x] логин приводится к нижнему регистру, mailbox("ALICE") находит ящик;
- [x] пустой пароль -> Mailbox.open == True.

Приёмка: `python -m pytest` зелёный; коммит «Шаг 2: конфигурация».

### Шаг 3. Хранилище писем — mail_server/storage.py — статус: ВЫПОЛНЕН

Цель: сохранение и выдача писем; одно письмо — один файл .eml.

Состав работ:

- [x] Класс `MailStorage(root)`:
  - [x] `__init__(root)` — создаёт корневой каталог при необходимости;
  - [x] `mailbox_dir(login)` — каталог ящика; защита от выхода за пределы root (проверка resolve);
  - [x] `save_message(login, data: bytes) -> uid` — запись в файл `<uid>.eml`; uid из отметки времени (наносекунды) + счётчика, не переиспользуется;
  - [x] `list_messages(login) -> [(uid, размер)]` — по возрастанию uid;
  - [x] `get_message(login, uid) -> bytes` или None;
  - [x] `delete_messages(login, uids)` — физическое удаление (вызывается POP3 при QUIT).
- [x] Письмо с несколькими локальными получателями сохраняется отдельно в каждый ящик.

Тесты (tests/test_storage.py):

- [x] сохранить и прочитать письмо — байты совпадают;
- [x] list_messages возвращает корректные размеры по возрастанию uid;
- [x] get_message несуществующего uid -> None;
- [x] каталог ящика создаётся автоматически;
- [x] delete_messages удаляет только указанные файлы;
- [x] login вида «../etc» или «a/b» вызывает ошибку (path traversal);
- [x] ящики изолированы: письмо alice не видно в bob.

Приёмка: `python -m pytest` зелёный; коммит «Шаг 3: хранилище писем».

### Шаг 4. SMTP-сервер — mail_server/smtp_server.py — статус: ВЫПОЛНЕН

Цель: приём писем по SMTP; поддержка AUTH и открытого режима; только локальная доставка (без релея).

Состав работ:

- [x] Класс `SMTPServer`: `start()` / `stop()` — Controller aiosmtpd на `settings.smtp_host:smtp_port`.
- [x] Обработчик:
  - [x] AUTH PLAIN и AUTH LOGIN; успех — фиксация логина сессии; неудача — 535;
  - [x] при `smtp_auth_required=true` и не пройденном AUTH — отказ 530 Authentication required;
  - [x] RCPT TO: локальная часть должна совпадать с логином ящика, домен (если указан) — с доменом ящика; иначе 550 No such user; релей на внешние адреса запрещён;
  - [x] MAIL FROM — любой адрес (может быть внешним);
  - [x] handle_DATA: сохранить копию письма в ящик каждого получателя, ответ 250 Message accepted for delivery.
- [x] Все события (старт/стоп, соединение, AUTH, MAIL, RCPT, приём письма, ошибки) — в консоль (ASCII), через console.py.

Сценарии (проверяются тестами):

- [x] открытый режим: письмо без AUTH принимается и попадает в хранилище;
- [x] открытый режим: неизвестный получатель -> 550;
- [x] режим с паролем: отправка без AUTH -> 530;
- [x] режим с паролем: AUTH PLAIN с верным паролем -> письмо доставлено;
- [x] режим с паролем: AUTH LOGIN с верным паролем -> письмо доставлено;
- [x] режим с паролем: неверный пароль -> 535;
- [x] ящик с пустым паролем: AUTH с любым паролем проходит;
- [x] письмо двум локальным получателям -> лежит в обоих ящиках.

Тесты: tests/test_smtp.py — по одному тесту на каждый сценарий (8); сервер в тестах на 127.0.0.1 и свободном порту.

Приёмка: `python -m pytest` зелёный; коммит «Шаг 4: SMTP-сервер».

### Шаг 5. POP3-сервер — mail_server/pop3_server.py — статус: ВЫПОЛНЕН

Цель: выдача писем по POP3 (RFC 1939) на asyncio.

Состав работ:

- [x] Класс `POP3Server`: `start()` / `stop()` — asyncio.start_server на `settings.pop3_host:pop3_port`.
- [x] Состояния сессии: AUTHORIZATION -> TRANSACTION -> UPDATE (по QUIT).
- [x] Команды:
  - [x] CAPA — список возможностей (USER, TOP, UIDL);
  - [x] USER <login> — ящик должен существовать, иначе -ERR;
  - [x] PASS <password> — правила: pop3_auth_required=false -> пароль не проверяется; true -> точное совпадение; открытый ящик (пароль «») -> любой пароль;
  - [x] STAT — +OK <число писем> <суммарный размер>;
  - [x] LIST [n] — размеры всех писем или письма n; n вне диапазона -> -ERR;
  - [x] UIDL [n] — uid писем;
  - [x] RETR n — полное письмо с byte-stuffing (строка, начинающаяся с точки, экранируется второй точкой; завершение `\r\n.\r\n`);
  - [x] TOP n k — заголовки + первые k строк тела;
  - [x] DELE n — пометка на удаление (физически не удаляет);
  - [x] RSET — снять все пометки;
  - [x] NOOP, QUIT — по RFC (QUIT применяет удаления);
  - [x] неизвестная команда -> -ERR.
- [x] Все команды и ответы — в консоль (ASCII), через console.py.

Тесты (tests/test_pop3.py), через poplib и сырой сокет:

- [x] USER несуществующего ящика -> -ERR;
- [x] неверный пароль при pop3_auth_required=true -> -ERR;
- [x] верный пароль -> вход, STAT работает;
- [x] pop3_auth_required=false -> вход с любым паролем;
- [x] открытый ящик (пароль «») при pop3_auth_required=true -> вход с любым паролем;
- [x] STAT: числа соответствуют письмам;
- [x] LIST и LIST n;
- [x] UIDL;
- [x] RETR: содержимое совпадает с отправленным (poplib сам снимает stuffing);
- [x] TOP n 0 — только заголовки; TOP n k — k строк тела;
- [x] DELE + QUIT -> письмо удалено из хранилища;
- [x] DELE + RSET + QUIT -> письмо сохранено;
- [x] LIST n вне диапазона -> -ERR;
- [x] два ящика: письма независимы.

Приёмка: `python -m pytest` зелёный; коммит «Шаг 5: POP3-сервер».

### Шаг 6. Консольные клиенты — mail_server/clients.py — статус: ВЫПОЛНЕН

Цель: отправка и приём писем из командной строки.

Состав работ:

- [x] `send_message(host, port, sender, recipient, subject, body, user=None, password=None)`:
  - [x] smtplib.SMTP; при заданных user/password — AUTH PLAIN, при отказе AUTH LOGIN;
  - [x] письмо собирается email.message.EmailMessage (From, To, Subject, Date; текст в UTF-8);
  - [x] результат (accepted / код ошибки) — в консоль.
- [x] `fetch_messages(host, port, user, password=None, limit=None, top_lines=None, delete=False) -> list`:
  - [x] poplib.POP3; USER/PASS по правилам шага 5;
  - [x] забор писем (RETR или TOP при top_lines);
  - [x] разбор: From, To, Subject, Date, размер, тело;
  - [x] при delete=True — DELE + QUIT.
- [x] `describe_message(msg) -> str` — компактное ASCII-представление письма для консоли.

Тесты (tests/test_clients.py):

- [x] отправка без пароля на открытый сервер;
- [x] отправка с AUTH;
- [x] fetch возвращает отправленное письмо (заголовки и тело совпадают);
- [x] fetch с limit;
- [x] fetch с top_lines;
- [x] fetch с delete=True: повторный fetch пуст.

Приёмка: `python -m pytest` зелёный; коммит «Шаг 6: консольные клиенты».

### Шаг 7. Точка входа и консоль — mail_server/main.py, console.py, __main__.py — статус: ВЫПОЛНЕН

Цель: запуск `python -m mail_server` с подкомандами и чистым ASCII-выводом.

Состав работ:

- [x] `console.py`: функции log / warn / err — строки вида `[HH:MM:SS] TEXT`; контроль: строка обязана быть ASCII.
- [x] `main.py` (argparse):
  - [x] подкоманда `serve` — запуск SMTP и POP3 вместе; строки вида `SMTP listening on 127.0.0.1:8025`; Ctrl+C (SIGINT) — корректная остановка;
  - [x] подкоманда `send` — аргументы: --config, --from, --to, --subject, --body, --host, --port, --user, --password;
  - [x] подкоманда `fetch` — аргументы: --config, --user, --password, --host, --port, --limit, --top, --delete, --list-only;
  - [x] `--config` по умолчанию config.json.
- [x] `__main__.py` — вызов main().

Тесты (tests/test_cli.py):

- [x] `python -m mail_server --help` — код выхода 0;
- [x] serve: в выводе есть SMTP listening и POP3 listening; SIGINT останавливает процесс;
- [x] send через CLI доставляет письмо (проверка по хранилищу);
- [x] fetch через CLI печатает письмо (Subject в выводе);
- [x] весь вывод serve/send/fetch — только ASCII (проверка bytes.isascii()).

Приёмка: `python -m pytest` зелёный; коммит «Шаг 7: точка входа и консоль».

### Шаг 8. Сквозные тесты, README, финальная проверка — статус: ВЫПОЛНЕН

Цель: полный цикл «отправка -> приём» и документация.

Состав работ:

- [x] tests/test_e2e.py:
  - [x] сценарий «без пароля»: оба флага false; send -> fetch -> содержимое совпадает;
  - [x] сценарий «с паролем»: оба флага true; send с AUTH -> fetch с паролем;
  - [x] письмо нескольким получателям -> у каждого своя копия;
  - [x] fetch с --delete -> повторный fetch пуст.
- [x] README.md: назначение, установка (pip install -r requirements.txt), формат config.json, команды serve/send/fetch с примерами, описание режимов паролей, запуск тестов (pip install -r requirements-dev.txt; python -m pytest).
- [x] Финальная проверка:
  - [x] `python -m pytest` — все тесты зелёные (ожидается порядка 50);
  - [x] ручная проверка serve / send / fetch;
  - [x] в коде нет отладочных print (весь вывод через console.py);
  - [x] все пункты разделов 7 и 8 отмечены [x].

Приёмка: `python -m pytest` зелёный; коммит «Шаг 8: e2e и README».

### Шаг 9. IMAP-сервер и диагностика перепутанных портов — статус: ВЫПОЛНЕН

Цель: IMAP-клиенты (Thunderbird, Outlook, eM Client) читают те же ящики; перепутанные порты протоколов диагностируются сервером и healthcheck'ом.

Состав работ:

- [x] mail_server/imap_server.py: IMAPServer (asyncio-поток как у POP3) и _IMAPSession (NOT_AUTHENTICATED -> AUTHENTICATED -> SELECTED): LOGIN/AUTHENTICATE PLAIN (логин и логин@домен), CAPABILITY/NOOP/ID/ENABLE/NAMESPACE/LOGOUT, LIST/LSUB (единственная папка INBOX), STATUS, SELECT/EXAMINE, APPEND (литералы), CREATE/DELETE/RENAME отвечают NO, CHECK/CLOSE/EXPUNGE/SEARCH/FETCH/STORE/COPY и UID-варианты (UIDPLUS);
- [x] FETCH: FLAGS, UID, INTERNALDATE, RFC822.SIZE, ENVELOPE, BODY/BODYSTRUCTURE, RFC822, RFC822.HEADER, RFC822.TEXT, BODY[...] / BODY.PEEK[...] с секциями HEADER, HEADER.FIELDS (.NOT), TEXT и частями <start.count>; неявная установка \\Seen, только для чтения в EXAMINE;
- [x] SEARCH: флаги, SUBJECT/FROM/TO/CC/BCC/TEXT/BODY, HEADER, KEYWORD, LARGER/SMALLER, даты, множества 1:5,7,* и UID-множества;
- [x] флаги IMAP в <mailbox>/.imap_flags.json (sidecar рядом с .eml), переживают перезапуск; физическое удаление — EXPUNGE/CLOSE для \\Deleted;
- [x] config.py: settings.imap_host / imap_port (8143) / imap_auth_required; supervisor.py: жизненный цикл IMAP-службы вместе с SMTP и POP3; webapp.py: IMAP в /api/status, /api/settings и healthcheck; config.example.json дополнен;
- [x] диагностика перепутанных портов: POP3 при IMAP-пробе («68 capability») отвечает подсказкой «this port speaks POP3, IMAP is served on the imap_port»; USER принимает логин и логин@домен; healthcheck читает приветствие порта и отличает SMTP (220) от POP3 (+OK) и IMAP (* OK), точно называя несовпадение (регрессия из продакшена: «SMTP-сервер выдал +OK POP3 server ready»);
- [x] веб-интерфейс: плитка IMAP на «Статусе», поля IMAP в настройках, компонент imap в фильтре журнала, IMAP-строка в результате healthcheck; tests/test_imap.py (34 теста через imaplib и сырой сокет), tests/test_pop3.py (+3: подсказка, её отсутствие для POP3-команд, USER@домен), tests/test_webui_server.py (+1 healthcheck-регрессия), tests/test_webui_static_ui.py (+элементы IMAP в app.js);
- [x] документация: README.md (разделы «Подключение почтового клиента», «IMAP-сервер», таблицы настроек, чек-лист) и docs/IMAP.md.

Приёмка: `python -m pytest` — 188 тестов зелёные (150 прежних + 38 новых); live smoke: письмо по SMTP читается по IMAP (imaplib, логин@домен), подсказка POP3 воспроизводит инцидент из журнала сервера.

## 8. Итоговая приёмка проекта

- [x] `python -m pytest` проходит все тесты;
- [x] `python -m mail_server serve` запускает оба сервера и чисто останавливается по Ctrl+C;
- [x] send доставляет письмо, fetch получает и печатает его;
- [x] режим без пароля и режим с паролем проверены оба;
- [x] ящики добавляются только правкой config.json (без изменения кода);
- [x] консольный вывод — только ASCII;
- [x] README достаточен для запуска без чтения кода;
- [x] все пункты раздела 7 отмечены [x].

## 9. Журнал выполнения

| Дата | Шаг | Что сделано | Проверка |
|---|---|---|---|
| 2026-12-04 | 0 | Составлен план работ; PLAN.md опубликован в ветке main | Файл доступен в репозитории; план соответствует постановке задачи |
| 2026-12-04 | 1 | Каркас репозитория: каталоги mail_server/ и tests/, requirements.txt, requirements-dev.txt, .gitignore, config.example.json, smoke-тест tests/test_cli.py | python -m pytest — 1 тест пройден; коммит eca0401 |
| 2026-12-04 | 2 | mail_server/config.py: ConfigError, Mailbox, ServerSettings, Config, build_config, load_config; tests/test_config.py (36 тестов) | python -m pytest — 37 тестов пройдено (1 smoke + 36 config) |
| 2026-12-04 | 3 | mail_server/storage.py: StorageError, MailStorage (mailbox_dir, save_message, list_messages, get_message, delete_messages), uid из наносекунд + счётчик, защита от path traversal; tests/test_storage.py (12 тестов) | python -m pytest — 49 тестов пройдено (1 smoke + 36 config + 12 storage) |
| 2026-12-04 | 4 | mail_server/smtp_server.py: SMTPServer (start/stop, Controller aiosmtpd), SMTPHandler (authenticate через официальный authenticator API: AUTH PLAIN/LOGIN, 530/535), проверка RCPT — только локальные ящики, иначе 550, релей запрещён; копия письма в ящик каждого получателя; mail_server/console.py (минимальная версия по требованию шага 4: log/warn/err, строки [HH:MM:SS], только ASCII); tests/test_smtp.py (12 тестов: 8 сценариев + 4 дополнительных) | python -m pytest — 61 тест пройден (49 + 12 smtp) |
| 2026-12-04 | 5 | mail_server/pop3_server.py: POP3Server (start/stop, asyncio.start_server в фоновом цикле), _POP3Session (AUTHORIZATION -> TRANSACTION -> UPDATE, CAPA/USER/PASS/STAT/LIST/UIDL/RETR/TOP/DELE/RSET/NOOP/QUIT, byte-stuffing точек, маскирование паролей в console.py); tests/test_pop3.py (17 тестов через poplib и сырой сокет) | python -m pytest — 78 тестов пройдено (61 + 17 pop3) |
| 2026-12-05 | 6 | mail_server/clients.py: send_message (EmailMessage: From/To/Subject/Date, текст в UTF-8, сериализация policy.SMTP; AUTH PLAIN, при отказе AUTH LOGIN; sendmail; результат accepted/код ошибки в консоль), fetch_messages (poplib.POP3: USER/PASS, RETR/TOP, разбор From/To/Subject/Date/размер/тело, при delete=True — DELE + QUIT, класс FetchedMessage), describe_message (компактное ASCII-представление, экранирование не-ASCII); tests/test_clients.py (12 тестов: 6 сценариев шага + 6 дополнительных) | python -m pytest — 90 тестов пройдено (78 + 12 clients) |
| 2026-12-05 | 7 | mail_server/main.py (argparse: подкоманды serve/send/fetch; --config по умолчанию config.json; --host/--port по умолчанию из конфигурации, --limit/--top только неотрицательные; коды выхода: 0 успех, 1 ошибка выполнения, 2 ошибка конфигурации; serve: обработчики SIGINT/SIGTERM устанавливаются до старта серверов, оба сервера останавливаются в обратном порядке), mail_server/__main__.py (точка входа python -m mail_server), console.py финализирован (log/warn/err, строки [HH:MM:SS], экранирование не-ASCII через backslashreplace); tests/test_cli.py (17 тестов: 5 пунктов шага + 12 дополнительных: --help всех подкоманд, остановка по SIGTERM, отсутствие конфига у всех подкоманд с кодом 2, значение --config по умолчанию, --list-only, --delete, неверный POP3-пароль с кодом 1, пароли не попадают в вывод) | python -m pytest — 107 тестов пройдено (90 + 17 cli); коммит 76c0460 |
| 2026-12-05 | 8 | tests/test_e2e.py (5 тестов: 4 сценария шага — полный цикл send -> fetch в режиме без пароля и в режиме с паролем с совпадением содержимого, письмо нескольким получателям с побайтовой копией в каждом ящике, fetch с --delete с пустым повторным fetch; плюс смешанный режим — открытый ящик при включённых флагах; всё на настоящих процессах: serve как отдельный процесс, send/fetch как процессы CLI, реальный config.json и каталог хранения; проверки: ASCII-вывод serve и CLI, отсутствие паролей в выводе, чистая остановка serve с кодом 0), README.md (назначение, требования, установка, формат config.json с таблицами настроек и ящиков, режимы паролей двух уровней, команды serve/send/fetch с примерами, хранилище, запуск тестов, структура проекта) | python -m pytest — 112 тестов пройдено (107 + 5 e2e); ручная проверка serve/send/fetch (ASCII-вывод, коды выхода, чистая остановка по SIGTERM); print только в console.py; коммит dc37182 |

| 2026-12-09 | 9 | IMAP-сервер (mail_server/imap_server.py: RFC 3501 subset, флаги в .imap_flags.json, UIDPLUS), supervisor/config/webapp/config.example для IMAP, диагностика перепутанных портов (подсказка POP3 + healthcheck с проверкой приветствия протокола), веб-интерфейс (плитка IMAP, настройки, журнал, healthcheck), tests/test_imap.py + дополнения test_pop3/test_webui_server/test_webui_static_ui, README.md и docs/IMAP.md | python -m pytest — 188 тестов пройдено; live smoke SMTP -> IMAP и подсказка «68 capability» на POP3-порту |

Новые записи добавляются после каждого завершённого шага.

## 10. Риски и принятые решения

| Риск | Решение |
|---|---|
| Занятые порты при тестах | тесты используют свободные порты (привязка к порту 0 или подбор) |
| Расхождения версий aiosmtpd | версия фиксируется в requirements.txt; AUTH через официальный authenticator API |
| Ошибки byte-stuffing в POP3 | тесты RETR/TOP с телом, содержащим строки из точек |
| Переиспользование uid после удаления | uid из отметки времени + счётчика, не переиспользуется |
| Не-ASCII в консоли (например, тема письма на русском) | весь вывод через console.py с проверкой isascii(); не-ASCII данные при печати экранируются |
| Повреждение config.json | при ошибке конфигурации сервер не стартует и печатает понятную ошибку |
