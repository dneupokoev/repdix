# tests/test_faq_store.py
from __future__ import annotations

dv_file_version = '261207.04'
"""Тесты хранилища FAQ-примеров (app/core/faq_store.py, MySQL db_repdix).

Покрытие (живые БД и сеть не используются — пул aiomysql заменён моком):
- load_faq_entries: None-пул, ошибка БД (пустой список + WARNING),
  маппинг строк (sql_text → sql, datetime → ISO, NULL → пустая строка),
  пустая таблица;
- save_faq_entries: None-пул → False, успех → True (транзакция
  DELETE + INSERT, обрезка вопроса, конвертация меток), пустой список →
  только DELETE, ошибка → False + rollback (без commit);
- make_faq_entry: поля записи;
- find_similar_faq: похожие вопросы, порог overlap coefficient, лимит,
  пустой вопрос/записи;
- describe_faq_matches: пары и порядок — как у find_similar_faq
  (порог не меняется), контекст матча для журнала faq_actions
  (overlap, threshold, нормализованные ключи вопроса/кандидата через
  существующий question_norm_key — без дублирования нормализации),
  краевые случаи.
"""

import logging
from datetime import datetime

import pytest

from app.core import faq_store
from app.core.faq_report import question_norm_key
from app.core.faq_store import (
    describe_faq_matches,
    find_similar_faq,
    load_faq_entries,
    make_faq_entry,
    save_faq_entries,
)


class _FakeCursor:
    """Мок курсора aiomysql: журнал execute/executemany, задаваемые строки."""

    def __init__(self, journal: list, rows: list,
                 insert_error: Exception | None) -> None:
        self._journal = journal
        self._rows = rows
        self._insert_error = insert_error

    async def execute(self, sql: str, params: tuple | None = None) -> None:
        self._journal.append((" ".join(sql.split()), params))

    async def executemany(self, sql: str, args_seq) -> None:
        if self._insert_error is not None:
            raise self._insert_error
        self._journal.append((" ".join(sql.split()), list(args_seq)))

    async def fetchall(self) -> list:
        return self._rows


class _FakeContext:
    """Асинхронный контекст-менеджер: при входе отдаёт оборачиваемый объект."""

    def __init__(self, obj: object) -> None:
        self._obj = obj

    async def __aenter__(self) -> object:
        return self._obj

    async def __aexit__(self, *exc: object) -> bool:
        return False


class _FakeConn:
    """Мок соединения aiomysql: cursor() + счётчики транзакции."""

    def __init__(self, journal: list, rows: list,
                 insert_error: Exception | None) -> None:
        self._journal = journal
        self._rows = rows
        self._insert_error = insert_error
        self.begun = 0
        self.committed = 0
        self.rolled_back = 0

    def cursor(self) -> _FakeContext:
        return _FakeContext(
            _FakeCursor(self._journal, self._rows, self._insert_error),
        )

    async def begin(self) -> None:
        self.begun += 1

    async def commit(self) -> None:
        self.committed += 1

    async def rollback(self) -> None:
        self.rolled_back += 1


class FakePool:
    """Мок пула aiomysql: журнал SQL, соединения, режимы ошибок."""

    def __init__(self, rows: list | None = None,
                 acquire_error: Exception | None = None,
                 insert_error: Exception | None = None) -> None:
        self.journal: list[tuple[str, object]] = []
        self.conns: list[_FakeConn] = []
        self._rows = rows or []
        self._acquire_error = acquire_error
        self._insert_error = insert_error

    def acquire(self) -> _FakeContext:
        if self._acquire_error is not None:
            raise self._acquire_error
        conn = _FakeConn(self.journal, self._rows, self._insert_error)
        self.conns.append(conn)
        return _FakeContext(conn)


def _entry(question: str, sql: str = "SELECT 1",
           source_ts: str = "") -> dict:
    """Минимальная валидная запись FAQ."""
    return {
        "question": question,
        "sql": sql,
        "created_at": "2026-12-07T00:00:00",
        "approved_by": "1",
        "source_ts": source_ts,
    }


# ------------------------------------------------------------------
# load_faq_entries
# ------------------------------------------------------------------

@pytest.mark.asyncio
async def test_load_none_pool():
    """Без пула (телеметрия выключена) — пустой список, без исключения."""
    assert await load_faq_entries(None) == []


@pytest.mark.asyncio
async def test_load_db_error_is_empty(caplog):
    """Ошибка БД — пустой список с WARNING (graceful degradation)."""
    pool = FakePool(acquire_error=RuntimeError("db down"))
    with caplog.at_level(logging.WARNING, logger="app.core.faq_store"):
        assert await load_faq_entries(pool) == []
    assert any("faq_examples" in r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
async def test_load_maps_rows():
    """Строки БД маппятся в записи: sql_text → sql, datetime → ISO, NULL → ''."""
    rows = [
        (1, "вопрос", "SELECT 1",
         datetime(2026, 12, 7, 10, 0, 0, 123456), "42", None),
        (2, "другой", "SELECT 2",
         datetime(2026, 12, 1, 0, 0), None,
         datetime(2026, 11, 30, 23, 59)),
    ]
    pool = FakePool(rows=rows)
    entries = await load_faq_entries(pool)
    assert len(entries) == 2
    first = entries[0]
    assert first["uid"] == 1
    assert first["question"] == "вопрос"
    assert first["sql"] == "SELECT 1"
    assert first["created_at"] == "2026-12-07T10:00:00.123456"
    assert first["approved_by"] == "42"
    assert first["source_ts"] == ""
    assert entries[1]["approved_by"] == ""
    assert entries[1]["source_ts"] == "2026-11-30T23:59:00"
    # Чтение — из faq_examples с сортировкой по uid.
    sql = pool.journal[0][0]
    assert "FROM faq_examples ORDER BY uid" in sql


@pytest.mark.asyncio
async def test_load_empty_table():
    """Пустая таблица — пустой список."""
    assert await load_faq_entries(FakePool(rows=[])) == []


# ------------------------------------------------------------------
# save_faq_entries
# ------------------------------------------------------------------

@pytest.mark.asyncio
async def test_save_none_pool():
    """Без пула сохранение невозможно — False."""
    assert await save_faq_entries(None, [_entry("x")]) is False


@pytest.mark.asyncio
async def test_save_success_transaction():
    """Успех: транзакция DELETE + INSERT с конвертацией параметров."""
    pool = FakePool()
    entries = [
        _entry("кто работал?", source_ts="2026-12-01T10:00:00"),
        {
            # Битая created_at → fallback на now() (колонка NOT NULL).
            "question": "в" * 2000, "sql": "SELECT 2",
            "created_at": "не-дата",
            "approved_by": "2", "source_ts": "",
        },
    ]
    assert await save_faq_entries(pool, entries) is True
    kinds = [sql for sql, _ in pool.journal]
    assert kinds[0] == "DELETE FROM faq_examples"
    assert kinds[1].startswith("INSERT INTO faq_examples")
    # Порядок колонок: uid, question, sql_text, created_at, approved_by,
    # source_ts (uid проставляет faq_store через uid_gen, не вход записи).
    params = pool.journal[1][1]
    assert len(params) == 2
    first = params[0]
    assert isinstance(first[0], int) and first[0] > 0  # uid записи
    assert first[1] == "кто работал?"
    assert first[2] == "SELECT 1"
    assert first[3] == datetime(2026, 12, 7, 0, 0)
    assert first[4] == "1"
    assert first[5] == datetime(2026, 12, 1, 10, 0)
    # Вопрос обрезан до VARCHAR(1024); пустой source_ts → NULL;
    # битая created_at → datetime (не None).
    assert len(params[1][1]) == 1024
    assert params[1][5] is None
    assert isinstance(params[1][3], datetime)
    # Транзакция замыклена: begin + commit, rollback не было.
    conn = pool.conns[0]
    assert conn.begun == 1 and conn.committed == 1 and conn.rolled_back == 0


@pytest.mark.asyncio
async def test_save_empty_list_deletes_only():
    """Пустой список — только DELETE (очистка таблицы), без INSERT."""
    pool = FakePool()
    assert await save_faq_entries(pool, []) is True
    assert len(pool.journal) == 1
    assert pool.journal[0][0] == "DELETE FROM faq_examples"


@pytest.mark.asyncio
async def test_save_db_error_is_false_with_rollback(caplog):
    """Ошибка записи: False + rollback (таблица остаётся прежней), без commit."""
    pool = FakePool(insert_error=RuntimeError("strict mode"))
    with caplog.at_level(logging.WARNING, logger="app.core.faq_store"):
        assert await save_faq_entries(pool, [_entry("x")]) is False
    assert any("faq_examples" in r.getMessage() for r in caplog.records)
    conn = pool.conns[0]
    assert conn.begun == 1
    assert conn.rolled_back == 1 and conn.committed == 0


# ------------------------------------------------------------------
# make_faq_entry
# ------------------------------------------------------------------

def test_make_faq_entry_fields():
    """Запись содержит вопрос, SQL и метаданные (кто/когда/источник)."""
    entry = make_faq_entry(
        question="кто работал?", sql="SELECT 1", user_id="42",
        source_ts="2026-12-01T10:00:00",
    )
    assert entry["question"] == "кто работал?"
    assert entry["sql"] == "SELECT 1"
    assert entry["approved_by"] == "42"
    assert entry["source_ts"] == "2026-12-01T10:00:00"
    assert entry["created_at"]  # ISO-метка заполнена


# ------------------------------------------------------------------
# find_similar_faq
# ------------------------------------------------------------------

def test_find_similar_basic():
    """Похожий вопрос найден; несхожий — отброшен порогом."""
    entries = [
        _entry("кто работал на прошлой неделе"),
        _entry("сколько строк в таблицах"),
    ]
    found = find_similar_faq("а кто работал на прошлой неделе?", entries)
    assert len(found) == 1
    assert found[0]["question"] == "кто работал на прошлой неделе"

    assert find_similar_faq("совсем другой вопрос про оплаты", entries) == []


def test_find_similar_limit_and_order():
    """Не более limit примеров, по убыванию похожести."""
    entries = [
        _entry("кто работал на прошлой неделе"),
        _entry("кто работал на прошлой неделе в филиале 5"),
        _entry("кто работал на прошлой неделе по сменам"),
    ]
    question = "кто работал на прошлой неделе"
    found = find_similar_faq(question, entries, limit=2)
    assert len(found) == 2
    # Точное совпадение — первым.
    assert found[0]["question"] == question


def test_find_similar_edge_cases():
    """Пустой вопрос, пустые записи, limit=0 — пустой список."""
    entries = [_entry("кто работал")]
    assert find_similar_faq("", entries) == []
    assert find_similar_faq("   ", entries) == []
    assert find_similar_faq("кто работал", []) == []
    assert find_similar_faq("кто работал", entries, limit=0) == []
    # Запись без текста вопроса не участвует в подборе.
    assert find_similar_faq("кто работал", [{"sql": "SELECT 1"}]) == []


# ------------------------------------------------------------------
# describe_faq_matches (наблюдаемость матчинга)
# ------------------------------------------------------------------

def test_describe_matches_same_pairs_as_inject():
    """Пары и порядок — как у find_similar_faq; контекст матча полный:
    entry (ссылка), overlap, порог, нормализованные ключи обеих сторон."""
    entries = [
        _entry("кто работал на прошлой неделе"),
        _entry("сколько строк в таблицах"),
    ]
    question = "а кто работал на прошлой неделе?"
    matches = describe_faq_matches(question, entries)
    found = find_similar_faq(question, entries)

    assert len(matches) == len(found) == 1
    # entry — ссылка на исходную запись (question/uid кандидата).
    assert matches[0]["entry"] is entries[0]
    # Токены вопроса: {а, кто, работал, на, прошлой, неделе} — 6;
    # кандидата — 5; пересечение 5 → overlap = 5 / min(6, 5) = 1.0.
    assert matches[0]["overlap"] == pytest.approx(1.0)
    assert matches[0]["threshold"] == faq_store._MIN_SIMILARITY
    # Ключи — через существующую функцию нормализации (без дублирования).
    assert matches[0]["question_norm"] == question_norm_key(question)
    assert matches[0]["candidate_norm"] == question_norm_key(
        "кто работал на прошлой неделе"
    )


def test_describe_matches_overlap_and_order():
    """overlap считается честно (не 1.0 при частичном пересечении),
    сортировка по убыванию оценки; порог 0.5 включительно."""
    entries = [
        # Кандидат: 4 токена, пересечение 2 → 2/min(5,4) = 0.5 (ровно порог).
        _entry("кто работал в филиале"),
        # Кандидат: 7 токенов, пересечение 5 → 5/min(5,7) = 1.0.
        _entry("кто работал на прошлой неделе по сменам"),
    ]
    question = "кто работал на прошлой неделе"
    matches = describe_faq_matches(question, entries)

    assert [m["entry"] for m in matches] == [entries[1], entries[0]]
    assert matches[0]["overlap"] == pytest.approx(1.0)
    assert matches[0]["candidate_norm"] == question_norm_key(
        "кто работал на прошлой неделе по сменам"
    )
    assert matches[1]["overlap"] == pytest.approx(0.5)


def test_describe_matches_limit_and_edge_cases():
    """Лимит и краевые случаи — семантика как у find_similar_faq."""
    entries = [
        _entry("кто работал на прошлой неделе"),
        _entry("кто работал на прошлой неделе в филиале 5"),
    ]
    question = "кто работал на прошлой неделе"
    assert len(describe_faq_matches(question, entries, limit=1)) == 1
    assert describe_faq_matches("", entries) == []
    assert describe_faq_matches("   ", entries) == []
    assert describe_faq_matches(question, []) == []
    assert describe_faq_matches(question, entries, limit=0) == []
    # Запись без текста вопроса не участвует в подборе.
    assert describe_faq_matches(question, [{"sql": "SELECT 1"}]) == []
