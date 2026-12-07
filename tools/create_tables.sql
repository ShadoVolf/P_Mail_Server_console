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

-- Таблица 3: почтовые ящики для загрузки при первом старте / переносе
-- (отдельная таблица, НЕ `пользователи`). Структура:
-- имя ящика (login) / функция (func) / домен (domain) / пароль (password) /
-- описание (description). Создаётся сервером автоматически при первом
-- запуске синхронизации; при отсутствии колонок func/description они
-- добавляются ALTER'ом. Заполнение из `пользователи` выполняется только
-- по запросу (кнопка «Импорт из пользователи», source = import). Ящики,
-- созданные через веб-интерфейс, пишутся сюда же (source = web).
CREATE TABLE IF NOT EXISTS mail_server_mailboxes (
    id          INT AUTO_INCREMENT PRIMARY KEY,
    login       VARCHAR(64)  NOT NULL,               -- имя ящика (уникальный)
    func        VARCHAR(100) NULL,                   -- функция / назначение ящика
    domain      VARCHAR(100) NOT NULL DEFAULT 'example.local',
    password    VARCHAR(64)  NULL,                   -- пароль ящика (NULL = без пароля)
    description VARCHAR(255) NULL,                   -- описание
    email       VARCHAR(150) NULL,                   -- полный адрес login@domain
    enabled     TINYINT(1)   NOT NULL DEFAULT 1,     -- 0 = пропускается при загрузке
    created_at  DATETIME     NULL,
    source      VARCHAR(16)  NULL DEFAULT 'web',     -- web | import
    UNIQUE KEY uq_msbox_login (login)
) ENGINE=MyISAM DEFAULT CHARSET=cp1251;

-- Миграция уже существующей таблицы (выполнять вручную, если сервер
-- запускается со старой вершины кода; сам сервер добавляет колонки
-- автоматически при синхронизации — ошибки "Duplicate column" означают,
-- что колонки уже есть):
-- ALTER TABLE mail_server_mailboxes ADD COLUMN func        VARCHAR(100) NULL;
-- ALTER TABLE mail_server_mailboxes ADD COLUMN description VARCHAR(255) NULL;

-- ----------------------------------------------------------------------------
-- ВНЕШНИЕ ТАБЛИЦЫ (уже существуют в рабочей БД, сервером не создаются).
-- Используются модулем mail_server/db_users.py:
--   1) первая загрузка / перенос ящиков: логин, домен и пароль берутся из
--      таблицы `пользователи` (Name, morion_email, Email_pass); отсутствующие
--      локально ящики создаются в config.json при старте или кнопкой
--      "Синхронизировать из БД";
--   2) авторизация в веб-консоли: вход по Name или morion_email, пароль
--      сверяется с Password / Email_pass. Роль пользователя хранится в
--      `пользователи`.Role и раскрывается через `users_roles_id`. Доступ
--      разрешён: (а) ролям с именем "Администратор" в users_roles_id,
--      (б) всем пользователям, чья роль имеет строку в users_roles_data
--      с Name = "P_Mail_Server" и Status = 1 (сравнение без учёта регистра);
--   2) заполнение таблицы mail_server_mailboxes из `пользователи`
--      выполняется только по явному запросу (POST /api/mailboxes/import-users,
--      кнопка «Импорт из пользователи»: Name, morion_email, Email_pass);
--
-- CREATE TABLE `пользователи` (...) ENGINE=MyISAM CHARACTER SET 'cp1251';
-- CREATE TABLE `users_roles_id` (...) ENGINE=MyISAM CHARACTER SET 'cp1251';
-- CREATE TABLE `users_roles_data` (...) ENGINE=MyISAM CHARACTER SET 'cp1251';
-- CREATE TABLE `user_roles_parameters` (...) ENGINE=MyISAM CHARACTER SET 'cp1251';
-- ----------------------------------------------------------------------------
