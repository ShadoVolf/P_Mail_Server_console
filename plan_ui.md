# plan_ui.md — план работ: веб-интерфейс управления почтовым сервером (HTML + JS)

**Репозиторий:** https://github.com/ShadoVolf/P_Mail_Server_console
**Ветка работ:** `feature/web-ui` (создана из `main`; слияние в `main` — после приёмки Шага 10)
**Дата составления плана:** 2026-12-05
**Версия плана:** 1.0
**Базовое состояние:** ветка `main` — все шаги PLAN.md (0–8) выполнены, 112 тестов зелёные
**Язык реализации:** Python 3.10+ (бэкенд); JavaScript ES6+ / HTML / CSS (фронтенд, без Node.js и без сборки)

---

## 1. Постановка задачи

Добавить к работающему почтовому серверу (SMTP + POP3, см. PLAN.md) веб-интерфейс на JavaScript для управления сервером из браузера. Консольный режим (serve / send / fetch) полностью сохраняется, поведение консольных команд не меняется.

Требования:

1. Управление сервером из браузера: запуск и остановка (SMTP и POP3 вместе).
2. Просмотр и изменение конфигурации (настройки сервера) из браузера.
3. Добавление и удаление почтовых ящиков пользователей из браузера.
4. Архивация содержимого ящиков в ZIP-архивы и доступ к архивам из браузера: создание, скачивание, удаление.
5. Подключение LLM для классификации входящих писем: ошибка / предупреждение / штатный отчёт / мусор — с оценкой критичности.
6. Группировка однотипных ошибок, даже если в них разные ID, даты и пути: LLM (с regex-fallback) нормализует текст письма в «сигнатуру»; группировка выполняется по сигнатуре.
7. Подробное логирование работы сервера и ошибок в БД: новая таблица `mail_server_log`; строка подключения берётся из файла Options.py проекта DashBoard_New (раздел 5).
8. Работа выполняется по шагам; каждый шаг закрывается проверкой (pytest) и отметками в этом файле (регламент — раздел 8).

Рамки и ограничения:

- сервер учебный, локальный; TLS по-прежнему не вводится (как в PLAN.md);
- веб-интерфейс по умолчанию слушает 127.0.0.1 (вынос в сеть — осознанное изменение конфигурации пользователем);
- консольный вывод остаётся только ASCII; страницы браузера — обычный UTF-8 (русский язык допустим);
- фронтенд — vanilla JS, без сборки, без внешних CDN (интерфейс работает офлайн);
- 112 существующих тестов обязаны оставаться зелёными на каждом шаге.

## 2. Технологические решения

| Компонент | Решение | Обоснование |
|---|---|---|
| Веб-бэкенд | FastAPI + uvicorn | asyncio, как во всём проекте; веб-приложение работает в одном event loop со SMTP/POP3 — запуск/остановка без subprocess |
| Фронтенд | vanilla JS (ES6) + HTML + CSS | в проекте нет Node.js; статику раздаёт FastAPI; обмен — fetch (REST) + WebSocket (живые логи) |
| Живые логи в браузере | WebSocket `/ws/logs` | поток событий журнала в реальном времени |
| БД журнала | MySQL `coordinator` на `MES1:3306`; SQLAlchemy + mysql-connector-python | строка подключения уже используется проектом DashBoard_New (Options.py, `get_connection_string()`) |
| Новая таблица журнала | `mail_server_log` | требование «подробное логирование работы сервера и ошибок в БД» |
| Таблица LLM-результатов | `mail_llm_class` | классификация (категория, критичность) + сигнатуры для группировки |
| Архивы | zipfile (stdlib) | без новых зависимостей; ZIP читается любым архиватором |
| LLM | OpenAI-совместимый HTTP API (base_url / model / api_key в config.json) | одинаково работает с локальными (Ollama, LM Studio, vLLM) и облачными провайдерами, без привязки к вендору |
| Fallback LLM | regex-нормализация сигнатуры | при недоступном LLM: category=unknown + локальная сигнатура |
| Тесты | pytest + httpx (ASGI in-process) | БД в тестах — sqlite in-memory; LLM — mock-сервер |
| Консольный вывод | без изменений (console.py, ASCII) | не ломать 112 существующих тестов |

## 3. Итоговая структура репозитория (после всех шагов)

```
P_Mail_Server_console/
├── PLAN.md                   — план базового сервера (выполнен, не трогаем)
├── plan_ui.md                — этот файл: план веб-интерфейса
├── README.md                 — + раздел «Веб-интерфейс» (Шаг 10)
├── requirements.txt          — + fastapi, uvicorn, sqlalchemy, mysql-connector-python
├── requirements-dev.txt      — + httpx
├── config.example.json       — + секции webui / database / llm / archive
├── .gitignore                — + config.json, archives/
├── tools/
│   └── create_tables.sql     — DDL новых таблиц (раздел 5)
├── mail_server/              — существующие модули не меняют поведения
│   ├── __init__.py, __main__.py, main.py, console.py, config.py,
│   ├── clients.py, smtp_server.py, pop3_server.py, storage.py
│   ├── webapp.py             — FastAPI: create_app(), маршруты, статика (Шаги 1–8)
│   ├── supervisor.py         — ServerSupervisor: запуск/остановка SMTP+POP3 (Шаг 3)
│   ├── db_log.py             — DbLogger: журнал в БД, mail_server_log (Шаг 2)
│   ├── archiver.py           — ZIP-архивация + manifest.json (Шаг 6)
│   └── llm.py                — LLM-клиент, классификация, сигнатуры, очередь (Шаги 7–8)
├── static/                   — фронтенд без сборки
│   ├── index.html            — одна страница, hash-роутинг (Шаг 9)
│   ├── app.js
│   ├── ws.js
│   └── style.css
└── tests/
    ├── (существующие тесты не меняются)
    ├── test_webui_app.py        — Шаг 1
    ├── test_webui_db.py         — Шаг 2
    ├── test_webui_server.py     — Шаг 3
    ├── test_webui_settings.py   — Шаг 4
    ├── test_webui_mailboxes.py  — Шаг 5
    ├── test_webui_archives.py   — Шаг 6
    ├── test_webui_llm.py        — Шаг 7
    ├── test_webui_groups.py     — Шаг 8
    └── test_webui_e2e.py        — Шаг 10
```

## 4. Расширение config.json

Новые секции добавляются рядом с существующими `settings` и `mailboxes`. Конфиг без новых секций остаётся валидным (подставляются значения по умолчанию) — обратная совместимость обязательна и проверяется тестами.

```json
{
  "settings":   { "...": "без изменений" },
  "mailboxes":  [ "...": "без изменений" ],
  "webui": {
    "enabled": true,
    "host": "127.0.0.1",
    "port": 8080,
    "admin_password": ""
  },
  "database": {
    "enabled": true,
    "url": "mysql+mysqlconnector://<user>:<password>@MES1:3306/coordinator",
    "connect_timeout_seconds": 5,
    "write_interval_seconds": 1
  },
  "llm": {
    "enabled": false,
    "base_url": "http://127.0.0.1:11434/v1",
    "api_key": "",
    "model": "qwen2.5:7b",
    "timeout_seconds": 60,
    "max_text_length": 4000
  },
  "archive": {
    "root": "archives",
    "auto_daily_time": "03:00",
    "retention_days": 90
  }
}
```

Правила:

- `webui.enabled` — включение веб-интерфейса при serve; по умолчанию true; `host` — 127.0.0.1; `port` — 8080.
- `webui.admin_password` — пустая строка = без авторизации (локальный режим); непустая = все `/api/*` и WebSocket требуют заголовок `X-Admin-Token`.
- `database.url` — строка подключения: сервер `MES1:3306`, БД `coordinator`, пользователь и пароль берутся из файла Options.py проекта DashBoard_New (функция `get_connection_string()`). Пароль хранится ТОЛЬКО в локальном `config.json` (файл добавляется в .gitignore); в репозитории остаётся `config.example.json` с плейсхолдером `<password>`.
- `llm.*` — адрес OpenAI-совместимого API, модель, таймаут, ограничение длины текста; `enabled=false` — весь блок LLM выключен, сервер работает как раньше.
- `archive.root` — каталог ZIP-архивов (в .gitignore); `retention_days` — срок хранения архивов; `auto_daily_time` — время ежедневной автоархивации.

## 5. Схема данных: новые таблицы

Строка подключения: `mysql+mysqlconnector://<user>:<password>@MES1:3306/coordinator` — сервер MES1:3306, база `coordinator`; параметры (пользователь, пароль) взять из DashBoard_New/Options.py (`get_connection_string()`); пароль — только в локальном config.json.

Таблицы создаются автоматически при старте serve (`CREATE TABLE IF NOT EXISTS` через метаданные SQLAlchemy — в тестах sqlite, в продакшне MySQL) и дублируются в `tools/create_tables.sql` для ручного создания администратором.

```sql
-- Таблица 1 (обязательная по постановке): журнал работы сервера и ошибок
CREATE TABLE IF NOT EXISTS mail_server_log (
    id        BIGINT AUTO_INCREMENT PRIMARY KEY,
    ts        DATETIME(6) NOT NULL,                 -- время события
    level     VARCHAR(8)  NOT NULL,                 -- INFO | WARN | ERROR
    component VARCHAR(16) NOT NULL,                 -- serve | smtp | pop3 | storage | web | llm | archive | db
    event     VARCHAR(64) NOT NULL,                 -- started / stopped / message_saved / auth_failed / ...
    details   TEXT NULL,                            -- детали события (ASCII, как в console.py)
    pid       INT NULL,                             -- процесс serve
    hostname  VARCHAR(64) NULL,                     -- имя хоста
    INDEX idx_mslog_ts (ts),
    INDEX idx_mslog_level_comp (level, component)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- Таблица 2: результаты LLM-классификации (категория, критичность, сигнатура)
CREATE TABLE IF NOT EXISTS mail_llm_class (
    id        BIGINT AUTO_INCREMENT PRIMARY KEY,
    ts        DATETIME(6) NOT NULL,                 -- момент классификации
    uid       VARCHAR(64) NOT NULL,                 -- uid письма в хранилище
    mailbox   VARCHAR(64) NOT NULL,                 -- ящик получателя
    category  VARCHAR(16) NOT NULL,                 -- error | warning | report | junk | unknown
    severity  TINYINT NOT NULL DEFAULT 0,           -- критичность 0..5
    signature VARCHAR(255) NOT NULL,                -- нормализованная сигнатура (раздел 7)
    summary   TEXT NULL,                            -- краткое описание от LLM
    model     VARCHAR(64) NULL,                     -- какая модель классифицировала
    INDEX idx_llm_mailbox (mailbox),
    INDEX idx_llm_category (category),
    INDEX idx_llm_signature (signature),
    INDEX idx_llm_ts (ts)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
```

Минимальный перечень событий, обязанных попадать в `mail_server_log`:

- serve: started (конфиг, число ящиков), stopping, stopped, config reloaded;
- smtp: listening, connection, auth ok / auth failed, message saved (получатели, uid), rejected recipient, error;
- pop3: listening, connection, login ok / login failed, message deleted, error;
- web: server start / server stop / settings saved / mailbox added / mailbox deleted / archive created / archive downloaded / archive deleted / llm reclassify;
- llm: classify ok, classify fail (причина), queue overflow;
- archive: created (ящик, писем, байт), auto-archive done, retention cleanup;
- db: write error (режим деградации — раздел 11).

## 6. Безопасность веб-интерфейса

- прослушивание по умолчанию только 127.0.0.1;
- опциональная авторизация: заголовок `X-Admin-Token` со значением `webui.admin_password`; пустой пароль — без авторизации (локальный режим);
- без CORS, без внешних CDN, без TLS (учебный локальный сервер, как в базовой версии);
- секреты (database.url, llm.api_key, admin_password) и пароли ящиков никогда не возвращаются API-ответами GET; в ответах — только флаги `has_password` и замаскированные значения.

## 7. LLM: классификация писем и сигнатуры

### 7.1. Категории и критичность

| Категория | Смысл | Пример |
|---|---|---|
| error | ошибка | «Задача 17 упала: таймаут подключения к БД» |
| warning | предупреждение | «Температура 82 C, приближается к границе» |
| report | штатный отчёт | «Суточный отчёт: обработано 1200 писем» |
| junk | мусор | реклама, спам, нерелевантные письма |
| unknown | не классифицировано | LLM недоступен или вернул невалидный ответ |

Критичность (severity) — целое 0–5: 0 — нет, 1–2 — низкая, 3 — средняя, 4 — высокая, 5 — критическая. Для report и junk — обычно 0–1.

### 7.2. Промпт классификации

Системный промпт (сокращённо; полный текст фиксируется в коде Шага 7):

```
Ты — классификатор писем почтового сервера. Прочитай письмо и верни
СТРОГО JSON без пояснений:
{"category": "error|warning|report|junk",
 "severity": 0-5,
 "signature": "<канонический текст без переменных частей>",
 "summary": "<1-2 предложения>"}
signature: приведи текст к канонической форме — замени ID, GUID, даты,
пути, числа, имена хостов и IP на плейсхолдеры {ID} {GUID} {DATE} {PATH} {NUM} {HOST} {IP}.
```

### 7.3. Конвейер классификации

1. SMTP `handle_DATA` сохраняет письмо (как сейчас) и ставит запись (uid, mailbox, текст «тема + тело» до `llm.max_text_length`) в очередь `asyncio.Queue`.
2. Фоновая задача-воркер достаёт записи из очереди и вызывает LLM (таймаут `llm.timeout_seconds`; при сетевой ошибке — 2 повтора).
3. Ответ парсится как JSON; при невалидном JSON — один повтор с напоминанием «только JSON»; при второй неудаче — `category=unknown`, сигнатура по regex-нормализатору (7.4).
4. Результат пишется в `mail_llm_class`; события classify_ok / classify_fail — в `mail_server_log`.
5. Доставка письма не блокируется и не зависит от LLM: SMTP отвечает 250 сразу после сохранения, как сейчас; при `llm.enabled=false` очередь и воркер не создаются.

### 7.4. Regex-нормализация сигнатуры (fallback и пост-обработка)

Локальная функция без LLM: ISO-даты и даты вида 12.05.2026 -> `{DATE}`; числа -> `{NUM}`; GUID/UUID -> `{GUID}`; пути `/...` и `C:\...` -> `{PATH}`; IP-адреса -> `{IP}`; схлопывание повторных пробелов; нижний регистр; обрезка до 255 символов. Применяется: а) при LLM-fallback; б) к LLM-сигнатуре всегда — чтобы близкие формулировки LLM сводились к одной канонической форме.

### 7.5. Группировка однотипных ошибок

Отдельная таблица групп не нужна — группировка это SQL-запрос по `signature`:

```sql
SELECT signature, COUNT(*) AS cnt, MAX(severity) AS max_sev,
       MAX(ts) AS last_ts, MIN(ts) AS first_ts
FROM mail_llm_class
WHERE category = 'error'
GROUP BY signature
ORDER BY cnt DESC;
```

Письма «Ошибка 123 в /var/log/x: таймаут 30 с» и «Ошибка 456 в /var/log/y: таймаут 20 с» (разные ID, пути, числа) дают одинаковую сигнатуру `ошибка {num} в {path}: таймаут {num} с` и попадают в одну группу.

## 8. Регламент выполнения шагов

Как в PLAN.md:

1. Написать код шага (только файлы, перечисленные в шаге).
2. Написать тесты шага.
3. Запустить `python -m pytest` — должны проходить ВСЕ тесты, включая 112 существующих.
4. Коммит в ветку `feature/web-ui` с сообщением «Шаг N: краткое описание».
5. В этом файле: отметить `[x]` выполненные пункты, сменить статус шага, добавить запись в раздел 12 «Журнал выполнения».
6. Слияние `feature/web-ui` в `main` — после приёмки Шага 10.

Статусы шагов: НЕ НАЧАТ / В РАБОТЕ / ВЫПОЛНЕН.

Правка плана по ходу работ — коммит с префиксом `docs(plan-ui):`.

## 9. Шаги работ

### Шаг 0. Планирование — статус: ВЫПОЛНЕН

Цель: зафиксировать подробный план до начала кодинга.

- [x] Разбить задание на шаги 0–10.
- [x] Описать требования, технологии, структуру, конфигурацию, схему БД, LLM-подход.
- [x] Опубликовать plan_ui.md в новой ветке feature/web-ui.

Приёмка: файл доступен в ветке `feature/web-ui` (https://github.com/ShadoVolf/P_Mail_Server_console/blob/feature/web-ui/plan_ui.md) и соответствует постановке задачи.

### Шаг 1. Каркас веб-приложения — статус: ВЫПОЛНЕН

Цель: FastAPI-приложение, раздача статики, запуск вместе с serve.

Состав работ:

- [x] requirements.txt: + fastapi, uvicorn; requirements-dev.txt: + httpx.
- [x] config.py: новые секции webui / database / llm / archive со значениями по умолчанию и валидацией (порт 1–65535, таймауты > 0 и т.п.); старый конфиг без новых секций — валиден.
- [x] .gitignore: + config.json, archives/.
- [x] config.example.json: + примеры новых секций (секреты — плейсхолдеры).
- [x] mail_server/webapp.py: `create_app(...)` — FastAPI; `StaticFiles` на `/static`; маршрут `GET /api/health` -> {status: "ok", version, uptime}.
- [x] main.py (`serve`): при `webui.enabled` запуск uvicorn-сервера (host/port из webui) по образцу запуска POP3-сервера, строка `web listening on 127.0.0.1:8080` в консоль (ASCII).
- [x] static/: index.html-заглушка «P Mail Server UI», пустые app.js / ws.js / style.css.

Тесты (tests/test_webui_app.py):

- [x] GET /api/health возвращает 200 и status ok (httpx ASGITransport, без порта);
- [x] /static/index.html отдаётся (200, text/html);
- [x] старый конфиг без новых секций загружается (все секции по умолчанию);
- [x] невалидная секция webui (порт 70000) — ConfigError;
- [x] serve без webui.enabled не поднимает веб-порт (поведение старых тестов не изменилось).

Приёмка: `python -m pytest` зелёный (все старые + новые); serve с webui.enabled печатает web listening и отдаёт index.html в браузере.

### Шаг 2. Журнал работы сервера в БД — mail_server/db_log.py — статус: ВЫПОЛНЕН

Цель: события работы и ошибки сервера пишутся в новую таблицу `mail_server_log`.

Состав работ:

- [x] db_log.py: `DbLogger(url, enabled)`: engine = `create_engine(url, pool_pre_ping=True)`.
- [x] `ensure_tables()`: создание обеих таблиц (CREATE TABLE IF NOT EXISTS, метаданные SQLAlchemy — DDL раздела 5).
- [x] `log_event(level, component, event, details)`: внутренняя очередь + фоновый writer (батчевая запись раз в `database.write_interval_seconds`); переполнение очереди (>10000) — пропуск + счётчик dropped.
- [x] Перехват событий: в console.py добавляется опциональный sink (`set_sink(callback)`) — все log/warn/err дублируются в DbLogger; ASCII-вывод не меняется.
- [x] Деградация: БД недоступна при старте или в работе — WARN в консоль не чаще раза в 60 с, счётчик пропущенных событий, сервер продолжает работать.
- [x] tools/create_tables.sql: DDL обеих таблиц для ручного создания.
- [x] События serve (started/stopped) логируются при database.enabled.

Тесты (tests/test_webui_db.py; БД — sqlite in-memory вместо MySQL):

- [x] log_event пишет строку с корректными level/component/event;
- [x] ensure_tables создаёт обе таблицы;
- [x] очередь + батч: 50 событий записываются пакетом;
- [x] недоступный url — исключений наружу нет, сервер работает (счётчик dropped растёт);
- [x] события console.log попадают в БД через sink.

Приёмка: pytest зелёный; при database.enabled и реальной БД (MES1/coordinator) в таблице появляются строки serve started / smtp listening.

### Шаг 3. API управления сервером — supervisor + маршруты — статус: ВЫПОЛНЕН

Цель: статус, запуск, остановка SMTP/POP3 из браузера.

Состав работ:

- [x] mail_server/supervisor.py: `ServerSupervisor(smtp, pop3)`: состояния STOPPED / STARTING / RUNNING / STOPPING; `start()` — SMTPServer.start + POP3Server.start (ошибка — откат и понятное сообщение); `stop()` — обратный порядок; все переходы — в DbLogger и консоль.
- [x] `GET /api/status` -> {smtp: {running, host, port}, pop3: {running, host, port}, uptime, mailboxes: N, storage: {root, mailboxes: [{login, letters, bytes}]}}.
- [x] `POST /api/server/start`, `POST /api/server/stop` — с логированием (component=web); занятый порт -> 409 с текстом ошибки.
- [x] `GET /api/logs?limit=500&level=&component=&since=` — последние события из mail_server_log.
- [x] WebSocket `/ws/logs` — поток событий (JSON {ts, level, component, event, details}); источник — sink DbLogger и консоль.
- [x] Повторный start при RUNNING / stop при STOPPED — 409.

Тесты (tests/test_webui_server.py):

- [x] статус до старта: running=false;
- [x] POST start -> порты реально слушаются; статус running=true; POST stop -> порты закрыты;
- [x] повторный start -> 409; занятый порт -> 409 с сообщением;
- [x] GET /api/logs возвращает события из тестовой БД;
- [x] WebSocket получает событие в течение секунды после действия.

Приёмка: curl-запросы start/stop реально поднимают и опускают SMTP/POP3; события видны в БД.

### Шаг 4. API конфигурации — статус: ВЫПОЛНЕН

Цель: просмотр и изменение настроек из браузера.

Состав работ:

- [x] `GET /api/settings` -> текущие settings + webui/database/llm/archive (секреты маскируются: `***`).
- [x] `PUT /api/settings` -> та же валидация, что в config.py; атомарная запись config.json (tmp + rename, threading.Lock); при ошибке валидации — 400 с текстом.
- [x] `POST /api/config/reload` — перечитать config.json с диска; ящики применяются к SMTP/POP3 сразу; изменение портов/веб-порта — только после рестарта (в ответе поле `requires_restart` со списком полей).
- [x] Изменения логируются (event=config_saved; в details — только имена изменённых полей, без значений секретов).

Тесты (tests/test_webui_settings.py):

- [x] GET возвращает текущие настройки; пароли/секреты маскированы;
- [x] PUT с корректными значениями: файл перезаписан, значения применились, SMTP/POP3 видят новые ящики без рестарта;
- [x] PUT с портом 70000 -> 400; битый JSON -> 400;
- [x] reload после ручной правки файла подхватывает изменения;
- [x] изменение паролей ящиков не отражается в логах значениями (в details только имена полей).

Приёмка: смена pop3_auth_required через API видна без рестарта сервера.

### Шаг 5. API почтовых ящиков — статус: ВЫПОЛНЕН

Цель: список, добавление, удаление ящиков из браузера.

Состав работ:

- [x] `GET /api/mailboxes` -> [{login, domain, has_password, letters, bytes}] — пароли не отдаются.
- [x] `POST /api/mailboxes` {login, password, domain} — валидация по правилам config.py (допустимые символы, повторы, регистр); запись в config.json; создание каталога ящика; лог (event=mailbox_added).
- [x] `DELETE /api/mailboxes/{login}?archive=true` — перед удалением создаётся ZIP этого ящика (archiver, Шаг 6), затем удаляются письма и ящик из config.json; `archive=false` — требует в теле `{confirm: "DELETE"}`.
- [x] Логирование обоих вариантов; удаление каталога — только внутри storage_root (защита path traversal, как в storage.py).

Тесты (tests/test_webui_mailboxes.py):

- [x] добавление: ящик в config.json, каталог создан, письмо доставляется сразу;
- [x] дубликат логина (в другом регистре) -> 400;
- [x] недопустимый логин («a/b», «..», «a b») -> 400;
- [x] удаление с archive=true: ZIP существует и содержит письма; письма удалены; ящика нет в config.json;
- [x] удаление с archive=false без confirm -> 400.

Приёмка: ящик, добавленный из браузера, сразу принимает письма без перезапуска serve.

### Шаг 6. Архивация ZIP — mail_server/archiver.py — статус: ВЫПОЛНЕН

Цель: ZIP-архивы содержимого ящиков и доступ к ним из браузера.

Состав работ:

- [x] archiver.py: `create_archive(root, mailbox=None|"all", since=None, until=None)` -> путь к ZIP вида `archive_<mailbox|all>_<ГГГГММДД_ЧЧММСС>.zip`; внутри — файлы `<uid>.eml` + `manifest.json` (uid, размер, From, To, Subject, Date каждого письма).
- [x] `POST /api/archives` {mailbox, since, until, delete_source} — создание; лог (event=archive_created; детали: ящик, писем, байт).
- [x] `GET /api/archives` — список (имя, размер, писем, дата создания — из manifest).
- [x] `GET /api/archives/{name}` — скачивание ZIP (FileResponse, Content-Disposition: attachment).
- [x] `DELETE /api/archives/{name}` — удаление файла (имя проверяется на path traversal).
- [x] Автоархивация: фоновая задача по расписанию `archive.auto_daily_time` — архивация новых писем с момента последнего архива; лог.
- [x] Retention: при старте serve — удаление архивов старше `archive.retention_days`; лог.
- [x] `delete_source=true`: после успешного создания ZIP письма удаляются из ящика (через storage.delete_messages, как POP3 DELE + QUIT).

Тесты (tests/test_webui_archives.py):

- [x] создание архива ящика: ZIP существует, `zipfile.is_zipfile` истинно; manifest.json соответствует письмам;
- [x] архив за период (since/until) содержит только письма периода;
- [x] скачивание: байты ответа = байты файла;
- [x] удаление архива; имя «../x» -> 404;
- [x] delete_source=true: письма удалены из хранилища, в ZIP все письма;
- [x] автоархив и retention: создаются лог-события.

Приёмка: из браузера создаётся ZIP, скачивается и открывается штатным архиватором; письма можно удалить с сохранением копии.

### Шаг 7. LLM-классификация — mail_server/llm.py — статус: ВЫПОЛНЕН

Цель: каждое входящее письмо получает категорию и критичность.

Состав работ:

- [x] llm.py: `LlmClient(base_url, api_key, model, timeout)` — POST `<base_url>/chat/completions` (OpenAI-совместимый формат); сетевые ошибки — 2 повтора; таймаут.
- [x] `classify(text) -> dict` — промпт раздела 7.2; JSON-парсинг ответа; невалидный JSON — повтор с напоминанием, затем unknown.
- [x] Пост-обработка сигнатуры regex-нормализатором (7.4).
- [x] Hook приёма: smtp_server.handle_DATA после сохранения — (uid, mailbox, текст) в `asyncio.Queue`; воркер-задача обрабатывает очередь; SMTP-ответ 250 клиенту выдаётся сразу (доставка не ждёт LLM).
- [x] Запись результата в mail_llm_class (uid, mailbox, category, severity, signature, summary, model).
- [x] `POST /api/llm/reclassify` {mailbox, since} — повторная классификация старых/неудачных писем (например, unknown).
- [x] `GET /api/llm/stats?since=&until=` — счётчики по категориям, средняя и максимальная критичность, число unknown.
- [x] `llm.enabled=false` — очередь и воркер не создаются.
- [x] События classify_ok / classify_fail в mail_server_log (component=llm).

Тесты (tests/test_webui_llm.py; LLM — mock-сервер на свободном локальном порту):

- [x] письмо через SMTP -> запись в mail_llm_class (категория, критичность, сигнатура);
- [x] mock возвращает невалидный JSON -> после повторов запись category=unknown, сигнатура regex;
- [x] mock недоступен -> classify_fail в журнале; письмо доставлено;
- [x] доставка не блокируется: SMTP 250 зафиксирован раньше записи LLM;
- [x] llm.enabled=false: записей в mail_llm_class нет, доставка работает;
- [x] /api/llm/stats возвращает счётчики тестовых записей.

Приёмка: с настроенным base_url входящее письмо получает категорию и критичность; недоступность LLM не влияет на доставку.

### Шаг 8. Сигнатуры и группировка однотипных ошибок — статус: ВЫПОЛНЕН

Цель: группировка однотипных ошибок с разными ID / датами / путями.

Состав работ:

- [x] Regex-нормализатор (7.4) — отдельная функция в llm.py: даты, числа, GUID, пути, IP -> плейсхолдеры; регистр, пробелы, обрезка до 255.
- [x] Сигнатура LLM всегда прогоняется через нормализатор (стабилизация групп).
- [x] `GET /api/llm/groups?since=&until=&category=error&min_count=` — GROUP BY signature: {signature, count, max_severity, last_ts, first_ts, sample_subject}.
- [x] `GET /api/llm/messages?category=&severity_min=&mailbox=&signature=` — список писем с классификацией (uid, тема, категория, критичность, время).
- [x] Фильтр severity_min — «показать только важное».

Тесты (tests/test_webui_groups.py):

- [x] письма «Ошибка 123 в /var/log/x: таймаут 30 с» и «Ошибка 456 в /var/log/y: таймаут 20 с» (разные ID/пути/числа) — одна группа (одинаковая сигнатура);
- [x] письма с разными текстами — разные группы;
- [x] severity_min фильтрует;
- [x] count / max_severity / last_ts в группе корректны.

Приёмка: GET /api/llm/groups показывает одну группу для серии однотипных писем с разными ID и путями.

### Шаг 9. Веб-интерфейс на JS — static/ — статус: ВЫПОЛНЕН

Цель: страницы для всех функций в браузере. Vanilla JS: одна index.html с hash-роутингом (#/status, #/settings, #/mailboxes, #/archives, #/logs, #/llm), app.js — логика и fetch-обёртка (ошибки — уведомления), ws.js — WebSocket с автопереподключением, style.css — светлая тема без фреймворков.

Состав работ:

- [x] Страница «Статус»: индикаторы SMTP/POP3 (running/stopped), кнопки Запуск / Остановка (с подтверждением), uptime, число ящиков, живая консоль логов (ws, фильтр уровня), автообновление статуса раз в 5 с.
- [x] Страница «Настройки»: формы settings + webui/database/llm/archive (секреты — поля типа password), кнопка Сохранить (PUT), кнопка Перезагрузить из файла (POST reload), подсказка requires_restart.
- [x] Страница «Ящики»: таблица (login, домен, пароль есть/нет, писем, байт); форма добавления (валидация символов на клиенте + сервер); удаление — диалог: «архивировать и удалить» / «удалить без архива» (подтверждение вводом логина).
- [x] Страница «Архивы»: форма создания (ящик / все, период since/until, delete_source); таблица архивов (имя, писем, размер, дата); кнопки скачать, удалить; статус автоархивации и retention.
- [x] Страница «Журнал»: таблица mail_server_log с фильтрами (уровень, компонент, период) и пагинацией.
- [x] Страница «LLM-аналитика»: карточки категорий с счётчиками; таблица групп сигнатур (сигнатура, count, макс. критичность, последнее появление) с цветовой шкалой критичности (5 — красный, 0 — серый); клик по группе — список писем; фильтр severity_min; кнопка «реклассифицировать unknown».
- [x] app.js: fetch-обёртка (X-Admin-Token, ошибки — уведомление).
- [x] Все действия из UI уже логируются на уровне API (component=web).
- [x] Никаких внешних CDN и шрифтов — всё локально.

Тесты: автоматические тесты API уже покрыты (Шаги 3–8); фронтенд проверяется по ручному чек-листу в README.

- [ ] Ручной чек-лист README: все 6 страниц открываются; все действия выполняются; в консоли браузера нет ошибок; ws-логи обновляются без перезагрузки.

Приёмка: все функции постановки выполняются из браузера без правки файлов на сервере.

### Шаг 10. Сквозные тесты, README, финальная приёмка — статус: В РАБОТЕ (pytest локально зелёный, README добавлен; остаётся ручная приёмка по разделу 10)

Состав работ:

- [x] tests/test_webui_e2e.py — полный сценарий на реальных процессах (serve с webui; БД — тестовый sqlite; LLM — mock):
  - [x] /api/health -> ok; статус stopped -> POST start -> running;
  - [x] CLI send письма в новый ящик, добавленный через API; письмо видно в /api/mailboxes; SMTP 250 зафиксирован раньше записи LLM (доставка не ждала LLM);
  - [x] два однотипных письма с разными ID/датами/путями -> одна группа в /api/llm/groups;
  - [x] создание и скачивание ZIP через API (байты совпадают); удаление ящика с архивом;
  - [x] POST stop -> порты закрыты; в mail_server_log есть события всего сценария (serve started, message_saved, llm classify_ok, archive_created, mailbox_deleted, server_stop);
  - [x] WebSocket получил ключевые события.
- [x] README.md: раздел «Веб-интерфейс» — включение, страницы, X-Admin-Token, настройка БД (MES1:3306/coordinator; источник строки — DashBoard_New/Options.py), настройка LLM (base_url/model), архивация, автоархив, retention, ограничение «без TLS — только локально», ручной чек-лист Шага 9.
- [ ] Финальная проверка: `python -m pytest` — все тести (112 старых + новые); ручной прогон чек-листа; все пункты разделов 9 и 10 отмечены [x].

Приёмка: полный сценарий «старт из браузера -> письмо -> классификация LLM -> группа -> архив -> удаление ящика -> остановка» проходит; README достаточен.

## 10. Итоговая приёмка плана (весь объём)

- [x] `python -m pytest` — все тесты зелёные, включая 112 исходных;
- [ ] запуск и остановка сервера из браузера;
- [ ] просмотр и изменение конфигурации из браузера;
- [ ] добавление и удаление ящиков пользователей из браузера;
- [ ] архивация содержимого ящиков в ZIP и доступ к архивам из браузера;
- [ ] LLM-классификация входящих писем: ошибка / предупреждение / штатный отчёт / мусор + критичность 0–5;
- [ ] группировка однотипных ошибок: письма с разными ID, датами и путями попадают в одну группу;
- [ ] подробное логирование работы и ошибок в БД: новая таблица mail_server_log (MES1:3306/coordinator);
- [ ] деградация без падения: LLM или БД недоступны — сервер доставляет письма как раньше;
- [ ] консольный режим serve/send/fetch не изменился; консоль — только ASCII.

## 11. Риски и принятые решения

| Риск | Решение |
|---|---|
| LLM недоступен, отвечает медленно или невалидным JSON | очередь + таймаут + 2 повтора; category=unknown + regex-сигнатура; POST /api/llm/reclassify |
| LLM возвращает разные сигнатуры для похожих писем | LLM-сигнатура всегда прогоняется через regex-нормализатор |
| Доставка писем зависит от LLM/БД | LLM и запись в БД — фоновые задачи через очереди; SMTP 250 выдаётся сразу |
| Конкурентная правка config.json (UI + вручную) | атомарная запись tmp+rename, threading.Lock, POST /api/config/reload |
| БД недоступна | деградация: WARN не чаще раза в 60 с, счётчик dropped, сервер работает |
| Занятые порты в тестах | свободные порты (порт 0/подбор), как в существующих тестах |
| Утечка секретов в репозиторий | config.json и archives/ в .gitignore; секреты только в локальном конфиге; в API — маскировка |
| Большие ящики при архивации | архивы по одному ящику и за период; автоархив инкрементальный за сутки |
| Безопасность веб-интерфейса | слушает 127.0.0.1 по умолчанию; X-Admin-Token; без CORS/CDN/TLS (локальный учебный сервер) |
| Разные диалекты SQL (MySQL в проде, sqlite в тестах) | таблицы создаются метаданными SQLAlchemy; канонический MySQL DDL — tools/create_tables.sql |

## 12. Журнал выполнения

| Дата | Шаг | Что сделано | Проверка |
|---|---|---|---|
| 2026-12-05 | 0 | Составлен план веб-интерфейса; plan_ui.md опубликован в новой ветке feature/web-ui | Файл доступен в ветке; план соответствует постановке задачи |
| 2026-12-05 | 1-10 | Реализованы модули backend (config, console, db_log, supervisor, archiver, llm, webapp, main), тёмный UI static/, tools/create_tables.sql, README и тесты tests/test_webui_*.py | Синтаксис Python проверен (py_compile); требуется локальный запуск pytest |
| 2026-12-05 | 1-10 | Ветка дополнена из архива реализации: static/app.js (Шаг 9), README.md — раздел «Веб-интерфейс» (Шаг 10), plan_ui.md — отметки шагов; main.py и .gitignore оставлены в исправленной версии c6ae622 | Локальная проверка: pytest — 126 passed (112 исходных + 14 webui); живой прогон serve с webui (sqlite) — 16/16: health, статика, start/stop, ящики, журнал, SIGTERM; падений нет |
| 2026-12-05 | 9-10 | Дописаны сквозные, модульные и UI-тесты (WebSocket /ws/logs, mock LLM HTTP, busy-port rollback, retention ZIP, static UI JS/DOM, React UI E2E); исправлен call_soon_threadsafe в LlmWorker.enqueue | npm test (12/12 passed: 9 unit + 1 full-stack E2E + 2 UI/static DOM); py_compile (mail_server/*.py, tests/*.py) OK |

Новые записи добавляются после каждого завершённого шага.
