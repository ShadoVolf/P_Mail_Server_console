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

-- ----------------------------------------------------------------------------
-- ВНЕШНИЕ ТАБЛИЦЫ (уже существуют в рабочей БД, сервером не создаются).
-- Используются модулем mail_server/db_users.py:
--   1) первая загрузка / перенос ящиков: логин, домен и пароль берутся из
--      таблицы `пользователи` (Name, morion_email, Email_pass); отсутствующие
--      локально ящики создаются в config.json при старте или кнопкой
--      "Синхронизировать из БД";
--   2) авторизация в веб-консоли: вход по Name или morion_email, пароль
--      сверяется с Password / Email_pass, доступ разрешён только ролям из
--      webui.admin_roles (по умолчанию "администратор"). Роль пользователя
--      хранится в `пользователи`.Role и раскрывается через `users_roles_id`;
--      дополнительная выдача доступа возможна через `users_roles_data`
--      (Status = 1 и Name = имени разрешённой роли).
-- При создании ящика через веб-интерфейс сервер дописывает строку в
-- `пользователи` (Name, Email_pass, morion_email), если есть соединение с БД.
--
-- CREATE TABLE `пользователи` (...) ENGINE=MyISAM CHARACTER SET 'cp1251';
-- CREATE TABLE `users_roles_id` (...) ENGINE=MyISAM CHARACTER SET 'cp1251';
-- CREATE TABLE `users_roles_data` (...) ENGINE=MyISAM CHARACTER SET 'cp1251';
-- CREATE TABLE `user_roles_parameters` (...) ENGINE=MyISAM CHARACTER SET 'cp1251';
-- ----------------------------------------------------------------------------
