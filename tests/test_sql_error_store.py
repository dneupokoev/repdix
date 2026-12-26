# tests/test_sql_error_store.py
from __future__ import annotations

dv_file_version = '261225.01'
"""Тесты журнала падения SQL-запросов (app/core/sql_error_store.py) и
их интеграции в engine.

Покрытие (живые БД и сеть не используются — пул aiomysql заменён моком):
- log_sql_error: INSERT в sql_errors (состав и параметры записи: uid из
  uid_gen первым, str → int для ID, капы текстов), fail-open при ошибке
  БД (WARNING вместо исключения), пропуск при pool=None, при неизвестном
  типе ошибки и при неизвестном источнике; нечисловые ID → None;
- classify_sql_error / is_timeout_error: квалифицировка таймаута
  (серверный MAX_EXECUTION_TIME, клиентский wait_for), ошибок драйвера
  (aiomysql.Error) и прочих исключений; приоритет таймаута над типом
  драйвера;
- fetch_error_report: пять выборок (total, by_type, by_db, by_model,
  recent) с ограничением периода;
- build_error_report: пустой отчёт, итоговая строка, разрезы по БД и
  моделям, последние события с turn_uid;
- DDL: sql_errors входит в _SCHEMAS telemetry, типы и источники
  перечислены в COMMENT схемы;
- engine: команда /errors (запрет не-админу, проверка аргументов,
  выключенная телеметрия, чтение журнала), запись падения в журнал из
  ветки except ручного /sql (таймаут и ошибка БД).
"""

from datetime import datetime
from unittest.mock import AsyncMock, MagicMock

import aiomysql
import pytest

from app.core.engine import RepdixEngine
from app.core.settings import APP_VERSION
from app.core.sql_error_store import (
    _ERROR_TEXT_LIMIT,
    _SQL_TEXT_LIMIT,
    ERROR_TYPE_DB,
    ERROR_TYPE_OTHER,
    ERROR_TYPE_TIMEOUT,
    build_error_report,
    classify_sql_error,
    fetch_error_report,
    is_timeout_error,
    log_sql_error,
)
from app.core.telemetry import _SCHEMAS, _SCHEMA_SQL_ERRORS
from app.interfaces.base import ChatMessage

# 18-значный uid хода (формат app/core/uid_gen.py) для тестов.
TURN_UID = 179657280000000001


class _FakeCursor:
    """Мок курсора aiomysql: журнал execute и очередь результатов."""

    def __init__(self, journal: list, results: list | None,
                 error: Exception | None = None) -> None:
        self._journal = journal
        self._results = list(results or [])
        self._error = error

    async def execute(self, sql: str, params: tuple | None = None) -> None:
        if self._error is not None:
            raise self._error
        self._journal.append((" ".join(sql.split()), params))

    async def fetchall(self) -> list:
        return self._results.pop(0) if self._results else []


class _FakeContext:
    """Асинхронный контекст-менеджер: при входе отдаёт оборачиваемый объект."""

    def __init__(self, obj: object) -> None:
        self._obj = obj

    async def __aenter__(self) -> object:
        return self._obj

    async def __aexit__(self, *exc: object) -> bool:
        return False


class _FakeConn:
    """Мок соединения aiomysql: только cursor()."""

    def __init__(self, journal: list, results: list | None,
                 error: Exception | None) -> None:
        self._journal = journal
        self._results = results
        self._error = error

    def cursor(self) -> _FakeContext:
        return _FakeContext(_FakeCursor(self._journal, self._results,
                                        self._error))


class FakePool:
    """Мок пула aiomysql: журнал SQL, результаты выборок, режим ошибок."""

    def __init__(self, results: list | None = None,
                 execute_error: Exception | None = None) -> None:
        self.journal: list[tuple[str, tuple | None]] = []
        self._results = results
        self._execute_error = execute_error

    def acquire(self) -> _FakeContext:
        conn = _FakeConn(self.journal, self._results, self._execute_error)
        return _FakeContext(conn)


# ------------------------------------------------------------------
# log_sql_error
# ------------------------------------------------------------------

@pytest.mark.asyncio
async def test_log_sql_error_insert_params():
    """Полный состав записи: uid из uid_gen первым, str → int, поля по
    порядку колонок INSERT."""
    pool = FakePool()
    ok = await log_sql_error(
        pool,
        turn_uid=str(TURN_UID),
        user_id="101",
        chat_id="-101",
        platform="telegram",
        bot_id="@repdix_bot",
        model="m1",
        db_name="db1",
        source="llm",
        step=3,
        sql="SELECT 1",
        error_type=ERROR_TYPE_TIMEOUT,
        error_text="Query timeout exceeded",
        duration_ms=1500.5,
    )
    assert ok is True
    assert len(pool.journal) == 1
    sql_text, params = pool.journal[0]
    assert sql_text.startswith("INSERT INTO sql_errors")
    # Порядок: uid, ts, turn_uid, user_id, chat_id, platform, bot_id,
    # model, db_name, source, step, sql_text, error_type, error_text,
    # duration_ms, app_version.
    assert isinstance(params[0], int) and params[0] > 0
    assert isinstance(params[1], datetime)
    assert params[2] == TURN_UID  # str → int
    assert params[3] == 101
    assert params[4] == -101
    assert params[5] == "telegram"
    assert params[6] == "@repdix_bot"
    assert params[7] == "m1"
    assert params[8] == "db1"
    assert params[9] == "llm"
    assert params[10] == 3
    assert params[11] == "SELECT 1"
    assert params[12] == ERROR_TYPE_TIMEOUT
    assert params[13] == "Query timeout exceeded"
    assert params[14] == 1500.5
    assert params[15] == APP_VERSION


@pytest.mark.asyncio
async def test_log_sql_error_none_pool():
    """Телеметрия выключена (pool=None) — пропуск без записи."""
    assert await log_sql_error(None, error_type=ERROR_TYPE_TIMEOUT) is False


@pytest.mark.asyncio
async def test_log_sql_error_unknown_type_and_source():
    """Неизвестный тип ошибки или источник — пропуск с WARNING, без INSERT."""
    pool = FakePool()
    assert await log_sql_error(pool, error_type="boom") is False
    assert await log_sql_error(
        pool, error_type=ERROR_TYPE_TIMEOUT, source="cron",
    ) is False
    assert pool.journal == []


@pytest.mark.asyncio
async def test_log_sql_error_fail_open():
    """Ошибка БД при записи — False и WARNING, исключение не поднимается."""
    pool = FakePool(execute_error=RuntimeError("mysql down"))
    assert await log_sql_error(
        pool, error_type=ERROR_TYPE_DB, error_text="boom",
    ) is False


@pytest.mark.asyncio
async def test_log_sql_error_truncation_and_bad_ids():
    """Капы текстов и нечисловые ID: запись survives, хвосты обрезаны."""
    pool = FakePool()
    await log_sql_error(
        pool,
        user_id="abc",
        chat_id=None,
        sql="S" * (_SQL_TEXT_LIMIT + 1000),
        error_type=ERROR_TYPE_OTHER,
        error_text="E" * (_ERROR_TEXT_LIMIT + 1000),
    )
    _, params = pool.journal[0]
    assert params[3] is None  # нечисловой user_id → None
    assert params[4] is None
    assert len(params[11]) == _SQL_TEXT_LIMIT
    assert len(params[13]) == _ERROR_TEXT_LIMIT


# ------------------------------------------------------------------
# classify_sql_error / is_timeout_error
# ------------------------------------------------------------------

def test_classify_timeout_variants():
    """Таймаут распознаётся по тексту: клиентский wait_for, серверный
    MAX_EXECUTION_TIME, произвольный текст со 'timeout'."""
    assert is_timeout_error("Query timeout exceeded (15 sec)") is True
    assert is_timeout_error("... MAX_EXECUTION_TIME ...") is True
    assert is_timeout_error("Lost connection to MySQL") is False
    assert classify_sql_error(
        TimeoutError("Query timeout exceeded (15 sec)"),
    ) == ERROR_TYPE_TIMEOUT
    assert classify_sql_error(
        Exception("Statement canceled due to MAX_EXECUTION_TIME"),
    ) == ERROR_TYPE_TIMEOUT


def test_classify_db_and_other():
    """Ошибки драйвера → db_error, прочие → other; таймаут приоритетнее
    типа драйвера (даже если его поднял aiomysql)."""
    assert classify_sql_error(aiomysql.Error("boom")) == ERROR_TYPE_DB
    assert classify_sql_error(ValueError("x")) == ERROR_TYPE_OTHER
    assert classify_sql_error(
        aiomysql.Error("lock wait timeout exceeded"),
    ) == ERROR_TYPE_TIMEOUT


# ------------------------------------------------------------------
# fetch_error_report / build_error_report
# ------------------------------------------------------------------

@pytest.mark.asyncio
async def test_fetch_error_report_aggregates():
    """Пять выборок: total, by_type, by_db, by_model, recent — все с
    ограничением периода (ts >= cutoff)."""
    pool = FakePool(results=[
        [(7,)],  # SELECT COUNT(*)
        [("timeout", 5), ("db_error", 2)],  # GROUP BY error_type
        [("db1", 4), ("", 3)],  # GROUP BY db_name
        [("m1", 5), ("", 2)],  # GROUP BY model
        [(datetime(2026, 12, 7, 10, 0), TURN_UID, "timeout", "db1", "llm",
          3, "SELECT COUNT(*) FROM t", "Query timeout exceeded")],  # recent
    ])
    data = await fetch_error_report(pool, 30)
    assert data["total"] == 7
    assert data["by_type"] == [
        {"type": "timeout", "count": 5}, {"type": "db_error", "count": 2},
    ]
    assert data["by_db"] == [{"db": "db1", "count": 4}, {"db": "", "count": 3}]
    assert data["by_model"] == [
        {"model": "m1", "count": 5}, {"model": "", "count": 2},
    ]
    assert len(data["recent"]) == 1
    assert data["recent"][0]["turn_uid"] == TURN_UID
    assert data["recent"][0]["type"] == "timeout"
    assert len(pool.journal) == 5
    assert all("ts >= %s" in sql for sql, _ in pool.journal)


def test_build_report_empty():
    """Без падений — заголовок с периодом и сообщение об отсутствии."""
    text = build_error_report({"total": 0, "by_type": []}, 30)
    assert "Ошибки SQL за период 30 дн." in text
    assert "Всего: 0" in text
    assert "Падений SQL за период нет." in text


def test_build_report_full():
    """Итоговая строка, разрезы по БД/моделям, последние события."""
    data = {
        "total": 7,
        "by_type": [{"type": "timeout", "count": 5},
                    {"type": "db_error", "count": 2}],
        "by_db": [{"db": "db1", "count": 4}],
        "by_model": [{"model": "m1", "count": 5}],
        "recent": [{
            "ts": datetime(2026, 12, 7, 10, 0), "turn_uid": TURN_UID,
            "type": "timeout", "db": "db1", "source": "llm", "step": 3,
            "sql": "SELECT COUNT(*) FROM big_table",
            "error": "Query timeout exceeded (15 sec)",
        }],
    }
    text = build_error_report(data, 7)
    assert "Ошибки SQL за период 7 дн." in text
    assert "Всего: 7" in text
    assert "таймауты: 5" in text
    assert "ошибки БД: 2" in text
    assert "По БД: db1 — 4" in text
    assert "По моделям: m1 — 5" in text
    assert "Последние события:" in text
    assert f"turn_uid={TURN_UID}" in text
    assert "SELECT COUNT(*) FROM big_table" in text


# ------------------------------------------------------------------
# DDL
# ------------------------------------------------------------------

def test_schema_sql_errors_in_schemas():
    """sql_errors создаётся при start() вместе с остальными таблицами."""
    assert _SCHEMA_SQL_ERRORS in _SCHEMAS


def test_schema_mentions_types_and_sources():
    """Типы ошибок и источники перечислены в COMMENT схемы (значения
    колонок error_type/source)."""
    ddl = _SCHEMA_SQL_ERRORS
    for value in (ERROR_TYPE_TIMEOUT, ERROR_TYPE_DB, ERROR_TYPE_OTHER,
                  "llm", "manual"):
        assert value in ddl


# ------------------------------------------------------------------
# engine: /errors и запись падения из ветки except /sql
# ------------------------------------------------------------------

def _make_engine(admin: bool = True) -> RepdixEngine:
    """Движок с MagicMock user_manager и включённой (мок) телеметрией."""
    um = MagicMock()
    um.is_admin.return_value = admin
    um.is_user_active.return_value = True
    um.get_user_roles.return_value = ["admin"] if admin else ["sql_executor"]
    engine = RepdixEngine(
        db_manager=None, llm_client=None, cache_manager=None,
        user_manager=um,
    )
    engine.telemetry = MagicMock()
    engine.telemetry.enabled = True
    engine.telemetry.pool = MagicMock()
    return engine


def _msg(text: str) -> ChatMessage:
    return ChatMessage(user_id="123", chat_id="123", text=text)


@pytest.mark.asyncio
async def test_errors_command_forbidden_for_non_admin():
    """Не-админ получает отказ (команда админская, как /faq и /feedback)."""
    engine = _make_engine(admin=False)
    resp = await engine.process_message(_msg("/errors"))
    assert "только администратору" in resp.text


@pytest.mark.asyncio
async def test_errors_command_usage_and_range():
    """Некорректный аргумент — подсказка использования; вне 1–365 — отказ."""
    engine = _make_engine()
    resp = await engine.process_message(_msg("/errors abc"))
    assert "Использование: /errors" in resp.text
    resp = await engine.process_message(_msg("/errors 400"))
    assert "от 1 до 365" in resp.text


@pytest.mark.asyncio
async def test_errors_report_telemetry_disabled():
    """Выключенная телеметрия — внятное сообщение, команда не падает."""
    engine = _make_engine()
    engine.telemetry.enabled = False
    resp = await engine.process_message(_msg("/errors"))
    assert "Телеметрия пуста или выключена" in resp.text


@pytest.mark.asyncio
async def test_errors_report_via_command(monkeypatch):
    """Админ с включённой телеметрией читает журнал за период."""
    engine = _make_engine()
    fetch = AsyncMock(return_value={
        "total": 2,
        "by_type": [{"type": "timeout", "count": 2}],
        "by_db": [], "by_model": [], "recent": [],
    })
    monkeypatch.setattr("app.core.engine.fetch_error_report", fetch)
    resp = await engine.process_message(_msg("/errors 7"))
    fetch.assert_awaited_once_with(engine.telemetry.pool, 7)
    assert "Всего: 2" in resp.text
    assert "таймауты: 2" in resp.text


@pytest.mark.asyncio
async def test_sql_error_logged_on_timeout(monkeypatch):
    """Падение execute_query в ручном /sql фиксируется в журнале:
    source=manual, таймаут квалифицирован, контекст хода передан."""
    engine = _make_engine()
    engine.db_manager = MagicMock()
    engine.db_manager.execute_query = AsyncMock(
        side_effect=TimeoutError("Query timeout exceeded (15 sec)"),
    )
    engine.sessions.get("123").current_db = "testdb"
    log = AsyncMock(return_value=True)
    monkeypatch.setattr("app.core.engine.log_sql_error", log)
    resp = await engine.process_message(_msg("/sql SELECT 1"))
    assert "слишком долго" in resp.text
    log.assert_awaited_once()
    assert log.await_args.args[0] is engine.telemetry.pool
    kwargs = log.await_args.kwargs
    assert kwargs["source"] == "manual"
    assert kwargs["error_type"] == ERROR_TYPE_TIMEOUT
    assert kwargs["db_name"] == "testdb"
    assert kwargs["sql"] == "SELECT 1"
    assert kwargs["turn_uid"]


@pytest.mark.asyncio
async def test_sql_error_classified_as_db_error(monkeypatch):
    """Ошибка драйвера в ручном /sql — db_error в журнале."""
    engine = _make_engine()
    engine.db_manager = MagicMock()
    engine.db_manager.execute_query = AsyncMock(
        side_effect=aiomysql.Error("boom"),
    )
    engine.sessions.get("123").current_db = "testdb"
    log = AsyncMock(return_value=True)
    monkeypatch.setattr("app.core.engine.log_sql_error", log)
    await engine.process_message(_msg("/sql SELECT 1"))
    log.assert_awaited_once()
    assert log.await_args.kwargs["error_type"] == ERROR_TYPE_DB
