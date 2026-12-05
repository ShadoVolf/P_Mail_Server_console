# P_Mail_Server_console

Простой учебный почтовый сервер на Python: приём писем по SMTP, выдача писем по POP3, хранение в файлах `.eml` и консольные клиенты для отправки и получения. Сервер предназначен для локального использования и тестов: пересылки писем на внешние серверы нет, TLS не поддерживается.

Возможности:

- приём писем по SMTP (aiosmtpd): AUTH PLAIN и AUTH LOGIN, локальная доставка в ящики из конфигурации, релей запрещён;
- выдача писем по POP3 (RFC 1939, собственная реализация на asyncio): STAT, LIST, UIDL, RETR, TOP, DELE, RSET, NOOP, QUIT;
- два режима доступа: без пароля и с паролем (поддерживается и смешанный режим);
- ящики добавляются правкой config.json, без изменения кода;
- весь вывод в консоль — только ASCII-символы: не-ASCII данные (например, тема письма на русском) экранируются, пароли никогда не печатаются.

## Требования

- Python 3.10 или новее (проверено на Python 3.12);
- aiosmtpd (ставится из requirements.txt).

## Установка

```bash
git clone https://github.com/ShadoVolf/P_Mail_Server_console.git
cd P_Mail_Server_console
python -m pip install -r requirements.txt
```

## Конфигурация

Конфигурация хранится в `config.json` (в репозитории есть пример `config.example.json`):

```bash
cp config.example.json config.json
```

Формат файла:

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

### Секция settings

| Параметр | По умолчанию | Описание |
|---|---|---|
| `smtp_host` | `127.0.0.1` | адрес, на котором слушает SMTP-сервер |
| `smtp_port` | `8025` | порт SMTP-сервера (1-65535) |
| `pop3_host` | `127.0.0.1` | адрес, на котором слушает POP3-сервер |
| `pop3_port` | `8110` | порт POP3-сервера (1-65535) |
| `smtp_auth_required` | `true` | `true` — SMTP требует AUTH перед отправкой; `false` — принимает письма без пароля |
| `pop3_auth_required` | `true` | `true` — POP3 пускает только с паролем ящика; `false` — без проверки пароля |
| `storage_root` | `mail_storage` | каталог хранения писем |

### Секция mailboxes

- `login` — имя ящика; допустимы символы `a-z 0-9 . _ -`; регистр не важен (`Alice` и `alice` — один и тот же ящик); повторяющиеся логины запрещены;
- `password` — пароль ящика; пустая строка `""` означает «открытый ящик» без пароля;
- `domain` — домен для адресов вида `login@domain`; по умолчанию `local`.

Любая ошибка в config.json (битый JSON, занятый формат порта, недопустимый логин, повторяющийся ящик) приводит к понятному сообщению и отказу старта — сервер с неверной конфигурацией не запускается.

## Режимы доступа без пароля и с паролем

Доступ управляется на двух уровнях.

Уровень 1 — глобальные флаги в `settings`:

| Флаг | false | true |
|---|---|---|
| `smtp_auth_required` | SMTP принимает письма без AUTH (открытый режим) | перед отправкой обязателен AUTH PLAIN или AUTH LOGIN |
| `pop3_auth_required` | POP3 пускает без проверки пароля | вход только с паролем ящика |

Уровень 2 — пароль конкретного ящика:

- пароль не пустой — при включённой проверке пароль обязателен и должен совпадать точно;
- пароль пустой (`""`) — «открытый» ящик: SMTP AUTH и POP3 PASS принимают любой пароль.

Так поддерживаются все комбинации: полностью открытый сервер (оба флага `false`), полностью закрытый (оба `true`) и смешанный режим (часть ящиков открытых, часть с паролем).

## Запуск сервера

```bash
python -m mail_server serve --config config.json
```

Вывод при старте:

```
[12:00:00] serve: 2 mailbox(es) from config.json
[12:00:00] SMTP listening on 127.0.0.1:8025
[12:00:00] POP3 listening on 127.0.0.1:8110
[12:00:00] serve: press Ctrl+C to stop
```

Остановка: Ctrl+C (SIGINT) или SIGTERM; оба сервера останавливаются корректно, процесс завершается с кодом 0.

## Отправка письма (send)

Без пароля (когда `smtp_auth_required=false`):

```bash
python -m mail_server send --config config.json \
    --from outside@example.com --to alice@example.local \
    --subject "Hello" --body "Text of the letter"
```

С авторизацией (когда `smtp_auth_required=true`):

```bash
python -m mail_server send --config config.json \
    --from outside@example.com --to alice@example.local \
    --subject "Hello" --body "Text of the letter" \
    --user alice --password secret-alice
```

Параметры `--host` и `--port` переопределяют адрес и порт SMTP из config.json. Коды выхода: 0 — письмо принято; 1 — ошибка выполнения (отказ AUTH, неизвестный получатель, сервер недоступен); 2 — ошибка конфигурации.

## Получение писем (fetch)

Скачать и напечатать все письма ящика:

```bash
python -m mail_server fetch --config config.json --user alice --password secret-alice
```

Пример вывода:

```
[12:00:05] POP3 client: connecting to 127.0.0.1:8110
[12:00:05] POP3 client: alice fetched 1 message(s)
[12:00:05] message 1 (229 bytes)
  From: outside@example.com
  To: alice@example.local
  Subject: Hello
  Date: Sat, 05 Dec 2026 12:00:04 -0000
  body:
  Text of the letter
```

Дополнительные параметры:

- `--limit N` — забрать только первые N писем;
- `--top N` — заголовки и первые N строк тела (команда TOP);
- `--delete` — удалить забранные письма с сервера после скачивания;
- `--list-only` — по одной строке на письмо вместо полных текстов.

Пример: забрать два письма и удалить их с сервера:

```bash
python -m mail_server fetch --config config.json \
    --user alice --password secret-alice --limit 2 --delete
```

Коды выхода: 0 — успех (в том числе пустой ящик); 1 — ошибка (неверный пароль, неизвестный ящик); 2 — ошибка конфигурации.

## Хранилище писем

Одно письмо — один файл: `mail_storage/<логин>/<uid>.eml`. Файлы можно смотреть любым почтовым клиентом или текстовым редактором. Удаление писем — только через `fetch --delete` (POP3 DELE + QUIT); простое скачивание письма не удаляет его.

## Тесты

```bash
python -m pip install -r requirements-dev.txt
python -m pytest
```

Набор из 112 тестов покрывает конфигурацию, хранилище, SMTP-сервер, POP3-сервер, клиентов, CLI и сквозной цикл «отправка -> приём» (tests/test_e2e.py запускает настоящий процесс serve и процессы CLI send/fetch).

## Структура проекта

```
mail_server/
    __main__.py     — точка входа: python -m mail_server
    main.py         — CLI: подкоманды serve / send / fetch
    console.py      — единый ASCII-вывод [HH:MM:SS]
    config.py       — загрузка и проверка config.json
    storage.py      — хранилище писем (файлы .eml)
    smtp_server.py  — SMTP-сервер
    pop3_server.py  — POP3-сервер
    clients.py      — консольные клиенты отправки и приёма
tests/
    test_config.py, test_storage.py, test_smtp.py, test_pop3.py,
    test_clients.py, test_cli.py, test_e2e.py
```
