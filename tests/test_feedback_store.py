# tests/test_feedback_store.py
from __future__ import annotations

dv_file_version = '261225.01'
"""Тесты оценок ответов бота (app/core/feedback_store.py) и их интеграции в engine.

Ключи таблицы turn_feedback — 18-значные uid (app/core/uid_gen.py):
собственный ``uid`` оценки и ссылка ``turn_uid`` на ``turns.uid``.

Покрытие (живые БД и сеть не используются — пул aiomysql заменён моком):
- save_rating: None-пул, невалидная оценка, отсутствующий turn_uid,
  нечисловые ID (отказ + WARNING), успех (UPSERT-параметры: uid из
  uid_gen первым, обрезка полей, str → int), ошибка БД → False;
- save_comment: None-пул, нечисловой ID, успех (rowcount > 0), оценка
  не найдена (rowcount = 0) → False, ошибка БД → False;
- fetch_turn_meta: None-пул → None, маппинг строки, отсутствие хода →
  None, ошибка БД пробрасывается (решает engine);
- fetch_feedback_report: агрегаты по rating/моделям и последние плохие
  оценки, сортировка моделей по убыванию доли плохих;
- build_feedback_report: пустой отчёт, итоговая строка, разрез по
  моделям с флагом «⚠», последние 👎 с комментариями и обрезкой превью;
- _plural: русские формы числительных;
- engine: индекс меты ходов (_remember_turn_meta — кап/вытеснение),
  клавиатура _build_feedback_markup, rate_turn (проверки владельца,
  фолбэк в БД, отказ при выключенной телеметрии), save_feedback_comment,
  _feedback_report.
"""

import logging
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.core.engine import _TURN_META_LIMIT, RepdixEngine
from app.core.settings import APP_VERSION
from app.core.feedback_store import (
    build_feedback_report,
    fetch_feedback_report,
    fetch_turn_meta,
    save_comment,
    save_rating,
)
from app.interfaces.base import ChatMessage

# 18-значные uid ходов (формат app/core/uid_gen.py) для тестов.
TURN_UID_1 = 179657280000000001
TURN_UID_2 = 179657280000000002


class _FakeCursor:
    """Мок курсора aiomysql: журнал execute, очередь результатов, rowcount."""

    def __init__(self, journal: list, results: list | None,
                 rowcount: int = 1, error: Exception | None = None) -> None:
        self._journal = journal
        self._results = list(results or [])
        self.rowcount = rowcount
        self._error = error

    async def execute(self, sql: str, params: tuple | None = None) -> None:
        if self._error is not None:
            raise self._error
        self._journal.append((" ".join(sql.split()), params))

    async def fetchall(self) -> list:
        return self._results.pop(0) if self._results else []

    async def fetchone(self):
        return self._results.pop(0) if self._results else None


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
                 rowcount: int, error: Exception | None) -> None:
        self._journal = journal
        self._results = results
        self._rowcount = rowcount
        self._error = error

    def cursor(self) -> _FakeContext:
        return _FakeContext(_FakeCursor(
            self._journal, self._results, self._rowcount, self._error,
        ))


class FakePool:
    """Мок пула aiomysql: журнал SQL, результаты выборок, режимы ошибок."""

    def __init__(self, results: list | None = None, rowcount: int = 1,
                 acquire_error: Exception | None = None,
                 execute_error: Exception | None = None) -> None:
        self.journal: list[tuple[str, tuple | None]] = []
        self._results = results
        self._rowcount = rowcount
        self._acquire_error = acquire_error
        self._execute_error = execute_error

    def acquire(self) -> _FakeContext:
        if self._acquire_error is not None:
            raise self._acquire_error
        conn = _FakeConn(
            self.journal, self._results, self._rowcount, self._execute_error,
        )
        return _FakeContext(conn)


def _make_engine() -> RepdixEngine:
    """Движок с MagicMock user_manager и включённой (мок) телеметрией."""
    um = MagicMock()
    um.is_admin.return_value = True
    um.is_user_active.return_value = True
    um.get_user_roles.return_value = ["admin"]
    engine = RepdixEngine(
        db_manager=None, llm_client=None, cache_manager=None,
        user_manager=um,
    )
    engine.telemetry = MagicMock()
    engine.telemetry.enabled = True
    engine.telemetry.pool = MagicMock()
    return engine


# ------------------------------------------------------------------
# save_rating
# ------------------------------------------------------------------

@pytest.mark.asyncio
async def test_save_rating_none_pool():
    """Без пула (телеметрия выключена) — False, без исключения."""
    ok = await save_rating(
        None, turn_uid=TURN_UID_1, user_id="1", chat_id="1",
        model="m", question_preview="в", rating="up",
    )
    assert ok is False


@pytest.mark.asyncio
async def test_save_rating_invalid_rating(caplog):
    """Оценка вне шкалы up/down — отклонение с WARNING, без SQL."""
    pool = FakePool()
    with caplog.at_level(logging.WARNING, logger="app.core.feedback_store"):
        ok = await save_rating(
            pool, turn_uid=TURN_UID_1, user_id="1", chat_id="1",
            model="m", question_preview="в", rating="maybe",
        )
    assert ok is False
    assert pool.journal == []
    assert any("некорректная оценка" in r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
async def test_save_rating_missing_turn_uid(caplog):
    """Отсутствующий turn_uid (0) — отклонение: связь с ходом обязательна."""
    pool = FakePool()
    with caplog.at_level(logging.WARNING, logger="app.core.feedback_store"):
        ok = await save_rating(
            pool, turn_uid=0, user_id="1", chat_id="1",
            model="m", question_preview="в", rating="up",
        )
    assert ok is False
    assert pool.journal == []
    assert any("отсутствует turn_uid" in r.getMessage()
               for r in caplog.records)


@pytest.mark.asyncio
async def test_save_rating_non_numeric_ids(caplog):
    """Нечисловые user_id/chat_id — отклонение (колонки BIGINT NOT NULL)."""
    pool = FakePool()
    with caplog.at_level(logging.WARNING, logger="app.core.feedback_store"):
        ok = await save_rating(
            pool, turn_uid=TURN_UID_1, user_id="abc", chat_id="1",
            model="m", question_preview="в", rating="up",
        )
    assert ok is False
    assert pool.journal == []
    assert any("нечисловой" in r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
async def test_save_rating_success_upsert_params():
    """Успех: UPSERT по (turn_uid, user_id); uid оценки — из uid_gen."""
    pool = FakePool()
    ok = await save_rating(
        pool, turn_uid=TURN_UID_1, user_id="42", chat_id="-42",
        model="m" * 200, question_preview="в" * 600, rating="down",
    )
    assert ok is True
    assert len(pool.journal) == 1
    sql, params = pool.journal[0]
    assert sql.startswith("INSERT INTO turn_feedback")
    assert "ON DUPLICATE KEY UPDATE" in sql
    # comment в UPSERT не трогается: повторная оценка сохраняет комментарий.
    assert "comment" not in sql
    assert "app_version = VALUES(app_version)" in sql
    assert isinstance(params[0], int) and params[0] > 0  # uid оценки
    assert isinstance(params[1], datetime)  # ts
    assert params[2] == TURN_UID_1  # turn_uid — ссылка на turns.uid
    assert params[3] == 42 and isinstance(params[3], int)
    assert params[4] == -42  # отрицательный chat_id группы
    assert len(params[5]) == 128  # model обрезан
    assert len(params[6]) == 512  # question_preview обрезан
    assert params[7] == "down"
    assert params[8] == APP_VERSION


@pytest.mark.asyncio
async def test_save_rating_db_error_is_false(caplog):
    """Ошибка БД — False с WARNING (вызывающая сторона сообщает пользователю)."""
    pool = FakePool(execute_error=RuntimeError("db down"))
    with caplog.at_level(logging.WARNING, logger="app.core.feedback_store"):
        ok = await save_rating(
            pool, turn_uid=TURN_UID_1, user_id="1", chat_id="1",
            model="m", question_preview="в", rating="up",
        )
    assert ok is False
    assert any("не удалось сохранить оценку" in r.getMessage()
               for r in caplog.records)


# ------------------------------------------------------------------
# save_comment
# ------------------------------------------------------------------

@pytest.mark.asyncio
async def test_save_comment_none_pool_and_bad_id():
    """Без пула и с нечисловым user_id — False (запись невозможна)."""
    assert await save_comment(None, TURN_UID_1, "1", "текст") is False
    pool = FakePool()
    assert await save_comment(pool, TURN_UID_1, "abc", "текст") is False
    assert pool.journal == []


@pytest.mark.asyncio
async def test_save_comment_success_and_missing_rating():
    """rowcount > 0 — True; оценка не найдена (rowcount = 0) — False."""
    pool = FakePool(rowcount=1)
    assert await save_comment(pool, TURN_UID_1, "42", "всё отлично") is True
    sql, params = pool.journal[0]
    assert sql.startswith("UPDATE turn_feedback SET comment")
    assert params[1] == TURN_UID_1 and params[2] == 42

    pool0 = FakePool(rowcount=0)
    assert await save_comment(pool0, TURN_UID_1, "42", "текст") is False


@pytest.mark.asyncio
async def test_save_comment_db_error_is_false(caplog):
    """Ошибка БД — False с WARNING."""
    pool = FakePool(execute_error=RuntimeError("db down"))
    with caplog.at_level(logging.WARNING, logger="app.core.feedback_store"):
        assert await save_comment(pool, TURN_UID_1, "1", "текст") is False
    assert any("не удалось сохранить комментарий" in r.getMessage()
               for r in caplog.records)


# ------------------------------------------------------------------
# fetch_turn_meta
# ------------------------------------------------------------------

@pytest.mark.asyncio
async def test_fetch_turn_meta_none_pool_and_missing_row():
    """None-пул и отсутствующий ход — None (оценка без меты невозможна)."""
    assert await fetch_turn_meta(None, TURN_UID_1) is None
    pool = FakePool(results=[None])  # fetchone → None (хода нет)
    assert await fetch_turn_meta(pool, TURN_UID_1) is None


@pytest.mark.asyncio
async def test_fetch_turn_meta_maps_row():
    """Строка turns маппится: user_id → str, model/превью — как есть."""
    pool = FakePool(results=[(101, "m1", "вопрос")])  # fetchone → строка хода
    meta = await fetch_turn_meta(pool, TURN_UID_1)
    assert meta == {"user_id": "101", "model": "m1",
                    "question_preview": "вопрос"}
    sql, params = pool.journal[0]
    assert "SELECT user_id, model," in sql
    # Вопрос из turns.question обрезается до исторических 500 символов.
    assert "LEFT(question, 500) AS question_preview FROM turns" in sql
    assert "WHERE uid = %s" in sql  # PRIMARY KEY новой схемы
    assert params == (TURN_UID_1,)


@pytest.mark.asyncio
async def test_fetch_turn_meta_db_error_propagates():
    """Ошибка БД пробрасывается: решение (отказ оценки) — за engine."""
    pool = FakePool(acquire_error=RuntimeError("db down"))
    with pytest.raises(RuntimeError):
        await fetch_turn_meta(pool, TURN_UID_1)


# ------------------------------------------------------------------
# fetch_feedback_report
# ------------------------------------------------------------------

@pytest.mark.asyncio
async def test_fetch_feedback_report_aggregates():
    """Три выборки: счётчики, разрез по моделям, последние плохие оценки."""
    pool = FakePool(results=[
        [("up", 3), ("down", 1)],  # SELECT rating, COUNT(*)
        [("m-bad", 2, 0, 2), ("m-good", 5, 5, 0)],  # GROUP BY model
        [(datetime(2026, 12, 7, 10, 0), TURN_UID_2, "m-bad", "вопрос",
          "ответ плохой")],  # recent down
    ])
    data = await fetch_feedback_report(pool, 30)
    assert data["total"] == 4
    assert data["up"] == 3
    assert data["down"] == 1
    # Сортировка по убыванию доли плохих: m-bad (100%) раньше m-good (0%).
    assert [m["model"] for m in data["by_model"]] == ["m-bad", "m-good"]
    assert data["by_model"][0] == {"model": "m-bad", "total": 2,
                                   "up": 0, "down": 2}
    assert len(data["recent_down"]) == 1
    assert data["recent_down"][0]["turn_uid"] == TURN_UID_2
    assert data["recent_down"][0]["comment"] == "ответ плохой"
    assert len(pool.journal) == 3
    # Все три запроса ограничены периодом (ts >= cutoff).
    assert all("ts >= %s" in sql for sql, _ in pool.journal)


# ------------------------------------------------------------------
# build_feedback_report / _plural
# ------------------------------------------------------------------

def test_build_report_empty():
    """Без оценок — одно сообщение с периодом."""
    text = build_feedback_report(
        {"total": 0, "up": 0, "down": 0, "by_model": [], "recent_down": []},
        7,
    )
    assert text == "Оценок за последние 7 дн. нет."


def test_build_report_full():
    """Итоги, разрез по моделям (⚠ при доле плохих ≥25% и выборке ≥3), 👎."""
    data = {
        "total": 10, "up": 8, "down": 2,
        "by_model": [
            {"model": "bad-model", "total": 4, "up": 2, "down": 2},
            {"model": "ok-model", "total": 6, "up": 6, "down": 0},
        ],
        "recent_down": [
            {
                "ts": datetime(2026, 12, 7, 10, 0),
                "turn_uid": TURN_UID_2, "model": "bad-model",
                "question_preview": "в" * 150,
                "comment": "к" * 200,
            },
        ],
    }
    text = build_feedback_report(data, 30)
    assert "Оценки ответов за последние 30 дн." in text
    assert "Всего оценок: 10 | 👍 8 | 👎 2 (20% плохих)" in text
    # bad-model: 50% плохих при выборке 4 ≥ 3 → флаг ⚠; ok-model — без.
    assert "bad-model: 4 оценки, 👎 2 (50%) ⚠" in text
    assert "ok-model: 6 оценок, 👎 0 (0%)" in text
    # Последняя плохая оценка: превью обрезано до 90 + «…», комментарий до 120.
    assert "07.12.2026 10:00 | bad-model | «" in text
    line_preview = next(
        line for line in text.splitlines() if "bad-model | «" in line
    )
    assert line_preview.count("в") == 90
    comment_line = next(
        line for line in text.splitlines() if line.startswith("     💬 ")
    )
    assert len(comment_line) - len("     💬 ") == 121  # 120 симв. + «…»


@pytest.mark.parametrize("count,expected", [
    (1, "оценка"), (2, "оценки"), (5, "оценок"),
    (11, "оценок"), (12, "оценок"), (21, "оценка"),
    (101, "оценка"), (0, "оценок"),
])
def test_plural_forms(count: int, expected: str):
    """Русские формы: 1/2-4/5+ и исключения 11–14."""
    from app.core.feedback_store import _plural
    assert _plural(count, ("оценка", "оценки", "оценок")) == expected


# ------------------------------------------------------------------
# engine: индекс меты ходов и клавиатура
# ------------------------------------------------------------------

def test_remember_turn_meta_indexes_and_evicts():
    """Индекс пополняется, вытесняет старейшие при превышении капа."""
    engine = _make_engine()
    engine._remember_turn_meta(
        turn_uid=TURN_UID_1, user_id="101", model="m1", question="вопрос",
    )
    assert engine._turn_meta_index[TURN_UID_1] == {
        "user_id": "101", "model": "m1", "question_preview": "вопрос",
    }
    # Нулевой turn_uid — no-op.
    engine._remember_turn_meta(
        turn_uid=0, user_id="1", model="m", question="в",
    )
    assert 0 not in engine._turn_meta_index
    # Превью обрезается до 500 символов (как в телеметрии).
    engine._remember_turn_meta(
        turn_uid=TURN_UID_2, user_id="1", model="m", question="в" * 600,
    )
    assert len(engine._turn_meta_index[TURN_UID_2]["question_preview"]) == 500
    # Кап: добавляем больше лимита — остаются только свежие.
    for i in range(_TURN_META_LIMIT + 10):
        engine._remember_turn_meta(
            turn_uid=1_000_000 + i, user_id="1", model="m", question="в",
        )
    assert len(engine._turn_meta_index) == _TURN_META_LIMIT
    assert TURN_UID_1 not in engine._turn_meta_index  # старейшая вытеснена
    assert 1_000_000 + _TURN_META_LIMIT + 9 in engine._turn_meta_index


def test_build_feedback_markup():
    """Клавиатура 👍/👎: callback_data с автором и uid хода; uid=0 — None."""
    engine = _make_engine()
    markup = engine._build_feedback_markup(TURN_UID_1, "101")
    rows = markup["inline_keyboard"]
    assert len(rows) == 1 and len(rows[0]) == 2
    assert rows[0][0]["text"] == "👍"
    assert rows[0][0]["callback_data"] == f"rate_101_{TURN_UID_1}_up"
    assert rows[0][1]["callback_data"] == f"rate_101_{TURN_UID_1}_down"
    # Лимит callback_data Telegram — 64 байта: формат укладывается с запасом.
    assert len(rows[0][0]["callback_data"].encode("utf-8")) <= 64
    assert engine._build_feedback_markup(0, "101") is None


# ------------------------------------------------------------------
# engine: rate_turn / save_feedback_comment / _feedback_report
# ------------------------------------------------------------------

@pytest.mark.asyncio
async def test_rate_turn_invalid_and_disabled(monkeypatch):
    """Невалидная оценка и выключенная телеметрия — отказ без записи."""
    engine = _make_engine()
    save = AsyncMock()
    monkeypatch.setattr("app.core.engine.save_rating", save)

    ok, reply = await engine.rate_turn("1", "1", TURN_UID_1, "maybe")
    assert ok is False and "Неизвестная оценка" in reply

    engine.telemetry.enabled = False
    ok, reply = await engine.rate_turn("1", "1", TURN_UID_1, "up")
    assert ok is False and "не подключена" in reply
    save.assert_not_awaited()


@pytest.mark.asyncio
async def test_rate_turn_owner_check(monkeypatch):
    """Чужой пользователь не может оценить чужой ход (мета из индекса)."""
    engine = _make_engine()
    save = AsyncMock(return_value=True)
    monkeypatch.setattr("app.core.engine.save_rating", save)
    engine._remember_turn_meta(
        turn_uid=TURN_UID_1, user_id="101", model="m1", question="вопрос",
    )

    ok, reply = await engine.rate_turn("202", "-101", TURN_UID_1, "up")
    assert ok is False and "автор вопроса" in reply
    save.assert_not_awaited()

    ok, reply = await engine.rate_turn("101", "-101", TURN_UID_1, "up")
    assert ok is True and "учтена" in reply
    save.assert_awaited_once()
    kwargs = save.await_args.kwargs
    assert kwargs["turn_uid"] == TURN_UID_1
    assert kwargs["model"] == "m1"  # дубль меты — из индекса, без похода в БД
    assert kwargs["question_preview"] == "вопрос"
    assert kwargs["rating"] == "up"


@pytest.mark.asyncio
async def test_rate_turn_fallback_to_db(monkeypatch):
    """Промах индекса (старое сообщение/рестарт) — фолбэк-чтение из turns."""
    engine = _make_engine()
    monkeypatch.setattr("app.core.engine.save_rating",
                        AsyncMock(return_value=True))
    fetch = AsyncMock(return_value={"user_id": "101", "model": "m1",
                                    "question_preview": "вопрос"})
    monkeypatch.setattr("app.core.engine.fetch_turn_meta", fetch)

    ok, _ = await engine.rate_turn("101", "101", TURN_UID_1, "down")
    assert ok is True
    fetch.assert_awaited_once_with(engine.telemetry.pool, TURN_UID_1)


@pytest.mark.asyncio
async def test_rate_turn_missing_turn_and_save_failure(monkeypatch):
    """Ход не найден и ошибка записи — понятные отказы."""
    engine = _make_engine()
    monkeypatch.setattr("app.core.engine.fetch_turn_meta",
                        AsyncMock(return_value=None))
    ok, reply = await engine.rate_turn("101", "101", TURN_UID_1, "up")
    assert ok is False and "Не удалось найти ход" in reply

    monkeypatch.setattr("app.core.engine.fetch_turn_meta",
                        AsyncMock(side_effect=RuntimeError("db down")))
    ok, reply = await engine.rate_turn("101", "101", TURN_UID_1, "up")
    assert ok is False and "Не удалось найти ход" in reply

    engine._remember_turn_meta(
        turn_uid=TURN_UID_1, user_id="101", model="m1", question="в",
    )
    monkeypatch.setattr("app.core.engine.save_rating",
                        AsyncMock(return_value=False))
    ok, reply = await engine.rate_turn("101", "101", TURN_UID_1, "up")
    assert ok is False and "телеметрия недоступна" in reply


@pytest.mark.asyncio
async def test_save_feedback_comment_engine(monkeypatch):
    """Комментарий: выключенная телеметрия, пустой текст, успех и отказ."""
    engine = _make_engine()
    save = AsyncMock(return_value=True)
    monkeypatch.setattr("app.core.engine.save_comment", save)

    ok, reply = await engine.save_feedback_comment("101", TURN_UID_1, "  ")
    assert ok is False and "пустым" in reply
    save.assert_not_awaited()

    ok, reply = await engine.save_feedback_comment(
        "101", TURN_UID_1, "всё чётко",
    )
    assert ok is True and "сохранён" in reply
    save.assert_awaited_once_with(engine.telemetry.pool, TURN_UID_1, "101",
                                  "всё чётко")

    save.return_value = False
    ok, reply = await engine.save_feedback_comment(
        "101", TURN_UID_1, "текст",
    )
    assert ok is False and "не найдена" in reply

    engine.telemetry.enabled = False
    ok, reply = await engine.save_feedback_comment(
        "101", TURN_UID_1, "текст",
    )
    assert ok is False and "не подключена" in reply


@pytest.mark.asyncio
async def test_feedback_report_engine(monkeypatch):
    """Отчёт /feedback: выключенная телеметрия, ошибка БД, успех."""
    engine = _make_engine()

    engine.telemetry.enabled = False
    text = await engine._feedback_report(30)
    assert "не установлено" in text

    engine.telemetry.enabled = True
    monkeypatch.setattr("app.core.engine.fetch_feedback_report",
                        AsyncMock(side_effect=RuntimeError("db down")))
    text = await engine._feedback_report(30)
    assert "Не удалось прочитать оценки" in text

    monkeypatch.setattr(
        "app.core.engine.fetch_feedback_report",
        AsyncMock(return_value={
            "total": 2, "up": 1, "down": 1,
            "by_model": [{"model": "m1", "total": 2, "up": 1, "down": 1}],
            "recent_down": [],
        }),
    )
    text = await engine._feedback_report(7)
    assert "за последние 7 дн." in text
    assert "m1" in text


def test_log_audit_indexes_turn_meta():
    """_log_audit пополняет индекс меты (источник для rate_turn)."""
    engine = _make_engine()
    engine.telemetry = MagicMock()
    state = engine.sessions.get("123")
    state.current_turn_uid = TURN_UID_1
    state.last_model_used = "test-model"
    engine._log_audit(
        state, ChatMessage(user_id="123", chat_id="123", text="вопрос"),
        "вопрос", "ответ",
    )
    assert engine._turn_meta_index[TURN_UID_1] == {
        "user_id": "123", "model": "test-model",
        "question_preview": "вопрос",
    }


def test_log_audit_turn_meta_uses_model_display_name():
    """Индекс меты хранит фактическую модель, как и колонка turns.model."""
    engine = _make_engine()
    engine.telemetry = MagicMock()
    state = engine.sessions.get("123")
    state.current_turn_uid = TURN_UID_1
    state.last_model_used = "tool_calling_model"
    state.current_model_display = "deepseek-chat"
    engine._log_audit(
        state, ChatMessage(user_id="123", chat_id="123", text="вопрос"),
        "вопрос", "ответ",
    )
    assert engine._turn_meta_index[TURN_UID_1]["model"] == "deepseek-chat"
