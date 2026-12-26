# tests/test_faq_journal.py
from __future__ import annotations

dv_file_version = '261225.01'
"""Тесты журнала действий по /faq (app/core/faq_journal.py).

Покрытие (живые БД и сеть не используются — пул aiomysql заменён моком):
- log_faq_action: INSERT в faq_actions (состав и параметры записи, 14
  полей, включая app_version), fail-open при ошибке БД (WARNING вместо исключения), пропуск
  при pool=None и при неизвестном типе действия, кап текстов контекста
  (_CONTEXT_TEXT_LIMIT), question_norm из текста вопроса (пустой → None);
- константы ACTION_* перечислены в COMMENT схемы faq_actions
  (app/core/telemetry.py::_SCHEMA_FAQ_ACTIONS).
"""

import json
from datetime import datetime

import pytest

from app.core.faq_journal import (
    _ACTIONS,
    _CONTEXT_TEXT_LIMIT,
    ACTION_APPROVE,
    ACTION_MATCH_FALSE_POSITIVE,
    ACTION_MATCH_MISS,
    ACTION_MERGE,
    ACTION_SPLIT,
    log_faq_action,
)
from app.core.faq_report import question_norm_key
from app.core.telemetry import _SCHEMA_FAQ_ACTIONS


class _FakeCursor:
    """Мок курсора aiomysql: журнал запросов и управляемая ошибка."""

    def __init__(self, pool: "FakeJournalPool") -> None:
        self._pool = pool
        self._rows: list[tuple] = []

    async def execute(self, sql: str, params: tuple | None = None) -> None:
        self._pool.queries.append((" ".join(sql.split()), params))
        if self._pool.error is not None:
            raise self._pool.error

    async def fetchall(self) -> list:
        return self._rows


class _FakeContext:
    """Асинхронный контекст-менеджер: при входе отдаёт оборачиваемый объект."""

    def __init__(self, target) -> None:
        self._target = target

    async def __aenter__(self):
        return self._target

    async def __aexit__(self, *args) -> bool:
        return False


class _FakeConn:
    """Мок соединения aiomysql: используется только cursor()."""

    def __init__(self, pool: "FakeJournalPool") -> None:
        self._pool = pool

    def cursor(self) -> _FakeContext:
        return _FakeContext(_FakeCursor(self._pool))


class FakeJournalPool:
    """Мок пула aiomysql: журнал запросов (sql, params) и управляемая ошибка."""

    def __init__(self) -> None:
        self.queries: list[tuple[str, tuple | None]] = []
        self.error: Exception | None = None

    def acquire(self) -> _FakeContext:
        return _FakeContext(_FakeConn(self))


@pytest.mark.asyncio
async def test_log_faq_action_inserts_full_context():
    """approve: все поля контекста попадают в запись (14 параметров)."""
    pool = FakeJournalPool()
    ok = await log_faq_action(
        pool,
        ACTION_APPROVE,
        actor_id="123",
        group_index=2,
        question="Кто работал на прошлой неделе?",
        details={"updated": False, "source_ts": "2026-12-01T10:00:00"},
    )
    assert ok is True
    assert len(pool.queries) == 1
    sql, params = pool.queries[0]
    assert sql.startswith("INSERT INTO faq_actions")
    assert len(params) == 14  # по числу колонок faq_actions
    (uid, ts, action, actor_id, turn_uid, group_index, question,
     question_norm, candidate_question, candidate_uid, overlap,
     threshold, details, app_version) = params
    assert isinstance(uid, int) and uid > 0  # uid_gen (18-значный)
    assert isinstance(ts, datetime)
    assert action == "approve"
    assert actor_id == 123  # str → int на границе записи
    assert turn_uid is None
    assert group_index == 2
    assert question == "Кто работал на прошлой неделе?"
    assert question_norm == question_norm_key(
        "Кто работал на прошлой неделе?",
    )
    assert candidate_question is None
    assert candidate_uid is None
    assert overlap is None
    assert threshold is None
    assert json.loads(details) == {
        "updated": False, "source_ts": "2026-12-01T10:00:00",
    }
    from app.core.settings import APP_VERSION
    assert app_version == APP_VERSION


@pytest.mark.asyncio
async def test_log_faq_action_match_event_context():
    """Событие матчинга: кандидат, overlap и threshold — в записи."""
    pool = FakeJournalPool()
    ok = await log_faq_action(
        pool,
        ACTION_MATCH_MISS,
        question="кто работал в цеху",
        candidate_question="кто работал",
        candidate_uid=987654321,
        overlap=0.4,
        threshold=0.5,
    )
    assert ok is True
    _, params = pool.queries[0]
    assert params[2] == "match_miss"
    assert params[8] == "кто работал"
    assert params[9] == 987654321
    assert params[10] == 0.4
    assert params[11] == 0.5


@pytest.mark.asyncio
async def test_log_faq_action_false_positive_context():
    """Ложное срабатывание: тип действия и контекст записываются как есть."""
    pool = FakeJournalPool()
    ok = await log_faq_action(
        pool,
        ACTION_MATCH_FALSE_POSITIVE,
        actor_id="777",
        question="кто работал",
        candidate_question="кто работал вчера",
        overlap=0.8,
        threshold=0.5,
        details={"verdict": "different"},
    )
    assert ok is True
    _, params = pool.queries[0]
    assert params[2] == "match_false_positive"
    assert params[3] == 777
    assert json.loads(params[12]) == {"verdict": "different"}


@pytest.mark.asyncio
async def test_log_faq_action_fail_open_on_db_error():
    """Ошибка БД не роняет основной сценарий: False вместо исключения."""
    pool = FakeJournalPool()
    pool.error = RuntimeError("mysql is gone")
    assert await log_faq_action(pool, ACTION_MERGE, question="q") is False


@pytest.mark.asyncio
async def test_log_faq_action_skips_without_pool_and_unknown_action():
    """pool=None и неизвестный тип действия — пропуск записи (fail-open)."""
    assert await log_faq_action(None, ACTION_SPLIT, question="q") is False
    pool = FakeJournalPool()
    assert await log_faq_action(pool, "hack", question="q") is False
    assert pool.queries == []


@pytest.mark.asyncio
async def test_log_faq_action_truncates_context_and_empty_question():
    """Тексты контекста обрезаются до _CONTEXT_TEXT_LIMIT; пустой вопрос
    → question_norm NULL (запись пишется без ключа)."""
    pool = FakeJournalPool()
    await log_faq_action(
        pool,
        ACTION_APPROVE,
        question="x" * (_CONTEXT_TEXT_LIMIT + 100),
        candidate_question="y" * (_CONTEXT_TEXT_LIMIT + 100),
    )
    _, params = pool.queries[0]
    assert len(params[6]) == _CONTEXT_TEXT_LIMIT
    assert len(params[8]) == _CONTEXT_TEXT_LIMIT
    await log_faq_action(pool, ACTION_APPROVE, question="")
    _, params = pool.queries[1]
    assert params[6] == ""
    assert params[7] is None


def test_action_constants_listed_in_schema_comment():
    """Все типы действий журнала перечислены в COMMENT схемы faq_actions."""
    for action in _ACTIONS:
        assert action in _SCHEMA_FAQ_ACTIONS
