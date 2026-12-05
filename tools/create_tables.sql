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
