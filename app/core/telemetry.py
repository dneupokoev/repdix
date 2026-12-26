# app/core/telemetry.py
dv_file_version = '261226.01'
"""Внутренняя телеметрия ходов диалога в MySQL/MariaDB (схема ``db_repdix``).

Каждый обработанный ход (ответ LLM, команда, ошибка) пишется одной строкой
в таблицу ``turns`` отдельной БД repdix: кто (user_id/chat_id), когда (ts),
откуда (platform — адаптер мессенджера, bot_id — инстанс бота внутри канала),
какая модель, полный текст вопроса и ответа, ключ агрегации по
нормализованному вопросу (question_norm + версия правил question_norm_ver —
детерминированный GROUP BY без пересчёта нормализации по истории),
статус ответа, число шагов/SQL, длительность ответа, тексты выполненных за
ход SQL (JSON-список, для одобрения FAQ-примеров), токены
(prompt/completion/total из ``usage`` ответа LLM) и версия приложения
(``app_version`` — единая ``APP_VERSION`` из app/core/settings.py; NULL —
история до введения колонки). Та же колонка ``app_version`` пишется в
``turn_feedback``, ``faq_actions`` и ``sql_errors``.
Эти данные — источник для отчётов (частые вопросы, метрики), доступ из
внешних приложений (DBeaver и т.п.); audit.log при этом продолжает хранить
полные тексты вопросов/ответов в формате аудита.

При ``start()`` создаются все таблицы схемы db_repdix: ``turns`` (журнал
ходов), ``faq_examples`` (курируемые FAQ-примеры «вопрос → проверенный
SQL», CRUD — app/core/faq_store.py), ``turn_feedback`` (оценки ответов
👍/👎 с комментариями, CRUD — app/core/feedback_store.py),
``faq_actions`` (журнал действий по /faq и разметка матчинга, запись —
app/core/faq_journal.py) и ``sql_errors`` (журнал падения SQL-запросов:
таймауты и ошибки выполнения, запись — app/core/sql_error_store.py).
TelemetryStore — единая точка владения схемой и пулом БД телеметрии.

Подключение — отдельный пул aiomysql (не DBManager: другая целевая БД, RBAC
к ней не применяется). Настройки из переменных окружения ``DB_REPDIX_*``
(образец — как у ``DB_MAIN_*``): ``DB_REPDIX_HOST``, ``DB_REPDIX_USER``,
``DB_REPDIX_PASSWORD``, ``DB_REPDIX_PORT`` (по умолчанию 3306),
``DB_REPDIX_NAME`` (по умолчанию ``db_repdix``). Если HOST/USER не заданы
или подключение/схема не создались — телеметрия выключена (WARNING), бот
продолжает работать.

Архитектура:
- запись идёт через очередь в памяти и фоновый таск-писатель: event loop
  не блокируется на сетевом вводе-выводе (INSERT в пул MySQL асинхронный);
- fail-soft: любая ошибка (нет подключения, очередь переполнена, не-числовой
  ID) логируется как WARNING, телеметрия отключается или запись
  отбрасывается — бот продолжает работать;
- единственный писатель: один процесс приложения; отчёты ``/faq`` читают
  из того же пула (``TelemetryStore.pool``), параллельные запись и чтение
  обслуживает InnoDB.

Пограничные значения: ``user_id``/``chat_id`` хранятся как ``BIGINT``
(int64, сортируемый; у групповой переписки ``chat_id`` может быть
отрицательным); конвертация ``str → int`` выполняется на границе записи,
нечисловой ID — ход пропускается (WARNING). Первичный ключ каждой таблицы
— ``uid`` (18-значный bigint из app/core/uid_gen.py: unix-время в 1/100 с
× 10**6 + счётчик; суррогатные ``id AUTO_INCREMENT`` не используются):
в ``turns`` ``uid`` одновременно является идентификатором хода
(``turn_uid``) и ключом связи с audit.log; ``turn_feedback.turn_uid`` —
ссылка на ``turns.uid``. Текстовые поля обрезаются до размеров колонок
( model — 128, platform — 16, bot_id — 64, question_norm — 64,
answer_status — 16, полные question/answer — ``_TEXT_LIMIT``), иначе строгий
режим MySQL отклонил бы строку целиком.

Для уже существующих баз схема ``db_repdix`` с колонкой ``uid`` не
совместима со старой (``id AUTO_INCREMENT`` + ``turn_id VARCHAR(32)``):
перевод выполнялся разовым скриптом ``migrate_uid_schema.py`` (копирует
строки с uid из меток времени, перевязывает ссылки
``turn_feedback.turn_id → turns.uid``, атомарно меняет таблицы через
RENAME); скрипт отработал и удалён из репозитория — при необходимости
восстановите его из истории git. При ``start()`` выполняется лёгкая
проверка актуальности схемы
(``information_schema.COLUMNS``): если колонка ``uid`` отсутствует —
ERROR с подсказкой запустить миграцию; если нет колонок нормализации
вопроса (``question_norm``/``question_norm_ver`` — база из старого
бэкапа uid-схемы) — ERROR перечисляет отсутствующие колонки и точный
``ALTER TABLE`` для исправления (запуск не блокируется: телеметрия
fail-soft по контракту, но состояние схемы видно в логах — иначе
потеря телеметрии была бы тихой).

Ошибки писателя при этом не штормят лог: повторяющиеся одинаковые
ошибки INSERT подавляются ``_WriteErrorLimiter`` (первая — подробный
WARNING, далее — сводки раз в окно с накопительным контекстом серии:
число повторов за окно, всего за серию и её длительность; после
успешной записи состояние сбрасывается).

Это внутренняя телеметрия, а не целевая аналитическая БД: LLM к этой
таблице не обращается, RBAC её не касается.
"""

import asyncio
import logging
import os
import time
from datetime import datetime
from typing import Any, Callable

import aiomysql

from app.core.uid_gen import uid_gen

logger = logging.getLogger(__name__)

# Кап очереди: при переполнении записи отбрасываются (телеметрия best-effort).
_QUEUE_MAX_SIZE = 10000
# Оборотный кап полных текстов вопроса/ответа (символов): MEDIUMTEXT держит
# ~16 МБ, а реальные сообщения ограничены Telegram (4096) и max_tokens LLM,
# так что кап недостижим для живых данных — защита от патологических строк.
# Лучше обрезать хвост, чем потерять запись целиком (строгий режим MySQL).
_TEXT_LIMIT = 1_000_000
# Пул: один фоновый писатель + редкое чтение отчётов /faq.
_POOL_MIN_SIZE = 1
_POOL_MAX_SIZE = 2
# Интервал переподключения соединения (с) — защита от «протухших»
# соединений после рестарта сервера/сетевых сбоев.
_POOL_RECYCLE_SEC = 3600
# Значения по умолчанию для переменных DB_REPDIX_*.
_DEFAULT_PORT = 3306
_DEFAULT_DB_NAME = "db_repdix"

# Схема создаётся при start() (CREATE TABLE IF NOT EXISTS — идемпотентно).
# user_id/chat_id — BIGINT знаковый: у групповой переписки chat_id
# отрицательный. Индексы — под отчёты /faq (период, пользователь, модель).
# COMMENT — описания полей и таблицы: видны в DBeaver/SHOW CREATE TABLE и
# являются документацией схемы прямо в БД.
_SCHEMA_TURNS = """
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
    app_version VARCHAR(32) NULL COMMENT 'Версия приложения (APP_VERSION из app/core/settings.py) на момент записи; NULL — история до введения колонки',
    PRIMARY KEY (uid),
    KEY idx_turns_ts (ts),
    KEY idx_turns_user_id (user_id),
    KEY idx_turns_model (model),
    KEY idx_turns_question_norm (question_norm)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='Журнал ходов диалога (внутренняя телеметрия repdix): вопрос, статус ответа, метрики, токены и SQL за ход; uid записи = uid хода; источник отчётов /faq'
"""

# Курируемые FAQ-примеры «вопрос -> проверенный SQL» (CRUD — faq_store.py).
# Хранятся в MySQL, а не в Redis: курируемые данные не должны гибнуть при
# политике вытеснения памяти (allkeys-lru/volatile-lru). Дедупликация
# approve — по нормализованному вопросу (normalize_question) в коде, как и
# в Redis-версии; таблица маленькая (десятки записей), индексы не нужны.
_SCHEMA_FAQ = """
CREATE TABLE IF NOT EXISTS faq_examples (
    uid BIGINT UNSIGNED NOT NULL COMMENT 'UID примера (app/core/uid_gen.py; суррогатный id AUTO_INCREMENT не используется)',
    question VARCHAR(1024) NOT NULL COMMENT 'Вопрос (утверждён админом из отчёта /faq)',
    sql_text MEDIUMTEXT NOT NULL COMMENT 'Проверенный SQL хода (последний SQL одобрённого хода)',
    created_at DATETIME(6) NOT NULL COMMENT 'Метка утверждения примера (локальное время)',
    approved_by VARCHAR(64) NULL COMMENT 'ID администратора, одобрившего пример (user_id)',
    source_ts DATETIME(6) NULL COMMENT 'Метка исходного хода в телеметрии (связь с turns.ts)',
    PRIMARY KEY (uid)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='Курируемые FAQ-примеры "вопрос -> проверенный SQL": источник инъекции в промпт LLM (/faq approve); перенесены из Redis (repdix:faq), чтобы курируемые данные не гибли при вытеснении памяти'
"""

# Оценки ответов бота пользователями (кнопки 👍/👎 под ответом, комментарий
# — FSM-ввод; команда /feedback — отчёт админу). CRUD — feedback_store.py.
# Отдельная таблица (а не колонки turns): оценка приходит ПОСЛЕ хода и может
# обновляться (перезапись rating при повторном нажатии), а turns пишется
# асинхронной очередью в конце хода. model/question_preview дублируются в
# строку оценки — «краткое саммари»: аналитика по моделям (/feedback) без
# JOIN'ов. UNIQUE (turn_uid, user_id) — одна оценка от пользователя на ход;
# turn_uid — ссылка на turns.uid (NULL — исходный ход утерян при миграции
# со старой схемы id/turn_id).
_SCHEMA_FEEDBACK = """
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
    app_version VARCHAR(32) NULL COMMENT 'Версия приложения (APP_VERSION из app/core/settings.py) на момент оценки; NULL — история до введения колонки',
    PRIMARY KEY (uid),
    UNIQUE KEY uq_feedback_turn_user (turn_uid, user_id),
    KEY idx_feedback_ts (ts),
    KEY idx_feedback_rating (rating),
    KEY idx_feedback_model (model)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='Оценки ответов бота (лайк/дизлайк) с комментариями: анализ качества и отчёт /feedback в разрезе моделей; ссылки на ходы — через turn_uid'
"""

# Журнал действий по /faq и разметка матчинга (запись — faq_journal.py).
# Единственный источник сигнала, который нельзя восстановить задним
# числом: метки «какие пары люди считают похожими» рождаются только в
# момент действий админа. Append-only: записи не обновляются и не
# удаляются; запись — fail-open (ошибка журналирования не роняет
# основной сценарий, хелпер — app/core/faq_journal.py::log_faq_action).
_SCHEMA_FAQ_ACTIONS = """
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
    app_version VARCHAR(32) NULL COMMENT 'Версия приложения (APP_VERSION из app/core/settings.py) на момент действия; NULL — история до введения колонки',
    PRIMARY KEY (uid),
    KEY idx_faq_actions_action (action),
    KEY idx_faq_actions_ts (ts),
    KEY idx_faq_actions_turn_uid (turn_uid)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='Журнал действий по /faq и разметка матчинга: approve/merge/split групп и метки похожести/непохожести вопросов; единственный сигнал о том, какие пары люди считают похожими'
"""

# Журнал падения SQL-запросов: таймауты и ошибки выполнения (запись —
# app/core/sql_error_store.py::log_sql_error). До введения таблицы
# прерывания по таймауту (MAX_EXECUTION_TIME/max_statement_time/
# клиентский wait_for) и прочие ошибки execute_query жили только в
# audit.log (engine._log_sql_audit, ротируется) и в tool-сообщениях LLM:
# в запросной телеметрии их не было вовсе. Append-only: записи не
# обновляются и не удаляются; запись — fail-open (ошибка
# журналирования не роняет основной сценарий).
_SCHEMA_SQL_ERRORS = """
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
    app_version VARCHAR(32) NULL COMMENT 'Версия приложения (APP_VERSION из app/core/settings.py) на момент ошибки; NULL — история до введения колонки',
    PRIMARY KEY (uid),
    KEY idx_sql_errors_ts (ts),
    KEY idx_sql_errors_error_type (error_type),
    KEY idx_sql_errors_turn_uid (turn_uid)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='Журнал падения SQL-запросов: таймауты и ошибки выполнения execute_query; запросная телеметрия о том, где и как часто режут полезные запросы (отчёт /errors)'
"""

# Все DDL схемы db_repdix, выполняемые при start() (порядок: Turns, FAQ,
# Feedback, Journal, SQL Errors). turn_feedback — третьей, faq_actions —
# четвёртой, sql_errors — пятой: на порядок executed в тестах телеметрии
# он не влияет, но логически группы идут «журнал → курируемое → оценки →
# действия → падения SQL».
_SCHEMAS = (
    _SCHEMA_TURNS, _SCHEMA_FAQ, _SCHEMA_FEEDBACK, _SCHEMA_FAQ_ACTIONS,
    _SCHEMA_SQL_ERRORS,
)

# Проверка актуальности схемы при start(): колонка ``uid`` в ``turns`` —
# признак схемы с uid (после разовой uid-миграции или fresh-создания).
# Если таблица существует, а колонки uid нет — база на старой схеме
# (id AUTO_INCREMENT + turn_id VARCHAR): CREATE TABLE IF NOT EXISTS её не
# перестроит, а INSERT с колонкой uid падал бы на каждом ходе.
_MIGRATION_CHECK_UID = (
    "SELECT COUNT(*) FROM information_schema.COLUMNS"
    " WHERE TABLE_SCHEMA = DATABASE()"
    " AND TABLE_NAME = 'turns' AND COLUMN_NAME = 'uid'"
)

# Колонки нормализации вопроса в ``turns`` (добавлены после uid-миграции):
# на базе, восстановленной из старого бэкапа uid-схемы, их может не быть —
# CREATE TABLE IF NOT EXISTS готовую таблицу не перестроит, а INSERT с
# этими колонками падал бы на каждом ходе (писатель fail-soft — только
# WARNING на запись, то есть тихая потеря телеметрии).
_SCHEMA_REQUIRED_COLUMNS = ("question_norm", "question_norm_ver", "app_version")

# Готовые части ALTER TABLE для подсказки в логе (DDL колонок — как в
# _SCHEMA_TURNS; индекс нужен вместе с колонкой question_norm).
_ADD_COLUMN_HINTS = {
    "question_norm": "ADD COLUMN question_norm CHAR(64) NULL",
    "question_norm_ver": "ADD COLUMN question_norm_ver SMALLINT UNSIGNED NULL",
    "app_version": "ADD COLUMN app_version VARCHAR(32) NULL",
}

# Проверка наличия колонок нормализации: выбираем имена из списка —
# отсутствующие = _SCHEMA_REQUIRED_COLUMNS минус найденные (имена —
# внутренние константы, интерполяция безопасна).
_MIGRATION_CHECK_COLUMNS = (
    "SELECT COLUMN_NAME FROM information_schema.COLUMNS"
    " WHERE TABLE_SCHEMA = DATABASE()"
    " AND TABLE_NAME = 'turns' AND COLUMN_NAME IN ("
    + ", ".join(f"'{name}'" for name in _SCHEMA_REQUIRED_COLUMNS)
    + ")"
)

# Порядок колонок совпадает с порядком полей в _prepare().
_INSERT_SQL = """
INSERT INTO turns (
    uid, ts, user_id, chat_id, platform, bot_id, model,
    question, question_norm, question_norm_ver,
    answer, answer_status, steps_used, sql_count,
    prompt_tokens, completion_tokens, total_tokens, duration_sec, sqls,
    app_version
) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
"""


def _to_bigint(value: object) -> int | None:
    """Конвертирует user_id/chat_id (строку ядра) в int для BIGINT-колонки.

    Args:
        value: исходное значение ID (строка, число или None).

    Returns:
        Целое число или None, если значение отсутствует/нечисловое
        (вызывающая сторона пропускает ход с WARNING).
    """
    if value is None:
        return None
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def _to_datetime(value: object) -> datetime:
    """Конвертирует метку времени хода в datetime для DATETIME(6)-колонки.

    Args:
        value: ISO-строка ``ts`` (см. log_turn), datetime или None.

    Returns:
        Наивный datetime (локальное время — MySQL DATETIME не хранит часовой
        пояс). При битом значении — ``datetime.now()`` (ход пишется, метка
        времени восстановима по audit.log).
    """
    if isinstance(value, datetime):
        return value
    try:
        result = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return datetime.now()
    if result.tzinfo is not None:
        # Часовой пояс отбрасывается после перевода в локальное время:
        # DATETIME(6) в MySQL не хранит offset.
        result = result.astimezone().replace(tzinfo=None)
    return result


def _to_int(value: object) -> int | None:
    """Конвертирует счётчик хода (шаги/SQL/токены) в int для INT UNSIGNED.

    Args:
        value: исходное значение (число, строка или None).

    Returns:
        Целое число или None (NULL в колонке), если значение не число.
    """
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _to_float(value: object) -> float | None:
    """Конвертирует длительность хода в float для DOUBLE-колонки.

    Args:
        value: исходное значение (число, строка или None).

    Returns:
        Дробное число или None (NULL в колонке), если значение не число.
    """
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _to_text(value: object, limit: int) -> str | None:
    """Приводит текстовое поле к строке и обрезает до размера колонки.

    Строгий режим MySQL отклоняет строку сверх длины VARCHAR целиком, а
    телеметрия best-effort — лучше потерять хвост длинного поля, чем всю запись.

    Args:
        value: исходное значение (строка или None).
        limit: размер колонки в символах.

    Returns:
        Строка не длиннее ``limit`` или None.
    """
    if value is None:
        return None
    text = str(value)
    return text[:limit] if len(text) > limit else text


async def _check_schema_current(cur) -> None:
    """Проверяет, что таблица ``turns`` содержит все колонки для INSERT.

    Лёгкая диагностика для уже существующих баз: ``CREATE TABLE IF NOT
    EXISTS`` не перестраивает готовую таблицу, а INSERT падал бы на
    каждом ходе. Два класса расхождений схемы:

    1. нет колонки ``uid`` — база на старой схеме (``id AUTO_INCREMENT`` +
       ``turn_id VARCHAR(32)``): ERROR с подсказкой о разовой uid-миграции
       (скрипт ``migrate_uid_schema.py`` отработал и удалён из репозитория:
       копирует строки с uid из меток времени, перевязывает ``turn_uid`` и
       атомарно меняет таблицы через RENAME; восстановим из истории git);
    2. нет колонок нормализации ``question_norm``/``question_norm_ver``
       (база из старого бэкапа uid-схемы): ERROR перечисляет отсутствующие
       колонки и точный ``ALTER TABLE`` для исправления, плюс напоминание
       о ``backfill_question_norm.py``.

    Запуск не блокируется — телеметрия fail-soft по контракту (приложение
    продолжает работать), но состояние схемы логируется явно (ERROR):
    без этого потеря телеметрии была бы тихой — писатель лишь WARNING-ит
    каждую упавшую запись хода.

    Args:
        cur: курсор aiomysql из пула телеметрии.
    """
    try:
        await cur.execute(_MIGRATION_CHECK_UID)
        row = await cur.fetchone()
        if not (row and row[0]):
            logger.error(
                "Telemetry: схема db_repdix устарела (в turns нет колонки"
                " uid) — нужна разовая uid-миграция; скрипт"
                " migrate_uid_schema.py удалён из репозитория —"
                " восстановите его из истории git и запустите из корня",
            )
            return
        await cur.execute(_MIGRATION_CHECK_COLUMNS)
        rows = await cur.fetchall()
        found = {str(item[0]) for item in rows}
        missing = [
            name for name in _SCHEMA_REQUIRED_COLUMNS if name not in found
        ]
        if missing:
            alters = ", ".join(
                _ADD_COLUMN_HINTS[name] for name in missing
            )
            index_hint = (
                ", ADD KEY idx_turns_question_norm (question_norm)"
                if "question_norm" in missing else ""
            )
            backfill_hint = (
                "; затем выполните pipenv run python backfill_question_norm.py"
                if any(
                    name in missing
                    for name in ("question_norm", "question_norm_ver")
                )
                else ""
            )
            logger.error(
                "Telemetry: в db_repdix.turns нет колонок: %s — запись"
                " ходов будет падать (телеметрия деградирует молча)."
                " Исправление: ALTER TABLE turns %s%s%s",
                ", ".join(missing), alters, index_hint, backfill_hint,
            )
    except Exception as e:
        logger.warning(
            "Telemetry: проверка схемы db_repdix не выполнена: %s", e,
        )


# Окно периодической сводки повторяющихся ошибок писателя (секунды):
# при всплеске ходов на сломанной схеме вместо сотен-тысяч WARNING (по
# одному на каждый упавший INSERT) в лог попадает максимум один
# подробный WARNING в начале серии и по одной сводке за окно — сигнал
# остаётся регулярным, но не штормит лог.
_WRITE_ERROR_WINDOW_SEC = 300.0


def _plural(n: int, one: str, few: str, many: str) -> str:
    """Русская форма существительного для числа (1 раз / 2 раза / 5 раз).

    Правила: 1, 21, 31... — ``one``; 2-4, 22-24... — ``few``; 5-20,
    25-30, 11-14... — ``many``.

    Args:
        n: число (отрицательные приводятся к модулю).
        one: форма для 1, 21, 31, ...
        few: форма для 2-4, 22-24, ...
        many: форма для 5-20, 25-30, ...

    Returns:
        подходящая форма слова.
    """
    n = abs(n)
    if 10 < n % 100 < 20:
        return many
    if n % 10 == 1:
        return one
    if n % 10 in (2, 3, 4):
        return few
    return many


def _format_duration(seconds: float) -> str:
    """Человекочитаемая длительность для сводки лимитера ошибок.

    Args:
        seconds: длительность в секундах.

    Returns:
        строка вида ``45 сек`` (< минуты), ``12 мин`` (< час) или
        ``1 ч 5 мин`` (час и больше).
    """
    total = int(seconds)
    if total < 60:
        return f"{total} сек"
    if total < 3600:
        return f"{total // 60} мин"
    hours, remainder = divmod(total, 3600)
    return f"{hours} ч {remainder // 60} мин"


class _WriteErrorLimiter:
    """Подавление повторяющихся WARNING писателя телеметрии.

    Первая ошибка серии логируется подробным WARNING (как раньше).
    Повторы той же ошибки (тот же тип и текст исключения) подавляются;
    раз ``window_sec`` секунд пишется сводный WARNING с оконным и
    накопительным контекстом: «та же ошибка повторилась: N раз за
    последние M мин, всего за серию — K раз, серия длится D» (N — число
    повторов с последнего лога, K — накопительно с первой ошибки серии,
    D — длительность серии от первой ошибки). Накопительный контекст
    виден при любом числе повторов за окно, включая одиночный — редкая
    ошибка не выглядит как безмолвный «1 раз». Когда ошибка прекращается
    (успешная запись), вызывается ``reset()`` — состояние сбрасывается
    вместе с накопительным счётчиком и временем начала серии, и
    следующая серия снова начинается с подробного WARNING. Другая
    ошибка считается началом новой серии.

    Вызывается только из ветки except писателя (``_write_loop``) и не
    влияет на горячий путь ``log_turn`` (постановка в очередь).
    """

    def __init__(
        self,
        window_sec: float = _WRITE_ERROR_WINDOW_SEC,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """Инициализирует лимитер в чистом состоянии.

        Args:
            window_sec: окно периодической сводки, секунд.
            clock: монотонные часы (внедряются в тестах).
        """
        self._window_sec = window_sec
        self._clock = clock
        self._key: str | None = None
        self._count = 0
        self._series_count = 0
        self._series_start = 0.0
        self._last_log = 0.0

    def note(self, exc: Exception) -> None:
        """Логирует ошибку с учётом подавления повторов.

        Первая ошибка серии даёт подробный WARNING; повторы подавляются,
        а по истечении окна пишется сводный WARNING: число повторов за
        окно (с последнего лога), накопительное число за серию (с первой
        ошибки) и длительность серии — накопительный контекст виден даже
        при одном повторе за окно.

        Args:
            exc: исключение, возникшее при записи хода.
        """
        key = f"{type(exc).__name__}: {exc}"
        now = self._clock()
        if key != self._key:
            # Новая серия: подробный WARNING, накопительный счётчик — с 1.
            self._key = key
            self._count = 1
            self._series_count = 1
            self._series_start = now
            self._last_log = now
            logger.warning("Telemetry: ошибка записи хода: %s", exc)
            return
        self._count += 1
        self._series_count += 1
        if now - self._last_log >= self._window_sec:
            window_minutes = max(1, round((now - self._last_log) / 60))
            logger.warning(
                "Telemetry: та же ошибка повторилась: %d %s за последние"
                " %d мин, всего за серию — %d %s, серия длится %s: %s",
                self._count, _plural(self._count, "раз", "раза", "раз"),
                window_minutes,
                self._series_count,
                _plural(self._series_count, "раз", "раза", "раз"),
                _format_duration(now - self._series_start),
                exc,
            )
            self._count = 0
            self._last_log = now

    def reset(self) -> None:
        """Сбрасывает состояние после успешной записи (конец серии).

        Накопительный счётчик и время начала серии обнуляются: следующая
        серия начинается заново с подробного WARNING.
        """
        self._key = None
        self._count = 0
        self._series_count = 0
        self._series_start = 0.0


class TelemetryStore:
    """Очередь и фоновый писатель записей ходов в MySQL (``db_repdix``).

    Поля:
        _pool: пул aiomysql (создаётся в start(); отдаётся наружу через
            ``pool`` для чтения отчётов /faq).

    Методы:
        start(): создать пул, схему и запустить писатель (идемпотентна,
            fail-soft);
        log_turn(record): поставить запись в очередь (неблокирующая, без
            исключений);
        close(): дождаться записи очереди, остановить писатель и пул
            (graceful shutdown).
    """

    def __init__(self) -> None:
        """Инициализирует хранилище без подключения к БД.

        Настройки подключения (DB_REPDIX_*) читаются при start() — это
        позволяет задавать переменные окружения после импорта модуля.
        """
        self._queue: asyncio.Queue[Any] | None = None
        self._writer: asyncio.Task | None = None
        self._pool: aiomysql.Pool | None = None
        self._started = False
        self._warned_not_started = False
        self._dropped = 0
        self._skipped = 0
        self._write_errors = _WriteErrorLimiter()

    @property
    def enabled(self) -> bool:
        """Включена ли телеметрия (start() отработал успешно)."""
        return self._started

    @property
    def pool(self) -> aiomysql.Pool | None:
        """Пул подключений для чтения (отчёты /faq); None до start()."""
        return self._pool

    # ------------------------------------------------------------------
    # Жизненный цикл
    # ------------------------------------------------------------------

    async def start(self) -> None:
        """Создаёт пул, схемы всех таблиц db_repdix (``turns``,
        ``faq_examples``, ``turn_feedback``, ``faq_actions``,
        ``sql_errors``) и запускает фоновый таск-писатель.

        Идемпотентна: повторный вызов ничего не делает. Fail-soft: при
        отсутствии конфигурации или ошибке подключения/создания схем пишет
        WARNING и оставляет телеметрию выключенной (бот продолжает
        работать).
        """
        if self._started:
            return
        host = os.environ.get("DB_REPDIX_HOST", "").strip()
        user = os.environ.get("DB_REPDIX_USER", "").strip()
        if not host or not user:
            logger.warning(
                "Telemetry: DB_REPDIX_HOST/DB_REPDIX_USER не настроены — "
                "телеметрия выключена",
            )
            return
        password = os.environ.get("DB_REPDIX_PASSWORD", "")
        db_name = os.environ.get("DB_REPDIX_NAME", "").strip() or _DEFAULT_DB_NAME
        pool: aiomysql.Pool | None = None
        try:
            pool = await aiomysql.create_pool(
                host=host,
                port=int(os.environ.get("DB_REPDIX_PORT", "").strip()
                       or _DEFAULT_PORT),
                user=user,
                password=password,
                db=db_name,
                charset="utf8mb4",
                autocommit=True,
                minsize=_POOL_MIN_SIZE,
                maxsize=_POOL_MAX_SIZE,
                pool_recycle=_POOL_RECYCLE_SEC,
            )
            async with pool.acquire() as conn:
                async with conn.cursor() as cur:
                    for ddl in _SCHEMAS:
                        await cur.execute(ddl)
                    await _check_schema_current(cur)
        except Exception as e:
            logger.warning(
                "Telemetry: не удалось инициализировать %s/%s: %s",
                host, db_name, e,
            )
            if pool is not None:
                pool.close()
                await pool.wait_closed()
            return
        self._pool = pool
        self._queue = asyncio.Queue(maxsize=_QUEUE_MAX_SIZE)
        self._writer = asyncio.create_task(self._write_loop())
        self._started = True
        logger.info(
            "Telemetry: запись включена, MySQL %s:%s/%s", host,
            os.environ.get("DB_REPDIX_PORT", "").strip() or _DEFAULT_PORT,
            db_name,
        )

    async def close(self) -> None:
        """Останавливает писателя, сбрасывая очередь, и закрывает пул.

        Для graceful shutdown. Повторный вызов безопасен; после close()
        новые записи отбрасываются, start() может быть вызван заново.
        """
        if self._writer is None or self._queue is None:
            return
        await self._queue.put(None)
        try:
            await self._writer
        except Exception as e:
            logger.warning("Telemetry: ошибка писателя при close: %s", e)
        self._writer = None
        self._queue = None
        self._started = False
        pool, self._pool = self._pool, None
        if pool is not None:
            pool.close()
            await pool.wait_closed()

    # ------------------------------------------------------------------
    # Запись
    # ------------------------------------------------------------------

    def log_turn(self, record: dict) -> None:
        """Ставит запись хода в очередь записи (неблокирующая операция).

        Если телеметрия не запущена/отключена или очередь переполнена —
        запись отбрасывается (с WARNING). Исключений не бросает: вызывается
        из синхронного _log_audit на каждом ходе.

        Args:
            record: поля хода (``turn_uid``, ``ts``, ``user_id``, ``chat_id``,
                ``platform``, ``bot_id``, ``model``, ``question``,
                ``question_norm``, ``question_norm_ver``, ``answer``,
                ``answer_status``, ``steps_used``, ``sql_count``, токены,
                ``duration_sec``, ``sqls``, ``app_version``). Поле ``ts``
                подставляется автоматически, если не передано; ``turn_uid``
                (18-значный bigint из uid_gen) — ключ связи с audit.log и
                оценками turn_feedback; отсутствует/нулевой → в turns.uid
                будет сгенерирован собственный uid (связь с аудитом при
                этом уже потеряна).
        """
        if not self._started or self._queue is None:
            if not self._warned_not_started:
                self._warned_not_started = True
                logger.warning(
                    "Telemetry: не запущена, запись хода отброшена "
                    "(turn_uid=%s)", record.get("turn_uid"),
                )
            return
        record = dict(record)
        record.setdefault("ts", datetime.now().isoformat())
        try:
            self._queue.put_nowait(record)
        except asyncio.QueueFull:
            self._dropped += 1
            if self._dropped in (1, 100, 1000):
                logger.warning(
                    "Telemetry: очередь переполнена, запись отброшена "
                    "(всего отброшено: %d)", self._dropped,
                )

    # ------------------------------------------------------------------
    # Внутреннее: писатель и MySQL
    # ------------------------------------------------------------------

    async def _write_loop(self) -> None:
        """Фоновый писатель: очередь -> MySQL. Не падает при ошибках.

        Завершается по sentinel-у None из close(). Повторяющиеся
        одинаковые ошибки INSERT подавляются ``_WriteErrorLimiter``:
        первая ошибка серии — подробный WARNING, далее подавление со
        сводкой раз в окно; успешная запись сбрасывает состояние
        (следующая серия начинается с подробного WARNING).
        """
        if self._queue is None:
            return
        while True:
            record = await self._queue.get()
            if record is None:
                return
            try:
                await self._insert(record)
                self._write_errors.reset()
            except Exception as e:
                self._write_errors.note(e)
            finally:
                self._queue.task_done()

    def _prepare(self, record: dict) -> tuple | None:
        """Готовит параметры INSERT: границы типов и размеры колонок.

        Первым параметром идёт ``uid`` (= ``turn_uid`` записи): если он
        отсутствует или нечисловой, генерируется собственный uid через
        ``uid_gen`` (PRIMARY KEY NOT NULL — запись не должна теряться из-за
        потерянной связи с аудитом).

        Args:
            record: словарь полей хода (см. log_turn).

        Returns:
            Кортеж параметров в порядке колонок _INSERT_SQL либо None —
            если user_id/chat_id не являются числами (ход пропускается,
            причина пишется в WARNING со счётчиком).
        """
        user_id = _to_bigint(record.get("user_id"))
        chat_id = _to_bigint(record.get("chat_id"))
        if user_id is None or chat_id is None:
            self._skipped += 1
            if self._skipped in (1, 100, 1000):
                logger.warning(
                    "Telemetry: нечисловой user_id/chat_id — ход не записан "
                    "(user_id=%r, chat_id=%r; всего пропущено: %d)",
                    record.get("user_id"), record.get("chat_id"),
                    self._skipped,
                )
            return None
        uid = _to_bigint(record.get("turn_uid"))
        if uid is None or uid <= 0:
            uid = uid_gen.generate(_sync=True)
        return (
            uid,
            _to_datetime(record.get("ts")),
            user_id,
            chat_id,
            _to_text(record.get("platform"), 16),
            _to_text(record.get("bot_id"), 64),
            _to_text(record.get("model"), 128),
            _to_text(record.get("question"), _TEXT_LIMIT),
            _to_text(record.get("question_norm"), 64),
            _to_int(record.get("question_norm_ver")),
            _to_text(record.get("answer"), _TEXT_LIMIT),
            _to_text(record.get("answer_status"), 16),
            _to_int(record.get("steps_used")),
            _to_int(record.get("sql_count")),
            _to_int(record.get("prompt_tokens")),
            _to_int(record.get("completion_tokens")),
            _to_int(record.get("total_tokens")),
            _to_float(record.get("duration_sec")),
            record.get("sqls"),
            _to_text(record.get("app_version"), 32),
        )

    async def _insert(self, record: dict) -> None:
        """Асинхронный INSERT одного хода в пул MySQL.

        Args:
            record: словарь полей хода (см. log_turn).
        """
        params = self._prepare(record)
        if params is None or self._pool is None:
            return
        async with self._pool.acquire() as conn:
            async with conn.cursor() as cur:
                await cur.execute(_INSERT_SQL, params)
