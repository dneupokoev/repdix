# tests/test_telemetry.py
from __future__ import annotations

dv_file_version = '261226.01'
"""Тесты внутренней телеметрии ходов (MySQL db_repdix) и её интеграции в engine.

Покрытие (живые БД и сеть не используются — aiomysql заменён моками):
- TelemetryStore: создание пула из env DB_REPDIX_* и схем turns +
  faq_examples + turn_feedback + faq_actions при start(), проверка
  актуальности схемы (информационная выборка information_schema:
  колонка uid и колонки нормализации question_norm/question_norm_ver —
  ERROR с подсказкой, что именно отсутствует и что делать), запись хода
  (конвертация str → int, обрезка до размеров колонок, uid первым
  параметром, фолбэк-генерация uid при его отсутствии) и сброс очереди
  при close(), fail-soft при ошибке подключения и при отсутствующей
  конфигурации, идемпотентный start(), отбрасывание при переполнении
  очереди, пропуск ходов с нечисловым ID; подавление повторяющихся
  WARNING писателя (_WriteErrorLimiter): серия одинаковых ошибок
  INSERT — один подробный WARNING + сводки раз в окно с накопительным
  контекстом серии (всего N раз, длительность от первой ошибки),
  сброс после успешной записи и при смене ошибки;
- engine: накопление usage по всем вызовам LLM (_accumulate_usage),
  дублирование сводки хода в телеметрию (_log_audit, включая ключ
  агрегации question_norm + версию нормализации) и сброс накопленных
  токенов при начале нового хода (process_message).
"""

import asyncio
import json
import logging
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.core.engine import RepdixEngine
from app.core.faq_report import NORMALIZATION_VERSION, question_norm_key
from app.core.settings import APP_VERSION
from app.core.telemetry import (
    _TEXT_LIMIT,
    _check_schema_current,
    _format_duration,
    _plural,
    _WriteErrorLimiter,
    TelemetryStore,
)
from app.interfaces.base import ChatMessage


class _FakeCursor:
    """Мок курсора aiomysql: пишет вызовы execute() в общий журнал."""

    def __init__(self, executed: list) -> None:
        self._executed = executed

    async def execute(self, sql: str, params: tuple | None = None) -> None:
        self._executed.append((" ".join(sql.split()), params))

    async def fetchall(self) -> list:
        return []

    async def fetchone(self):
        return None


class _FakeContext:
    """Асинхронный контекст-менеджер: при входе отдаёт оборачиваемый объект."""

    def __init__(self, obj: object) -> None:
        self._obj = obj

    async def __aenter__(self) -> object:
        return self._obj

    async def __aexit__(self, *exc: object) -> bool:
        return False


class _FakeConn:
    """Мок соединения aiomysql: используется только cursor()."""

    def __init__(self, executed: list) -> None:
        self._executed = executed

    def cursor(self) -> _FakeContext:
        return _FakeContext(_FakeCursor(self._executed))


class FakePool:
    """Мок пула aiomysql: журнал выполненных SQL, учёт close()."""

    def __init__(self) -> None:
        self.executed: list[tuple[str, tuple | None]] = []
        self.init_kwargs: dict = {}
        self.closed = False

    def acquire(self) -> _FakeContext:
        return _FakeContext(_FakeConn(self.executed))

    def close(self) -> None:
        self.closed = True

    async def wait_closed(self) -> None:
        return None


class _PoolFactory:
    """Фабрика пулов: каждый create_pool() создаёт новый FakePool."""

    def __init__(self) -> None:
        self.pools: list[FakePool] = []

    async def create(self, **kwargs) -> FakePool:
        pool = FakePool()
        pool.init_kwargs = kwargs
        self.pools.append(pool)
        return pool


@pytest.fixture
def pools(monkeypatch) -> _PoolFactory:
    """Монтирует create_pool и выставляет конфигурацию DB_REPDIX_* в env."""
    factory = _PoolFactory()
    monkeypatch.setattr(
        "app.core.telemetry.aiomysql.create_pool", factory.create,
    )
    monkeypatch.setenv("DB_REPDIX_HOST", "db.example.com")
    monkeypatch.setenv("DB_REPDIX_USER", "repdix_rw")
    monkeypatch.setenv("DB_REPDIX_PASSWORD", "secret")
    monkeypatch.setenv("DB_REPDIX_NAME", "db_repdix")
    monkeypatch.delenv("DB_REPDIX_PORT", raising=False)
    return factory


def _inserts(pool: FakePool) -> list[tuple[str, tuple | None]]:
    """Вызовы INSERT INTO turns из журнала пула."""
    return [entry for entry in pool.executed
            if entry[0].startswith("INSERT INTO turns")]


def _make_engine() -> RepdixEngine:
    """Движок с MagicMock user_manager (пользователь активен, роль analyst)."""
    um = MagicMock()
    um.is_admin.return_value = False
    um.is_user_active.return_value = True
    um.get_user_roles.return_value = ["analyst"]
    engine = RepdixEngine(
        db_manager=None, llm_client=None, cache_manager=None,
        user_manager=um,
    )
    return engine


def _msg(text: str) -> ChatMessage:
    """Входящее сообщение от пользователя."""
    return ChatMessage(user_id="123", chat_id="123", text=text)


# ------------------------------------------------------------------
# TelemetryStore: жизненный цикл и запись
# ------------------------------------------------------------------

@pytest.mark.asyncio
async def test_start_creates_pool_and_schema(pools):
    """start() создаёт пул из env DB_REPDIX_* и схемы turns + faq_examples + turn_feedback + faq_actions + sql_errors."""
    store = TelemetryStore()
    await store.start()
    try:
        assert store.enabled
        assert len(pools.pools) == 1
        pool = pools.pools[0]
        assert store.pool is pool
        assert pool.init_kwargs["host"] == "db.example.com"
        assert pool.init_kwargs["port"] == 3306  # DB_REPDIX_PORT не задан
        assert pool.init_kwargs["user"] == "repdix_rw"
        assert pool.init_kwargs["password"] == "secret"
        assert pool.init_kwargs["db"] == "db_repdix"
        # Схема создаётся при старте: CREATE TABLE IF NOT EXISTS turns.
        ddl = pool.executed[0][0]
        assert ddl.startswith("CREATE TABLE IF NOT EXISTS turns")
        assert "user_id BIGINT NOT NULL" in ddl
        assert "chat_id BIGINT NOT NULL" in ddl
        assert "platform VARCHAR(16) NULL" in ddl
        assert "bot_id VARCHAR(64) NULL" in ddl
        assert "ts DATETIME(6) NOT NULL" in ddl
        assert "sqls MEDIUMTEXT NULL" in ddl
        assert "question MEDIUMTEXT NULL" in ddl
        # Колонка превью удалена из схемы: читатели используют question.
        assert "question_preview" not in ddl
        # Ключ агрегации по нормализованному вопросу + версия правил
        # нормализации (детерминированный GROUP BY без пересчёта).
        assert "question_norm CHAR(64) NULL" in ddl
        assert "question_norm_ver SMALLINT UNSIGNED NULL" in ddl
        assert "app_version VARCHAR(32) NULL" in ddl
        assert "idx_turns_question_norm" in ddl
        assert "answer MEDIUMTEXT NULL" in ddl
        assert "idx_turns_ts" in ddl
        # uid — первичный ключ записи = идентификатор хода (18-значный
        # bigint из uid_gen; связь с audit.log и turn_feedback.turn_uid).
        assert "uid BIGINT UNSIGNED NOT NULL" in ddl
        assert "PRIMARY KEY (uid)" in ddl
        assert "idx_turns_turn_id" not in ddl
        # Описания полей и таблицы (COMMENT) — часть схемы (видны в DBeaver).
        assert "COMMENT 'ID пользователя" in ddl
        assert "COMMENT 'Статус ответа" in ddl
        assert ddl.rstrip().endswith("COMMENT='Журнал ходов диалога") or \
            "COMMENT='Журнал ходов диалога" in ddl
        # Вторая таблица схемы db_repdix — faq_examples (курируемые
        # FAQ-примеры, CRUD в app/core/faq_store.py).
        faq_ddl = pool.executed[1][0]
        assert faq_ddl.startswith("CREATE TABLE IF NOT EXISTS faq_examples")
        assert "question VARCHAR(1024) NOT NULL" in faq_ddl
        assert "sql_text MEDIUMTEXT NOT NULL" in faq_ddl
        assert "created_at DATETIME(6) NOT NULL" in faq_ddl
        assert "approved_by VARCHAR(64) NULL" in faq_ddl
        assert "source_ts DATETIME(6) NULL" in faq_ddl
        assert "uid BIGINT UNSIGNED NOT NULL" in faq_ddl
        assert "PRIMARY KEY (uid)" in faq_ddl
        assert "COMMENT 'UID примера" in faq_ddl
        assert "COMMENT='Курируемые FAQ-примеры" in faq_ddl
        # Третья таблица — turn_feedback (оценки ответов 👍/👎 с
        # комментариями, CRUD в app/core/feedback_store.py).
        feedback_ddl = pool.executed[2][0]
        assert feedback_ddl.startswith(
            "CREATE TABLE IF NOT EXISTS turn_feedback")
        assert "rating VARCHAR(8) NOT NULL" in feedback_ddl
        assert "app_version VARCHAR(32) NULL" in feedback_ddl
        assert "UNIQUE KEY uq_feedback_turn_user (turn_uid, user_id)" in feedback_ddl
        assert "turn_uid BIGINT UNSIGNED NULL" in feedback_ddl
        assert "question_preview VARCHAR(512) NULL" in feedback_ddl
        assert "COMMENT='Оценки ответов бота" in feedback_ddl
        # Четвёртая таблица — faq_actions (журнал действий по /faq и
        # разметка матчинга, запись в app/core/faq_journal.py).
        journal_ddl = pool.executed[3][0]
        assert journal_ddl.startswith("CREATE TABLE IF NOT EXISTS faq_actions")
        assert "action VARCHAR(32) NOT NULL" in journal_ddl
        assert "actor_id BIGINT UNSIGNED NULL" in journal_ddl
        assert "turn_uid BIGINT UNSIGNED NULL" in journal_ddl
        assert "group_index SMALLINT UNSIGNED NULL" in journal_ddl
        assert "question_norm CHAR(64) NULL" in journal_ddl
        assert "candidate_question MEDIUMTEXT NULL" in journal_ddl
        assert "candidate_uid BIGINT UNSIGNED NULL" in journal_ddl
        assert "overlap DOUBLE NULL" in journal_ddl
        assert "threshold DOUBLE NULL" in journal_ddl
        assert "details MEDIUMTEXT NULL" in journal_ddl
        assert "app_version VARCHAR(32) NULL" in journal_ddl
        assert "idx_faq_actions_action" in journal_ddl
        assert "idx_faq_actions_ts" in journal_ddl
        assert "COMMENT='Журнал действий по /faq" in journal_ddl
        # Пятая таблица — sql_errors (журнал падения SQL-запросов:
        # таймауты и ошибки выполнения, запись в
        # app/core/sql_error_store.py, отчёт /errors).
        errors_ddl = pool.executed[4][0]
        assert errors_ddl.startswith("CREATE TABLE IF NOT EXISTS sql_errors")
        assert "uid BIGINT UNSIGNED NOT NULL" in errors_ddl
        assert "turn_uid BIGINT UNSIGNED NULL" in errors_ddl
        assert "source VARCHAR(16) NOT NULL" in errors_ddl
        assert "step SMALLINT UNSIGNED NULL" in errors_ddl
        assert "error_type VARCHAR(32) NOT NULL" in errors_ddl
        assert "error_text MEDIUMTEXT NULL" in errors_ddl
        assert "duration_ms DOUBLE NULL" in errors_ddl
        assert "app_version VARCHAR(32) NULL" in errors_ddl
        assert "idx_sql_errors_ts" in errors_ddl
        assert "idx_sql_errors_error_type" in errors_ddl
        assert "COMMENT='Журнал падения SQL-запросов" in errors_ddl
        # Проверка актуальности схемы: information_schema.COLUMNS для
        # колонки uid (мок fetchone → None: колонки нет → ERROR с
        # подсказкой миграции; ALTER не выполняется — схему меняет
        # внешняя uid-миграция, скрипт удалён из репозитория).
        assert pool.executed[5][0].startswith(
            "SELECT COUNT(*) FROM information_schema.COLUMNS")
        assert len(pool.executed) == 6  # без ALTER: схема только читается
    finally:
        await store.close()
    assert pools.pools[0].closed


class _ScriptedCursor:
    """Курсор с заготовленными ответами проверки схемы (unit-тесты)."""

    def __init__(self, uid_present: bool, columns: list[str]) -> None:
        self._uid_present = uid_present
        self._columns = columns
        self._result: list[tuple] = []

    async def execute(self, sql: str, params: tuple | None = None) -> None:
        norm = " ".join(sql.split())
        if "COLUMN_NAME = 'uid'" in norm:
            self._result = [(1 if self._uid_present else 0,)]
        else:
            self._result = [(name,) for name in self._columns]

    async def fetchone(self):
        return self._result[0] if self._result else None

    async def fetchall(self) -> list:
        return list(self._result)


@pytest.mark.asyncio
async def test_check_schema_current_uid_missing_error(caplog):
    """Старая схема (нет uid): ERROR с подсказкой о восстановлении
    migrate_uid_schema.py из истории git; проверка колонок нормализации
    не выполняется (один явный ERROR, а не два на одну и ту же устаревшую
    базу)."""
    with caplog.at_level(logging.ERROR, logger="app.core.telemetry"):
        await _check_schema_current(
            _ScriptedCursor(uid_present=False, columns=[]),
        )
    assert "migrate_uid_schema.py" in caplog.text
    assert "question_norm" not in caplog.text


@pytest.mark.asyncio
async def test_check_schema_current_missing_norm_columns_error(caplog):
    """uid-схема без колонок нормализации (бэкап старой схемы): ERROR
    перечисляет отсутствующие колонки и точный ALTER TABLE — состояние
    не должно быть тихим (иначе INSERT падал бы на каждом ходе)."""
    with caplog.at_level(logging.ERROR, logger="app.core.telemetry"):
        await _check_schema_current(
            _ScriptedCursor(uid_present=True, columns=[]),
        )
    text = caplog.text
    assert "question_norm" in text and "question_norm_ver" in text
    assert "app_version" in text
    assert "ALTER TABLE turns" in text
    assert "backfill_question_norm.py" in text


@pytest.mark.asyncio
async def test_check_schema_current_up_to_date_is_silent(caplog):
    """Актуальная схема (uid + обе колонки нормализации): никаких ERROR."""
    with caplog.at_level(logging.ERROR, logger="app.core.telemetry"):
        await _check_schema_current(_ScriptedCursor(
            uid_present=True,
            columns=["question_norm", "question_norm_ver", "app_version"],
        ))
    assert caplog.text == ""


class _FakeClock:
    """Монотонные часы с ручным управлением (тесты лимитера ошибок)."""

    def __init__(self, now: float = 0.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


@pytest.mark.asyncio
async def test_write_error_limiter_first_detailed_then_summary(caplog):
    """Серия одинаковых ошибок: один подробный WARNING, повторы
    подавляются; по истечении окна — сводный WARNING с оконным числом
    повторов, накопительным счётчиком серии и её длительностью."""
    clock = _FakeClock()
    limiter = _WriteErrorLimiter(window_sec=300, clock=clock)
    exc = ValueError("Unknown column 'question_norm' in 'field list'")
    with caplog.at_level(logging.WARNING, logger="app.core.telemetry"):
        for _ in range(5):
            limiter.note(exc)
        clock.advance(301)  # окно истекло — следующий повтор даёт сводку
        limiter.note(exc)
    records = [
        record for record in caplog.records
        if record.name == "app.core.telemetry"
    ]
    assert len(records) == 2
    assert "ошибка записи хода" in records[0].getMessage()
    summary = records[1].getMessage()
    assert "та же ошибка повторилась" in summary
    assert "6 раз за последние 5 мин" in summary
    assert "всего за серию — 6 раз" in summary
    assert "серия длится 5 мин" in summary
    assert "Unknown column" in summary  # сигнал самодостаточен


@pytest.mark.asyncio
async def test_write_error_limiter_multi_window_series_context(caplog):
    """Серия из нескольких окон: во второй сводке виден накопительный
    счётчик (все повторы серии) и длительность от первой ошибки —
    масштаб потерь не теряется между окнами."""
    clock = _FakeClock()
    limiter = _WriteErrorLimiter(window_sec=300, clock=clock)
    exc = ValueError("boom")
    with caplog.at_level(logging.WARNING, logger="app.core.telemetry"):
        limiter.note(exc)  # t=0 — подробный WARNING
        clock.advance(120)
        limiter.note(exc)  # t=120 — подавлен
        clock.advance(120)
        limiter.note(exc)  # t=240 — подавлен
        clock.advance(61)
        limiter.note(exc)  # t=301 — первая сводка (4 раза за 5 мин)
        clock.advance(119)
        limiter.note(exc)  # t=420 — подавлен
        clock.advance(120)
        limiter.note(exc)  # t=540 — подавлен
        clock.advance(61)
        limiter.note(exc)  # t=601 — вторая сводка (3 раза за 5 мин)
    messages = [
        record.getMessage() for record in caplog.records
        if record.name == "app.core.telemetry"
    ]
    assert len(messages) == 3
    assert "4 раза за последние 5 мин" in messages[1]
    assert "всего за серию — 4 раза" in messages[1]
    assert "3 раза за последние 5 мин" in messages[2]
    assert "всего за серию — 7 раз" in messages[2]
    assert "серия длится 10 мин" in messages[2]


@pytest.mark.asyncio
async def test_write_error_limiter_rare_error_keeps_cumulative_context(caplog):
    """Редкая ошибка (один повтор за окно): сводка не выглядит как
    «1 раз» — несёт накопительный счётчик серии и её длительность."""
    clock = _FakeClock()
    limiter = _WriteErrorLimiter(window_sec=300, clock=clock)
    exc = ValueError("lock wait timeout")
    with caplog.at_level(logging.WARNING, logger="app.core.telemetry"):
        limiter.note(exc)  # t=0 — подробный WARNING
        clock.advance(360)
        limiter.note(exc)  # t=360 — сводка: 2 раза за 6 мин
        clock.advance(360)
        limiter.note(exc)  # t=720 — сводка: 1 раз за 6 мин + накопительно
    messages = [
        record.getMessage() for record in caplog.records
        if record.name == "app.core.telemetry"
    ]
    assert len(messages) == 3
    assert "1 раз за последние 6 мин" in messages[2]
    assert "всего за серию — 3 раза" in messages[2]
    assert "серия длится 12 мин" in messages[2]


@pytest.mark.asyncio
async def test_write_error_limiter_reset_restarts_cumulative_counter(caplog):
    """После успешной записи (reset) следующая одинаковая ошибка снова
    даёт подробный WARNING, а накопительный счётчик и длительность
    серии начинаются заново (не от первой ошибки старой серии)."""
    clock = _FakeClock()
    limiter = _WriteErrorLimiter(window_sec=300, clock=clock)
    exc = ValueError("boom")
    with caplog.at_level(logging.WARNING, logger="app.core.telemetry"):
        limiter.note(exc)  # t=0 — первая серия
        limiter.reset()    # успешная запись — серия закончилась
        clock.advance(1000)
        limiter.note(exc)  # t=1000 — новая серия, подробный WARNING
        clock.advance(301)
        limiter.note(exc)  # t=1301 — сводка новой серии
    messages = [
        record.getMessage() for record in caplog.records
        if record.name == "app.core.telemetry"
    ]
    assert len(messages) == 3
    assert messages[0] == messages[1]  # обе — подробные, текст тот же
    assert "2 раза за последние 5 мин" in messages[2]
    assert "всего за серию — 2 раза" in messages[2]  # не 3: счётчик сброшен
    assert "серия длится 5 мин" in messages[2]  # от t=1000, не от t=0
    assert "22 мин" not in messages[2]


def test_write_error_message_helpers():
    """Формы числительных и человекочитаемая длительность — компоненты
    сводки лимитера ошибок."""
    assert _plural(0, "раз", "раза", "раз") == "раз"
    assert _plural(1, "раз", "раза", "раз") == "раз"
    assert _plural(2, "раз", "раза", "раз") == "раза"
    assert _plural(4, "раз", "раза", "раз") == "раза"
    assert _plural(5, "раз", "раза", "раз") == "раз"
    assert _plural(11, "раз", "раза", "раз") == "раз"
    assert _plural(12, "раз", "раза", "раз") == "раз"
    assert _plural(21, "раз", "раза", "раз") == "раз"
    assert _plural(22, "раз", "раза", "раз") == "раза"
    assert _format_duration(45) == "45 сек"
    assert _format_duration(300) == "5 мин"
    assert _format_duration(3599) == "59 мин"
    assert _format_duration(3600) == "1 ч 0 мин"
    assert _format_duration(3900) == "1 ч 5 мин"
    assert _format_duration(7325) == "2 ч 2 мин"


@pytest.mark.asyncio
async def test_write_error_limiter_different_error_new_series(caplog):
    """Другая ошибка (иной тип/текст) — начало новой серии: тоже
    подробный WARNING, а не сводка предыдущей."""
    limiter = _WriteErrorLimiter(window_sec=300, clock=_FakeClock())
    with caplog.at_level(logging.WARNING, logger="app.core.telemetry"):
        limiter.note(ValueError("one"))
        limiter.note(TypeError("two"))
    messages = [record.getMessage() for record in caplog.records]
    assert len(messages) == 2
    assert all("та же ошибка" not in message for message in messages)


@pytest.mark.asyncio
async def test_write_loop_identical_errors_not_storm(caplog):
    """Интеграционно через _write_loop: 10 одинаковых ошибок INSERT в
    пределах одного окна — один подробный WARNING (ранее было бы 10 —
    шторм лога при всплеске ходов на сломанной схеме)."""
    store = TelemetryStore()
    store._queue = asyncio.Queue()
    for _ in range(10):
        store._queue.put_nowait({"turn_uid": 1})
    store._queue.put_nowait(None)

    async def failing_insert(record: dict) -> None:
        raise ValueError("Unknown column 'question_norm' in 'field list'")

    store._insert = failing_insert
    with caplog.at_level(logging.WARNING, logger="app.core.telemetry"):
        await store._write_loop()
    messages = [
        record.getMessage() for record in caplog.records
        if record.name == "app.core.telemetry"
    ]
    assert len(messages) == 1
    assert "Unknown column" in messages[0]


@pytest.mark.asyncio
async def test_write_loop_success_resets_error_series(caplog):
    """Успешная запись между одинаковыми ошибками сбрасывает состояние:
    вторая серия снова начинается с подробного WARNING."""
    store = TelemetryStore()
    store._queue = asyncio.Queue()
    for uid in (1, 2, 3):
        store._queue.put_nowait({"turn_uid": uid})
    store._queue.put_nowait(None)
    calls = {"count": 0}

    async def flaky_insert(record: dict) -> None:
        calls["count"] += 1
        if calls["count"] in (1, 3):
            raise ValueError("deadlock")
        # Вторая запись успешна — серия ошибок заканчивается.

    store._insert = flaky_insert
    with caplog.at_level(logging.WARNING, logger="app.core.telemetry"):
        await store._write_loop()
    messages = [
        record.getMessage() for record in caplog.records
        if record.name == "app.core.telemetry"
    ]
    assert len(messages) == 2
    assert all("та же ошибка" not in message for message in messages)


@pytest.mark.asyncio
async def test_log_turn_persisted_after_close(pools):
    """log_turn() + close() гарантируют запись всех ходов (async INSERT)."""
    store = TelemetryStore()
    await store.start()
    store.log_turn({
        "ts": "2026-12-07T10:00:00.123456",
        "turn_uid": 179657280000000001,
        "user_id": "101", "chat_id": "-101",
        "platform": "cli",
        "bot_id": "test_bot",
        "model": "m1",
        "question": "в" * 2000, "answer": "о" * 2000,
        "question_norm": "k" * 64, "question_norm_ver": NORMALIZATION_VERSION,
        "answer_status": "ok", "steps_used": 2, "sql_count": 1,
        "duration_sec": 1.5, "prompt_tokens": 10,
        "completion_tokens": 5, "total_tokens": 15,
        "sqls": json.dumps(["SELECT 1"]),
    })
    # Ход без turn_uid: PRIMARY KEY NOT NULL — uid сгенерирует uid_gen
    # (связь с audit.log при этом потеряна, запись не отбрасывается).
    store.log_turn({"user_id": "102", "chat_id": "102"})
    await store.close()

    inserts = _inserts(pools.pools[0])
    assert len(inserts) == 2
    # Порядок колонок: uid, ts, user_id, chat_id, platform, bot_id, model,
    # question, question_norm, question_norm_ver, answer, answer_status,
    # steps_used, sql_count, prompt_tokens, completion_tokens,
    # total_tokens, duration_sec, sqls.
    first = inserts[0][1]
    # turn_uid — ключ связи хода с audit.log/оценками, пишется в turns.uid.
    assert first[0] == 179657280000000001
    assert first[1] == datetime(2026, 12, 7, 10, 0, 0, 123456)
    assert first[2] == 101 and isinstance(first[2], int)  # str → int
    assert first[3] == -101  # отрицательный chat_id групповой переписки
    assert first[4] == "cli"  # источник хода из record
    assert first[5] == "test_bot"  # инстанс бота внутри канала
    assert first[6] == "m1"
    # Полные вопрос/ответ — целиком (2000 симв.).
    assert first[7] == "в" * 2000 and len(first[7]) == 2000
    # Ключ агрегации по нормализованному вопросу + версия правил.
    assert first[8] == "k" * 64
    assert first[9] == NORMALIZATION_VERSION
    assert first[10] == "о" * 2000 and len(first[10]) == 2000
    assert first[11] == "ok"
    assert first[12] == 2
    assert first[13] == 1
    assert first[16] == 15
    assert first[17] == 1.5
    assert json.loads(first[18]) == ["SELECT 1"]
    second = inserts[1][1]
    assert isinstance(second[0], int) and second[0] > 0  # uid сгенерирован
    assert isinstance(second[1], datetime)  # ts проставляется автоматически
    assert second[2] == 102
    # platform/bot_id/model → NULL.
    assert second[4] is None and second[5] is None and second[6] is None
    assert second[7] is None and second[10] is None  # вопрос/ответ → NULL
    # Ключ/версия нормализации отсутствуют в записи → NULL.
    assert second[8] is None and second[9] is None
    assert second[18] is None  # ход без SQL → NULL (не пустая строка)
    # uid — первая колонка INSERT.
    assert inserts[0][0].startswith("INSERT INTO turns ( uid, ts,")


@pytest.mark.asyncio
async def test_log_turn_without_start_is_noop(caplog):
    """До start() записи отбрасываются с единственным WARNING."""
    store = TelemetryStore()
    with caplog.at_level(logging.WARNING, logger="app.core.telemetry"):
        store.log_turn({"turn_uid": 1})
        store.log_turn({"turn_uid": 2})
    warnings = [
        r for r in caplog.records
        if "не запущена" in r.getMessage() and "turn_uid" in r.getMessage()
    ]
    assert len(warnings) == 1  # один раз на инстанс, не на запись


@pytest.mark.asyncio
async def test_start_fail_soft_on_conn_error(monkeypatch, caplog):
    """Ошибка подключения: start() не бросает исключение, телеметрия выкл."""
    create = AsyncMock(side_effect=OSError("connection refused"))
    monkeypatch.setattr("app.core.telemetry.aiomysql.create_pool", create)
    monkeypatch.setenv("DB_REPDIX_HOST", "db.example.com")
    monkeypatch.setenv("DB_REPDIX_USER", "repdix_rw")
    with caplog.at_level(logging.WARNING, logger="app.core.telemetry"):
        store = TelemetryStore()
        await store.start()
    assert not store.enabled
    assert store.pool is None
    assert any("не удалось инициализировать" in r.getMessage()
               for r in caplog.records)
    store.log_turn({"turn_uid": 1})  # no-op, без исключений


@pytest.mark.asyncio
async def test_start_disabled_without_config(monkeypatch, caplog):
    """Нет DB_REPDIX_HOST/USER: телеметрия выключена, create_pool не зван."""
    create = AsyncMock()
    monkeypatch.setattr("app.core.telemetry.aiomysql.create_pool", create)
    monkeypatch.delenv("DB_REPDIX_HOST", raising=False)
    monkeypatch.delenv("DB_REPDIX_USER", raising=False)
    with caplog.at_level(logging.WARNING, logger="app.core.telemetry"):
        store = TelemetryStore()
        await store.start()
    assert not store.enabled
    create.assert_not_awaited()
    assert any("не настроены" in r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
async def test_start_idempotent_and_restart(pools):
    """Повторный start() не создаёт второй писатель; после close() — да."""
    store = TelemetryStore()
    await store.start()
    writer1 = store._writer
    await store.start()
    assert store._writer is writer1
    assert len(pools.pools) == 1  # идемпотентность — без второго пула

    store.log_turn({"turn_uid": 1, "user_id": "1", "chat_id": "1"})
    await store.close()
    await store.close()  # повторный close() безопасен
    assert not store.enabled
    assert store.pool is None
    assert pools.pools[0].closed

    await store.start()
    assert len(pools.pools) == 2  # после рестарта — новый пул
    store.log_turn({"turn_uid": 2, "user_id": "2", "chat_id": "2"})
    await store.close()
    assert len(_inserts(pools.pools[0])) == 1
    assert len(_inserts(pools.pools[1])) == 1


@pytest.mark.asyncio
async def test_non_numeric_id_skips_row(pools, caplog):
    """Нечисловой user_id/chat_id: ход не пишется, WARNING со счётчиком."""
    store = TelemetryStore()
    await store.start()
    with caplog.at_level(logging.WARNING, logger="app.core.telemetry"):
        store.log_turn({"turn_uid": 1, "user_id": "abc", "chat_id": "1"})
        store.log_turn({"turn_uid": 2, "user_id": "2", "chat_id": ""})
        store.log_turn({"turn_uid": 3, "user_id": "3", "chat_id": "3"})
    await store.close()
    inserts = _inserts(pools.pools[0])
    assert len(inserts) == 1  # записан только валидный ход
    assert inserts[0][1][2] == 3  # user_id — третья колонка (после uid, ts)
    assert store._skipped == 2
    warnings = [
        r for r in caplog.records if "нечисловой" in r.getMessage()
    ]
    assert len(warnings) == 1  # первый пропуск — залогирован (счётчик 1)


@pytest.mark.asyncio
async def test_long_fields_truncated_to_column_size(pools):
    """Поля длиннее колонок обрезаются (строгий режим MySQL иначе отклонил бы строку)."""
    store = TelemetryStore()
    await store.start()
    store.log_turn({
        "user_id": "1", "chat_id": "1",
        "platform": "p" * 40,
        "bot_id": "b" * 100,
        "model": "m" * 200,
        "question": "к" * (_TEXT_LIMIT + 50),
        "question_norm": "n" * 100,
        "answer": "о" * 100,
        "answer_status": "ok",
    })
    await store.close()
    params = _inserts(pools.pools[0])[0][1]
    assert isinstance(params[0], int) and params[0] > 0  # uid сгенерирован
    assert len(params[4]) == 16   # platform VARCHAR(16)
    assert len(params[5]) == 64   # bot_id VARCHAR(64)
    assert len(params[6]) == 128  # model VARCHAR(128)
    assert len(params[7]) == _TEXT_LIMIT  # вопрос обрезан до оборотного капа
    assert len(params[8]) == 64   # question_norm CHAR(64) (sha256-hex)
    assert params[10] == "о" * 100  # ответ короче капа — без изменений
    assert len(params[11]) == 2   # answer_status не обрезан
    assert params[19] is None     # app_version не передан → NULL


@pytest.mark.asyncio
async def test_queue_overflow_drops_record():
    """Переполнение очереди: запись отбрасывается, счётчик растёт."""
    store = TelemetryStore()
    store._started = True
    store._queue = asyncio.Queue(maxsize=1)  # писатель не запускаем
    store.log_turn({"turn_uid": 1})
    store.log_turn({"turn_uid": 2})  # очередь заполнена -> drop
    assert store._dropped == 1
    assert store._queue.qsize() == 1


@pytest.mark.asyncio
async def test_port_and_db_name_from_env(monkeypatch, pools):
    """DB_REPDIX_PORT/DB_REPDIX_NAME из env; пустые — значения по умолчанию."""
    store = TelemetryStore()
    await store.start()
    assert pools.pools[0].init_kwargs["port"] == 3306
    assert pools.pools[0].init_kwargs["db"] == "db_repdix"
    await store.close()

    monkeypatch.setenv("DB_REPDIX_PORT", "3307")
    monkeypatch.setenv("DB_REPDIX_NAME", "custom_db")
    store2 = TelemetryStore()
    await store2.start()
    assert pools.pools[1].init_kwargs["port"] == 3307
    assert pools.pools[1].init_kwargs["db"] == "custom_db"
    await store2.close()


# ------------------------------------------------------------------
# Интеграция с engine
# ------------------------------------------------------------------

def test_accumulate_usage_sums_across_calls():
    """_accumulate_usage суммирует usage и игнорирует некорректные значения."""
    engine = _make_engine()
    state = engine.sessions.get("123")

    engine._accumulate_usage(state, {
        "usage": {"prompt_tokens": 10, "completion_tokens": 5,
                  "total_tokens": 15},
    })
    engine._accumulate_usage(state, {
        "usage": {"prompt_tokens": 20, "completion_tokens": 5,
                  "total_tokens": 25},
    })
    assert state.current_turn_usage == {
        "prompt_tokens": 30, "completion_tokens": 10, "total_tokens": 40,
    }

    # None, пустой ответ, отсутствующий/битый usage — без изменений.
    engine._accumulate_usage(state, None)
    engine._accumulate_usage(state, {})
    engine._accumulate_usage(state, {"usage": None})
    engine._accumulate_usage(state, {"usage": {"prompt_tokens": -1,
                                               "completion_tokens": "x"}})
    assert state.current_turn_usage == {
        "prompt_tokens": 30, "completion_tokens": 10, "total_tokens": 40,
    }


def test_log_audit_duplicates_summary_to_telemetry():
    """_log_audit дублирует сводку хода в телеметрию (превью ≤ 500)."""
    engine = _make_engine()
    engine.telemetry = MagicMock()
    state = engine.sessions.get("123")
    state.current_turn_uid = 179657280000000001
    state.current_turn_step = 2
    state.current_turn_sql_count = 1
    state.current_turn_started_at = "2026-12-07T10:00:00"
    state.last_model_used = "test-model"
    state.current_turn_usage = {
        "prompt_tokens": 100, "completion_tokens": 50, "total_tokens": 150,
    }
    state.current_turn_sqls = ["SELECT 1", "SELECT 2"]

    engine._log_audit(state, _msg("в" * 600), "в" * 600, "о" * 600)

    engine.telemetry.log_turn.assert_called_once()
    record = engine.telemetry.log_turn.call_args[0][0]
    assert record["turn_uid"] == 179657280000000001
    assert record["user_id"] == "123"
    assert record["model"] == "test-model"
    # Полные текст вопроса и ответа уходят в телеметрию целиком.
    assert record["question"] == "в" * 600
    assert record["answer"] == "о" * 600
    # Ключ агрегации по нормализованному вопросу + версия правил
    # нормализации (детерминированный GROUP BY без пересчёта по истории).
    assert record["question_norm"] == question_norm_key("в" * 600)
    assert record["question_norm_ver"] == NORMALIZATION_VERSION
    assert record["answer_status"] == "ok"
    assert record["steps_used"] == 2
    assert record["sql_count"] == 1
    assert record["duration_sec"] is not None
    assert record["total_tokens"] == 150
    # SQL хода — JSON-список (источник для /faq approve).
    assert json.loads(record["sqls"]) == ["SELECT 1", "SELECT 2"]
    assert record["app_version"] == APP_VERSION


def test_log_audit_empty_question_norm_none():
    """Пустой вопрос: ключ нормализации NULL (не пустая строка), версия пишется.

    Ход с пустым вопросом не блокируется и не получает «мусорного» ключа:
    question_norm остаётся NULL, question_norm_ver — текущая версия
    (бэкфилл backfill_question_norm.py такую строку пропускает — сходимость).
    """
    engine = _make_engine()
    engine.telemetry = MagicMock()
    state = engine.sessions.get("123")

    engine._log_audit(state, _msg("   "), "", "ответ")

    engine.telemetry.log_turn.assert_called_once()
    record = engine.telemetry.log_turn.call_args[0][0]
    assert record["question_norm"] is None
    assert record["question_norm_ver"] == NORMALIZATION_VERSION


def test_log_audit_uses_model_display_name():
    """turns.model — фактическое имя модели (current_model_display), не алиас."""
    engine = _make_engine()
    engine.telemetry = MagicMock()
    state = engine.sessions.get("123")
    state.current_turn_uid = 179657280000000002
    # Алиас конфигурации (то, что пишет last_model_used) и фактическое
    # имя модели (model_name из models.yaml) — разные значения.
    state.last_model_used = "tool_calling_model"
    state.current_model_display = "deepseek-chat"

    engine._log_audit(state, _msg("вопрос"), "вопрос", "ответ")

    engine.telemetry.log_turn.assert_called_once()
    record = engine.telemetry.log_turn.call_args[0][0]
    assert record["model"] == "deepseek-chat"


def test_display_model_fail_soft():
    """_display_model: без llm_client или без get_model_display — алиас."""
    engine = _make_engine()
    # llm_client=None (конструктор _make_engine) — возвращается алиас.
    assert engine._display_model("tool_calling_model") == "tool_calling_model"

    class LegacyLLM:
        """Клиент без get_model_display (старый интерфейс)."""

    engine.llm_client = LegacyLLM()
    assert engine._display_model("tool_calling_model") == "tool_calling_model"


@pytest.mark.asyncio
async def test_process_message_resets_turn_usage():
    """Новый ход обнуляет накопленные токены предыдущего."""
    engine = _make_engine()
    engine.db_manager = MagicMock()
    engine.db_manager.get_schemas = AsyncMock(return_value=[])
    engine.db_manager.get_table_list = AsyncMock(return_value=[])
    engine.db_manager.get_db_config = MagicMock(return_value={})
    engine.db_manager.get_db_type = MagicMock(return_value="mysql")

    state = engine.sessions.get("123")
    state.current_db = "db"
    state.current_turn_usage = {"total_tokens": 999}

    await engine.process_message(_msg("/tokens"))

    assert engine.sessions.get("123").current_turn_usage == {}
