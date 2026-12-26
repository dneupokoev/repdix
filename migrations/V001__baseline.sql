-- V001__baseline.sql
-- Базовая схема БД телеметрии db_repdix (снимок на 2026-12-08): пять
-- таблиц turns, faq_examples, turn_feedback, faq_actions, sql_errors —
-- копия DDL из app/core/telemetry.py (_SCHEMAS), актуального на момент
-- введения версионированных миграций (db_migrate.py).
--
-- Идемпотентна (CREATE TABLE IF NOT EXISTS): на уже существующих БД
-- (dev/prod, где таблицы созданы TelemetryStore.start()) — no-op,
-- фиксируется только отметка в журнале schema_migrations. Служебная
-- таблица журнала schema_migrations создаётся самим раннером и в
-- baseline не входит.
--
-- ВАЖНО:
--   * после применения файл НЕ редактировать — checksum фиксируется в
--     schema_migrations, расхождение есть ошибка раннера;
--   * новые изменения схемы — отдельными миграциями V002+
--     (заготовка: db_migrate.py --new "описание"); DDL в app/core/
--     telemetry.py обновляется параллельно (источник схемы для свежих
--     установок, где таблицы создаёт start()).

CREATE TABLE IF NOT EXISTS turns (
    uid BIGINT UNSIGNED NOT NULL COMMENT 'UID записи = UID хода (app/core/uid_gen.py: unix-время в 1/100 с × 10**6 + счётчик; связь с audit.log и turn_feedback.turn_uid)',
    ts DATETIME(6) NOT NULL COMMENT 'Метка времени хода (локальное время, микросекунды)',
    user_id BIGINT NOT NULL COMMENT 'ID пользователя на платформе источника (str -> int на границе записи)',
    chat_id BIGINT NOT NULL COMMENT 'ID чата (отрицательный для групповых переписок)',
    platform VARCHAR(16) NULL COMMENT 'Источник хода: адаптер мессенджера (telegram/cli/...); NULL — история до введения колонки',
    bot_id VARCHAR(64) NULL COMMENT 'Инстанс внутри канала: @username Telegram-бота (getMe); NULL — CLI/не определён/история',
    model VARCHAR(128) NULL COMMENT 'Использованная модель (фактическое имя model_name из models.yaml, а не алиас конфигурации; для команд — algorithm (command))',
    question MEDIUMTEXT NULL COMMENT 'Полный текст вопроса пользователя (без обрезки)',
    question_norm CHAR(64) NULL COMMENT 'sha256-хеш нормализованного текста вопроса (app/core/faq_report.py: question_norm_key); ключ дешёвого GROUP BY; NULL — история не заполнена (backfill_question_norm.py)',
    question_norm_ver SMALLINT UNSIGNED NULL COMMENT 'Версия правил нормализации (faq_report.NORMALIZATION_VERSION), по которой вычислен question_norm; NULL — история не заполнена (backfill_question_norm.py)',
    answer MEDIUMTEXT NULL COMMENT 'Полный текст ответа бота (итоговый ответ за ход)',
    answer_status VARCHAR(16) NULL COMMENT 'Статус ответа: ok / failed / truncated',
    steps_used INT UNSIGNED NULL COMMENT 'Число шагов Agent Loop за ход',
    sql_count INT UNSIGNED NULL COMMENT 'Число выполненных за ход SQL-запросов',
    prompt_tokens INT UNSIGNED NULL COMMENT 'Токены промпта (сумма usage по всем вызовам LLM за ход)',
    completion_tokens INT UNSIGNED NULL COMMENT 'Токены ответа (сумма usage по всем вызовам LLM за ход)',
    total_tokens INT UNSIGNED NULL COMMENT 'Всего токенов за ход (сумма usage по всем вызовам LLM за ход)',
    duration_sec DOUBLE NULL COMMENT 'Длительность обработки хода в секундах',
    sqls MEDIUMTEXT NULL COMMENT 'JSON-список SQL, выполненных за ход (источник проверенного SQL для /faq approve)',
    PRIMARY KEY (uid),
    KEY idx_turns_ts (ts),
    KEY idx_turns_user_id (user_id),
    KEY idx_turns_model (model),
    KEY idx_turns_question_norm (question_norm)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='Журнал ходов диалога (внутренняя телеметрия repdix): вопрос, статус ответа, метрики, токены и SQL за ход; uid записи = uid хода; источник отчётов /faq';

CREATE TABLE IF NOT EXISTS faq_examples (
    uid BIGINT UNSIGNED NOT NULL COMMENT 'UID примера (app/core/uid_gen.py; суррогатный id AUTO_INCREMENT не используется)',
    question VARCHAR(1024) NOT NULL COMMENT 'Вопрос (утверждён админом из отчёта /faq)',
    sql_text MEDIUMTEXT NOT NULL COMMENT 'Проверенный SQL хода (последний SQL одобрённого хода)',
    created_at DATETIME(6) NOT NULL COMMENT 'Метка утверждения примера (локальное время)',
    approved_by VARCHAR(64) NULL COMMENT 'ID администратора, одобрившего пример (user_id)',
    source_ts DATETIME(6) NULL COMMENT 'Метка исходного хода в телеметрии (связь с turns.ts)',
    PRIMARY KEY (uid)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='Курируемые FAQ-примеры "вопрос -> проверенный SQL": источник инъекции в промпт LLM (/faq approve); перенесены из Redis (repdix:faq), чтобы курируемые данные не гибли при вытеснении памяти';

CREATE TABLE IF NOT EXISTS turn_feedback (
    uid BIGINT UNSIGNED NOT NULL COMMENT 'UID записи оценки (app/core/uid_gen.py; суррогатный id AUTO_INCREMENT не используется)',
    ts DATETIME(6) NOT NULL COMMENT 'Метка времени оценки (локальное время, микросекунды)',
    turn_uid BIGINT UNSIGNED NULL COMMENT 'Оцениваемый ход (ссылка на turns.uid; NULL — исходный ход утерян при миграции)',
    user_id BIGINT NOT NULL COMMENT 'ID пользователя, поставившего оценку (конвертация str -> int на границе записи)',
    chat_id BIGINT NOT NULL COMMENT 'ID чата (отрицательный для групповых переписок)',
    model VARCHAR(128) NULL COMMENT 'Модель хода (дубль из turns: аналитика по моделям без JOIN)',
    question_preview VARCHAR(512) NULL COMMENT 'Превью вопроса (краткое саммари оценки для отчётов без JOIN)',
    rating VARCHAR(8) NOT NULL COMMENT 'Оценка ответа: up (лайк) / down (дизлайк)',
    comment MEDIUMTEXT NULL COMMENT 'Комментарий пользователя об ответе (необязательный, заполняется после оценки)',
    PRIMARY KEY (uid),
    UNIQUE KEY uq_feedback_turn_user (turn_uid, user_id),
    KEY idx_feedback_ts (ts),
    KEY idx_feedback_rating (rating),
    KEY idx_feedback_model (model)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='Оценки ответов бота (лайк/дизлайк) с комментариями: анализ качества и отчёт /feedback в разрезе моделей; ссылки на ходы — через turn_uid';

CREATE TABLE IF NOT EXISTS faq_actions (
    uid BIGINT UNSIGNED NOT NULL COMMENT 'UID записи (app/core/uid_gen.py; суррогатный id AUTO_INCREMENT не используется)',
    ts DATETIME(6) NOT NULL COMMENT 'Метка времени действия (локальное время, микросекунды)',
    action VARCHAR(32) NOT NULL COMMENT 'Тип действия: approve (одобрение группы из отчёта /faq) / merge (ручное объединение групп) / split (ручное разъединение групп) / match_miss (промах лексического матчинга: overlap ниже порога, но вопрос тот же) / match_false_positive (ложное срабатывание: overlap выше порога, но вопрос другой)',
    actor_id BIGINT UNSIGNED NULL COMMENT 'user_id админа, выполнившего действие (NULL — автоматическое событие матчинга)',
    turn_uid BIGINT UNSIGNED NULL COMMENT 'Ход телеметрии, породивший действие (ссылка на turns.uid; NULL — не привязано/история утеряна)',
    group_index SMALLINT UNSIGNED NULL COMMENT 'Номер группы в отчёте /faq (1-based; NULL — действие не привязано к группе)',
    question MEDIUMTEXT NULL COMMENT 'Текст вопроса (контекст: о каких вопросах/группах шла речь)',
    question_norm CHAR(64) NULL COMMENT 'Ключ нормализованного вопроса (faq_report.question_norm_key; те же правила, что у turns.question_norm)',
    candidate_question MEDIUMTEXT NULL COMMENT 'Текст вопроса кандидата FAQ-примера (для событий матчинга: промах/ложное срабатывание)',
    candidate_uid BIGINT UNSIGNED NULL COMMENT 'UID строки faq_examples кандидата (ссылка на faq_examples.uid)',
    overlap DOUBLE NULL COMMENT 'Overlap coefficient сработавшего кандидата (события матчинга)',
    threshold DOUBLE NULL COMMENT 'Порог, относительно которого интерпретируется overlap (faq_store._MIN_SIMILARITY)',
    details MEDIUMTEXT NULL COMMENT 'Дополнительный контекст (JSON): например, список объединяемых групп; updated/source_ts для approve',
    PRIMARY KEY (uid),
    KEY idx_faq_actions_action (action),
    KEY idx_faq_actions_ts (ts),
    KEY idx_faq_actions_turn_uid (turn_uid)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='Журнал действий по /faq и разметка матчинга: approve/merge/split групп и метки похожести/непохожести вопросов; единственный сигнал о том, какие пары люди считают похожими';

CREATE TABLE IF NOT EXISTS sql_errors (
    uid BIGINT UNSIGNED NOT NULL COMMENT 'UID записи (app/core/uid_gen.py; суррогатный id AUTO_INCREMENT не используется)',
    ts DATETIME(6) NOT NULL COMMENT 'Метка времени события (локальное время, микросекунды)',
    turn_uid BIGINT UNSIGNED NULL COMMENT 'Ход телеметрии, породивший ошибку (ссылка на turns.uid; NULL — не привязано/история утеряна)',
    user_id BIGINT NULL COMMENT 'ID пользователя на платформе источника (str -> int на границе записи)',
    chat_id BIGINT NULL COMMENT 'ID чата (отрицательный для групповых переписок)',
    platform VARCHAR(16) NULL COMMENT 'Источник хода: адаптер мессенджера (telegram/cli/...); NULL — не определён',
    bot_id VARCHAR(64) NULL COMMENT 'Инстанс внутри канала: @username Telegram-бота; NULL — CLI/не определён',
    model VARCHAR(128) NULL COMMENT 'Модель хода (фактическое имя model_name из models.yaml; для команд — algorithm (command))',
    db_name VARCHAR(64) NULL COMMENT 'Целевая БД, в которой выполнялся запрос',
    source VARCHAR(16) NOT NULL COMMENT 'Источник запроса: llm (tool_call agent loop) / manual (команда /sql)',
    step SMALLINT UNSIGNED NULL COMMENT 'Номер шага Agent Loop на момент ошибки; NULL — ручной /sql (вне цикла) или неизвестен',
    sql_text MEDIUMTEXT NULL COMMENT 'Текст упавшего SQL (кап на стороне записи)',
    error_type VARCHAR(32) NOT NULL COMMENT 'Тип ошибки: timeout (прерван по таймауту: серверный MAX_EXECUTION_TIME/max_statement_time или клиентский wait_for) / db_error (ошибка драйвера/БД, aiomysql.Error) / other (прочие исключения при выполнении SQL)',
    error_text MEDIUMTEXT NULL COMMENT 'Текст ошибки (кап на стороне записи)',
    duration_ms DOUBLE NULL COMMENT 'Длительность выполнения до прерывания, миллисекунды',
    PRIMARY KEY (uid),
    KEY idx_sql_errors_ts (ts),
    KEY idx_sql_errors_error_type (error_type),
    KEY idx_sql_errors_turn_uid (turn_uid)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='Журнал падения SQL-запросов: таймауты и ошибки выполнения execute_query; запросная телеметрия о том, где и как часто режут полезные запросы (отчёт /errors)';
