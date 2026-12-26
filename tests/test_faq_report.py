# tests/test_faq_report.py
from __future__ import annotations

dv_file_version = '261207.10'
"""Тесты отчёта по частым вопросам (app/core/faq_report.py + команда /faq).

Покрытие (живые БД и сеть не используются — пул aiomysql заменён моками):
- normalize_question: регистр, числа/даты → «#», пунктуация, пробелы;
- question_norm_key: стабильный sha256-хеш нормализованного текста
  (эквивалентные вопросы — один ключ, пустой — None) и версия правил
  нормализации в заголовке отчёта;
- fetch_question_rows: состав запроса (uid, фильтр команд/пустых
  вопросов, граница периода), сопоставление строк драйвера с контрактом
  отчёта, propagate ошибки БД;
- fetch_action_counts: счётчики журнала действий за период (GROUP BY
  action) и fail-soft (ошибка чтения → None);
- build_report: группировка, средние метрики, сортировка, топ-N, «нет
  данных»; секции наблюдения — счётчики журнала (включая «данные
  недоступны»), отметка о недоступной метрике «доля approve без ручной
  правки представителя», распределение размеров групп (одиночные/2/3+
  с плюрализацией) и полный список вопросов группы с идентификаторами
  (визуальный кап длинных вопросов, данные не теряются); мягкий кап
  числа строк списка (_ITEMS_LIMIT) — только при формировании сообщения:
  отметка «…и ещё K» с точным числом скрытых, данные группы полные,
  счётчики и распределение считаются по полным данным;
- rank_groups: items группы (все исходные вопросы с uid, от свежих к
  старым) — логика группировки не меняется;
- команда /faq в engine: отказ не-админу, отчёт по данным телеметрии
  со счётчиками журнала, разбор аргумента (нечисло, диапазон),
  выключенная телеметрия;
- approve/list/drop и инъекция в промпт: CRUD курируемых примеров в
  таблице faq_examples (in-memory пул вместо aiomysql); журнал действий
  /faq (faq_actions): approve фиксируется с контекстом (app/core/faq_journal.py).
"""

import hashlib
import json
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.core.engine import RepdixEngine
from app.core.faq_report import (
    NORMALIZATION_VERSION,
    build_report,
    fetch_action_counts,
    fetch_question_rows,
    normalize_question,
    parse_turn_sqls,
    question_norm_key,
    rank_groups,
)
from app.core.faq_store import load_faq_entries
from app.interfaces.base import ChatMessage


class _FakeContext:
    """Асинхронный контекст-менеджер: при входе отдаёт оборачиваемый объект."""

    def __init__(self, obj: object) -> None:
        self._obj = obj

    async def __aenter__(self) -> object:
        return self._obj

    async def __aexit__(self, *exc: object) -> bool:
        return False


class _FakeReadCursor:
    """Мок курсора для чтения: отвечает по содержимому SQL.

    Запрос журнала (faq_actions) — пары (действие, число); SELECT с
    COUNT(*) — кортеж с total; остальные запросы — строки rows.
    Все вызовы execute() пишутся в журнал пула (для проверки SQL/параметров).
    """

    def __init__(self, pool: "FakeReadPool") -> None:
        self._pool = pool
        self._result: list[tuple] = []

    async def execute(self, sql: str, params: tuple | None = None) -> None:
        self._pool.queries.append((" ".join(sql.split()), params))
        if self._pool.error is not None:
            raise self._pool.error
        if "faq_actions" in sql:
            self._result = list(self._pool.action_counts)
        elif "COUNT(*)" in sql:
            self._result = [(self._pool.total,)]
        else:
            self._result = self._pool.rows

    async def fetchall(self) -> list:
        return self._result

    async def fetchone(self):
        return self._result[0] if self._result else None


class _FakeReadConn:
    """Мок соединения aiomysql: используется только cursor()."""

    def __init__(self, pool: "FakeReadPool") -> None:
        self._pool = pool

    def cursor(self) -> _FakeContext:
        return _FakeContext(_FakeReadCursor(self._pool))


class FakeReadPool:
    """Мок пула aiomysql для чтения: заданные результаты и журнал запросов.

    ``action_counts`` — пары (действие, число) для запроса журнала
    (faq_report.fetch_action_counts).
    """

    def __init__(self, rows: list, total: int,
                 error: Exception | None = None,
                 action_counts: list[tuple] | None = None) -> None:
        self.rows = rows
        self.total = total
        self.error = error
        self.action_counts = list(action_counts or [])
        self.queries: list[tuple[str, tuple | None]] = []

    def acquire(self) -> _FakeContext:
        return _FakeContext(_FakeReadConn(self))

    def close(self) -> None:
        return None

    async def wait_closed(self) -> None:
        return None


class _FakeFaqCursor:
    """Курсор таблиц faq_examples + faq_actions: SELECT/DELETE/INSERT in-memory.

    Отвечает на запросы app/core/faq_store.py (SELECT — строки таблицы,
    DELETE — очистка, executemany INSERT — добавление строк; uid каждой
    записи проставляет faq_store через uid_gen — он идёт первым параметром
    VALUES), на счётчики журнала для отчёта /faq
    (faq_report.fetch_action_counts) и на запись журнала
    (faq_journal.log_faq_action). Прочий SQL не допускает
    (AssertionError — тест упадёт на Unexpected SQL, а не промолчит).
    """

    def __init__(self, pool: "FakeFaqPool") -> None:
        self._pool = pool
        self._rows: list[tuple] = []

    async def execute(self, sql: str, params: tuple | None = None) -> None:
        norm = " ".join(sql.split())
        self._pool.queries.append(norm)
        if norm.startswith("SELECT action, COUNT(*) FROM faq_actions"):
            # Счётчики журнала для отчёта /faq
            # (faq_report.fetch_action_counts).
            self._rows = list(self._pool.action_counts)
        elif norm.startswith("SELECT"):
            self._rows = list(self._pool.rows)
        elif norm == "DELETE FROM faq_examples":
            self._pool.rows = []
            self._rows = []
        elif norm.startswith("INSERT INTO faq_actions"):
            # Журнал действий /faq (app/core/faq_journal.py): параметры
            # записи копятся в action_rows для проверок.
            self._pool.action_rows.append(tuple(params or ()))
        else:
            raise AssertionError(f"Unexpected SQL: {norm}")

    async def executemany(self, sql: str, args_seq) -> None:
        norm = " ".join(sql.split())
        self._pool.queries.append(norm)
        if not norm.startswith("INSERT INTO faq_examples"):
            raise AssertionError(f"Unexpected SQL: {norm}")
        for args in args_seq:
            # args — кортеж (uid, question, sql_text, created_at,
            # approved_by, source_ts): uid уже проставлен faq_store.
            self._pool.rows.append(tuple(args))

    async def fetchall(self) -> list:
        return self._rows


class _FakeFaqConn:
    """Мок соединения aiomysql: cursor() + no-op транзакция."""

    def __init__(self, pool: "FakeFaqPool") -> None:
        self._pool = pool

    def cursor(self) -> _FakeContext:
        return _FakeContext(_FakeFaqCursor(self._pool))

    async def begin(self) -> None:
        return None

    async def commit(self) -> None:
        return None

    async def rollback(self) -> None:
        return None


class FakeFaqPool:
    """In-memory замена пула aiomysql для таблиц faq_examples + faq_actions.

    ``rows`` — 6-кортежи (uid, question, sql_text, created_at, approved_by,
    source_ts), как в схеме app/core/telemetry.py::_SCHEMA_FAQ;
    ``action_rows`` — параметры INSERT журнала действий
    (app/core/faq_journal.py::_INSERT_FAQ_ACTION, 13 полей);
    ``action_counts`` — пары (действие, число) для счётчиков журнала
    в отчёте /faq (faq_report.fetch_action_counts).
    """

    def __init__(self, rows: list[tuple] | None = None) -> None:
        self.rows = list(rows or [])
        self.queries: list[str] = []
        self.action_rows: list[tuple] = []
        self.action_counts: list[tuple] = []

    def acquire(self) -> _FakeContext:
        return _FakeContext(_FakeFaqConn(self))


def _make_engine(is_admin: bool = False) -> RepdixEngine:
    """Движок с MagicMock user_manager."""
    um = MagicMock()
    um.is_admin.return_value = is_admin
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


def _iso(days_ago: float) -> str:
    """ISO-метка времени N дней назад."""
    return (datetime.now() - timedelta(days=days_ago)).isoformat()


def _patch_telemetry(monkeypatch, engine: RepdixEngine,
                     rows: list[tuple]) -> AsyncMock:
    """Включает телеметрию движка и подменяет чтение вопросов.

    Args:
        monkeypatch: фикстура pytest (автоматический откат подмены).
        engine: движок, у которому подключается мок-телеметрия.
        rows: кортежи (ts ISO, question, steps_used, duration_sec,
            total_tokens, sqls) — как строки таблицы turns.

    Returns:
        AsyncMock заменённого fetch_question_rows (для проверок вызовов).
    """
    engine.telemetry = MagicMock()
    engine.telemetry.enabled = True
    engine.telemetry.pool = MagicMock()
    row_dicts = [
        {
            # uid проставляется детерминированно (идентификатор хода для
            # отчёта; в бою — turns.uid из БД, см. fetch_question_rows).
            "uid": 1000 + position,
            "question": row[1], "steps_used": row[2],
            "duration_sec": row[3], "total_tokens": row[4],
            "ts": row[0], "sqls": row[5],
        }
        for position, row in enumerate(rows)
    ]
    fetch = AsyncMock(return_value=(row_dicts, len(rows)))
    monkeypatch.setattr("app.core.engine.fetch_question_rows", fetch)
    return fetch


# ------------------------------------------------------------------
# normalize_question
# ------------------------------------------------------------------

def test_normalize_lowercases_and_strips_punctuation():
    """Регистр и пунктуация не влияют на ключ группы."""
    assert normalize_question("Кто работал?") == "кто работал"
    assert normalize_question("  Кто,   работал?!  ") == "кто работал"


def test_normalize_numbers_and_dates_to_placeholder():
    """Числа/даты → «#»: варианты с разными числами в одной группе."""
    assert normalize_question("Топ 5 сотрудников") == "топ # сотрудников"
    assert normalize_question("топ-10 сотрудников") == "топ # сотрудников"
    assert normalize_question("Октябрь 2025") == "октябрь #"
    assert normalize_question("01.02.2026") == "#"


def test_normalize_empty_is_empty():
    """Пустой/отсутствующий текст → пустая строка."""
    assert normalize_question("") == ""
    assert normalize_question("   ") == ""


def test_question_norm_key_stable_and_equivalent():
    """question_norm_key: sha256 нормализованного текста; эквивалентные
    вопросы дают один ключ (дешёвый GROUP BY в SQL без пересчёта)."""
    key_a = question_norm_key("Кто работал на прошлой неделе?")
    key_b = question_norm_key("кто работал на прошлой неделе")
    assert key_a == key_b
    assert key_a == hashlib.sha256(
        normalize_question("кто работал на прошлой неделе").encode("utf-8")
    ).hexdigest()
    assert len(key_a) == 64  # sha256-hex — фиксированная длина
    assert question_norm_key("Сколько строк в таблицах?") != key_a


def test_question_norm_key_empty_is_none():
    """Пустой вопрос → None (ключ не сохраняется, ход пишется без ключа)."""
    assert question_norm_key("") is None
    assert question_norm_key("   ") is None
    assert question_norm_key(None) is None


# ------------------------------------------------------------------
# fetch_question_rows
# ------------------------------------------------------------------

@pytest.mark.asyncio
async def test_fetch_query_has_filters_and_cutoff():
    """Запрос фильтрует команды/пустые вопросы и границу периода; total полон."""
    pool = FakeReadPool(rows=[], total=0)
    before = datetime.now() - timedelta(days=30)
    rows, total = await fetch_question_rows(pool, days=30)
    after = datetime.now() - timedelta(days=30)

    assert rows == []
    assert total == 0
    assert len(pool.queries) == 2  # выборка строк + COUNT(*)
    sql_rows, params_rows = pool.queries[0]
    # uid первым: идентификаторы ходов нужны отчёту (список вопросов группы).
    assert sql_rows.startswith(
        "SELECT uid, question, steps_used, duration_sec,"
    )
    assert "FROM turns" in sql_rows
    # Фильтры: не NULL, не пустая строка, не команда (/...). Символ % в
    # LIKE экранирован как %% (cursor.execute форматирует запрос параметрами).
    assert "question IS NOT NULL" in sql_rows
    assert "question != ''" in sql_rows
    assert "question NOT LIKE '/%%'" in sql_rows
    # Граница периода — datetime (сравнение с DATETIME(6) на стороне MySQL).
    cutoff = params_rows[0]
    assert isinstance(cutoff, datetime)
    assert before <= cutoff <= after
    sql_count, params_count = pool.queries[1]
    assert "COUNT(*) FROM turns" in sql_count
    assert params_count[0] == cutoff


@pytest.mark.asyncio
async def test_fetch_maps_rows_and_total():
    """Строки драйвера сопоставляются с контрактом: uid сохраняется, ts datetime → ISO, sqls как есть."""
    ts = datetime(2026, 12, 6, 12, 0, 0, 123456)
    pool = FakeReadPool(
        rows=[
            (179665000000000001, "вопрос", 2, 10.0, 100, ts,
             json.dumps(["SELECT 1"])),
            (179665000000000002, "вопрос два", 1, 5.0, 50, ts, None),
        ],
        total=7,
    )
    rows, total = await fetch_question_rows(pool, days=30)
    assert total == 7
    assert len(rows) == 2
    assert rows[0]["uid"] == 179665000000000001
    assert rows[1]["uid"] == 179665000000000002
    assert rows[0]["question"] == "вопрос"
    assert rows[0]["steps_used"] == 2
    assert rows[0]["duration_sec"] == 10.0
    assert rows[0]["total_tokens"] == 100
    assert rows[0]["ts"] == ts.isoformat()
    assert rows[0]["sqls"] == json.dumps(["SELECT 1"])
    # Ход без SQL — NULL (None), не пустая строка.
    assert rows[1]["sqls"] is None


@pytest.mark.asyncio
async def test_fetch_db_error_propagates():
    """Ошибка БД пробрасывается — engine трактует как «телеметрия недоступна»."""
    pool = FakeReadPool(rows=[], total=0, error=RuntimeError("connection lost"))
    with pytest.raises(RuntimeError):
        await fetch_question_rows(pool, days=30)


# ------------------------------------------------------------------
# fetch_action_counts (журнал действий /faq в отчёте)
# ------------------------------------------------------------------

@pytest.mark.asyncio
async def test_fetch_action_counts_maps_and_cutoff():
    """Счётчики журнала: GROUP BY action за период; словарь {действие: число}."""
    pool = FakeReadPool(
        rows=[], total=0,
        action_counts=[("approve", 3), ("match_miss", 2)],
    )
    before = datetime.now() - timedelta(days=14)
    counts = await fetch_action_counts(pool, days=14)
    after = datetime.now() - timedelta(days=14)

    assert counts == {"approve": 3, "match_miss": 2}
    assert len(pool.queries) == 1
    sql, params = pool.queries[0]
    assert "SELECT action, COUNT(*) FROM faq_actions" in sql
    assert "GROUP BY action" in sql
    # Граница периода — datetime (сравнение с DATETIME(6) на стороне MySQL).
    cutoff = params[0]
    assert isinstance(cutoff, datetime)
    assert before <= cutoff <= after


@pytest.mark.asyncio
async def test_fetch_action_counts_fail_soft():
    """Ошибка чтения журнала → None (отчёт не роняется, покажет отметку)."""
    pool = FakeReadPool(rows=[], total=0, error=RuntimeError("no table"))
    assert await fetch_action_counts(pool, days=30) is None


# ------------------------------------------------------------------
# build_report
# ------------------------------------------------------------------

def _row(question: str, days_ago: float = 1.0, steps: int = 2,
         duration: float = 10.0, tokens: int = 100,
         uid: int | None = None) -> dict:
    """Строка вопроса для build_report."""
    return {
        "question": question, "steps_used": steps,
        "duration_sec": duration, "total_tokens": tokens,
        "ts": _iso(days_ago), "uid": uid,
    }


def _line_index(lines: list[str], prefix: str) -> int:
    """Индекс первой строки отчёта, начинающейся с ``prefix``."""
    for position, line in enumerate(lines):
        if line.startswith(prefix):
            return position
    raise AssertionError(f"Строка с префиксом {prefix!r} не найдена")


def test_build_report_groups_and_ranks():
    """Группировка по нормализованному ключу, сортировка по частоте."""
    rows = [
        _row("Кто работал на прошлой неделе?"),
        _row("кто работал на прошлой неделе"),       # та же группа
        _row("КТО РАБОТАЛ НА ПРОШЛОЙ НЕДЕЛЕ"),       # та же группа (регистр)
        _row("Сколько строк в таблицах?"),
    ]
    report = build_report(rows, days=30, total=4)

    lines = report.splitlines()
    assert "всего ходов: 4" in lines[0]
    # Версия правил нормализации — в заголовке отчёта (фиксация версии).
    assert f"нормализация v{NORMALIZATION_VERSION}" in lines[0]
    # Самая частая группа — первой; ключ нормализован; под ней статистика.
    first = _line_index(lines, "1. кто работал")
    assert "3×" in lines[first + 1]
    # Средняя длительность/токены/шаги подставлены.
    assert "10.0 с" in lines[first + 1] and "100 ток." in lines[first + 1]
    # Вторая группа — ниже первой (порядок по частоте сохраняется).
    second = _line_index(lines, "2. сколько строк в таблицах")
    assert first < second


def test_build_report_missing_metrics_ok():
    """NULL-метрики не ломают отчёт (в статистике только частота)."""
    rows = [{
        "question": "вопрос", "steps_used": None,
        "duration_sec": None, "total_tokens": None, "ts": _iso(1),
    }]
    report = build_report(rows, days=7, total=1)
    stats_line = next(
        line for line in report.splitlines() if line.startswith("   1×;")
    )
    assert "шаг." not in stats_line
    assert "ток." not in stats_line
    assert " с" not in stats_line


def test_build_report_empty():
    """Пустая выборка — внятное сообщение, без разделителей."""
    report = build_report([], days=30, total=5)
    assert "Нет вопросов за последние 30 дн." in report
    assert "ходов за период: 5" in report


def test_build_report_top_n_cutoff():
    """Больше _TOP_N групп — показывается ровно _TOP_N + итоговая строка."""
    from app.core import faq_report

    words = [
        "склады", "филиалы", "заказы", "клиенты", "оплаты", "данные",
        "отчёты", "смены", "ошибки", "аналитику", "выгрузки", "реестры",
        "журналы",
    ]
    rows = [_row(f"вопрос про {w}") for w in words]
    report = build_report(rows, days=30, total=len(rows))
    numbered = [
        line for line in report.splitlines()
        if line[:1].isdigit() and ". " in line[:4]
    ]
    assert len(numbered) == faq_report._TOP_N
    assert f"Показано {faq_report._TOP_N} из {faq_report._TOP_N + 3} групп." in report


def test_build_report_journal_counters():
    """Секция журнала: счётчики по типам действий; отсутствующие типы — нули."""
    rows = [_row("вопрос", uid=1)]
    report = build_report(
        rows, days=30, total=1,
        action_counts={"approve": 3, "match_miss": 2},
    )
    journal = next(
        line for line in report.splitlines()
        if line.startswith("Журнал действий:")
    )
    assert "одобрений: 3" in journal
    assert "промахов матчинга: 2" in journal
    # Типов, которых не было в периоде, в счётчиках нет — показываются нулями.
    assert "объединений: 0" in journal
    assert "разъединений: 0" in journal
    assert "ложных срабатываний: 0" in journal


def test_build_report_journal_unavailable():
    """Журнал недоступен (None) — отметка в отчёте; метрика доли approve
    помечается как недоступная явно (сигнал ручной правки не собирается)."""
    rows = [_row("вопрос", uid=1)]
    report = build_report(rows, days=30, total=1, action_counts=None)
    assert "Журнал действий: данные недоступны (faq_actions)." in report
    assert (
        "Доля approve без ручной правки представителя: метрика недоступна"
        in report
    )
    # Отметка о недоступной метрике есть и когда журнал прочитан.
    report_ok = build_report(
        rows, days=30, total=1, action_counts={"approve": 1},
    )
    assert (
        "Доля approve без ручной правки представителя: метрика недоступна"
        in report_ok
    )


def test_build_report_distribution():
    """Распределение размеров групп считается по всем группам периода
    (одиночные/2/3+), с русской плюрализацией числа вопросов."""
    rows = [
        # Группа A: 3 хода; группа B: 2 хода; группа C: 1 ход.
        _row("вопрос а", uid=1), _row("вопрос а!", uid=2),
        _row("Вопрос А?", uid=3),
        _row("вопрос б", uid=4), _row("вопрос б?", uid=5),
        _row("вопрос в", uid=6),
    ]
    report = build_report(rows, days=30, total=6)
    dist = next(
        line for line in report.splitlines()
        if line.startswith("Размер групп:")
    )
    assert "одиночные — 1" in dist
    assert "пары — 1 (2 вопроса)" in dist
    assert "3+ — 1 (3 вопроса)" in dist


def test_distribution_line_plural():
    """Плюрализация «вопрос/вопроса/вопросов» в строке распределения."""
    from app.core.faq_report import _distribution_line

    # 5+ вопросов во второй категории — форма «вопросов»; 11-14 исключение.
    line = _distribution_line([
        {"count": 1}, {"count": 1}, {"count": 2},
        {"count": 3}, {"count": 3},
    ])
    assert "одиночные — 2" in line
    assert "пары — 1 (2 вопроса)" in line
    assert "3+ — 2 (6 вопросов)" in line
    # 21 вопрос — «вопрос» (последняя цифра 1, не 11-14).
    line21 = _distribution_line([{"count": 21}])
    assert "3+ — 1 (21 вопрос)" in line21


def test_build_report_question_list_uids_and_clip():
    """Список вопросов группы: все исходные вопросы с идентификаторами
    хода; длинные вопросы обрезаются визуально (данные не теряются)."""
    long_q = "о " * 100  # 200 символов — заведомо длиннее _QUESTION_LIMIT
    rows = [
        _row("короткий вопрос", uid=179665000000000001),
        _row(long_q, uid=179665000000000002),
    ]
    report = build_report(rows, days=30, total=2)
    bullets = [
        line for line in report.splitlines() if line.strip().startswith("•")
    ]
    # Вопросы не потеряны: в списке ровно столько строк, сколько ходов.
    assert len(bullets) == 2
    assert any("179665000000000001 короткий вопрос" in b for b in bullets)
    # Длинный вопрос обрезан до _QUESTION_LIMIT символов + многоточие,
    # идентификатор хода сохранён полностью.
    clipped = next(b for b in bullets if "179665000000000002" in b)
    from app.core import faq_report
    expected = (
        "о " * (faq_report._QUESTION_LIMIT // 2) + "…"
    )
    assert expected in clipped
    assert long_q not in report  # полный текст в отчёт не попадает
    # Вопрос без uid (старые строки) — идентификатор заменяется прочерком.
    report_nouid = build_report([_row("без uid")], days=30, total=1)
    assert "• — без uid" in report_nouid


def test_build_report_items_limit_caps_output_with_remainder():
    """Мягкий кап _ITEMS_LIMIT: в сообщении — первые N вопросов группы
    (от свежих к старым) и отметка «…и ещё K», где K — точное число
    скрытых элементов; скрытые вопросы в отчёт не попадают."""
    from app.core import faq_report

    n = faq_report._ITEMS_LIMIT + 3  # 18 ходов в одной группе
    rows = [
        _row(
            f"вопрос про отчёты номер {i}", days_ago=i * 0.01,
            uid=179665000000000100 + i,
        )
        for i in range(n)
    ]
    report = build_report(rows, days=30, total=n)
    bullets = [
        line for line in report.splitlines() if line.strip().startswith("•")
    ]
    # В сообщении — ровно _ITEMS_LIMIT строк вопросов.
    assert len(bullets) == faq_report._ITEMS_LIMIT
    # Порядок — от свежих к старым: первый и последний показанные uid.
    assert "179665000000000100" in bullets[0]
    assert "179665000000000114" in bullets[-1]
    # Скрытые элементы в отчёт не попали; отметка — с точным числом.
    assert "179665000000000115" not in report
    assert "179665000000000117" not in report
    assert "…и ещё 3" in report


def test_build_report_items_limit_keeps_full_items_in_data():
    """Кап действует только на вывод: данные группы полные — rank_groups
    собирает все items, формирование отчёта их не изменяет."""
    from app.core import faq_report

    n = faq_report._ITEMS_LIMIT + 5  # 20 ходов в одной группе
    rows = [
        _row(
            f"вопрос про отчёты номер {i}", days_ago=i * 0.01,
            uid=179665000000000200 + i,
        )
        for i in range(n)
    ]
    groups = rank_groups(rows)
    assert len(groups) == 1
    assert groups[0]["count"] == n
    items = groups[0]["items"]
    # Полный список: все 20 элементов, от свежих к старым.
    assert len(items) == n
    assert [item["uid"] for item in items] == [
        179665000000000200 + i for i in range(n)
    ]
    # Отчёт формируется с отметкой о скрытых, но данные не теряются.
    report = build_report(rows, days=30, total=n)
    assert "…и ещё 5" in report
    assert len(groups[0]["items"]) == n


def test_build_report_items_limit_counters_and_distribution_full():
    """Счётчики журнала и распределение размеров групп считаются по
    полным данным группы, а не по обрезанному выводу списка вопросов."""
    from app.core import faq_report

    n = faq_report._ITEMS_LIMIT + 8  # 23 хода в одной группе
    rows = [
        _row(
            f"вопрос про отчёты номер {i}", days_ago=i * 0.01,
            uid=179665000000000300 + i,
        )
        for i in range(n)
    ]
    report = build_report(
        rows, days=30, total=n,
        action_counts={"approve": 2, "match_miss": 1},
    )
    # Статистика группы — по полному числу ходов (не по капу списка).
    assert f"{n}×" in report
    # Распределение — по полным данным: одна группа 3+ из 23 вопросов.
    dist = next(
        line for line in report.splitlines()
        if line.startswith("Размер групп:")
    )
    assert "3+ — 1 (23 вопроса)" in dist
    # Счётчики журнала независимы от капа вывода вопросов.
    assert "одобрений: 2" in report
    assert "промахов матчинга: 1" in report
    # Кап списка вопросов при этом действует.
    assert "…и ещё 8" in report


# ------------------------------------------------------------------
# Команда /faq в engine
# ------------------------------------------------------------------

@pytest.mark.asyncio
async def test_faq_denied_for_non_admin():
    """Не-админ получает отказ; данные при этом не читаются."""
    engine = _make_engine(is_admin=False)
    resp = await engine.process_message(_msg("/faq"))
    assert "только администратору" in resp.text


@pytest.mark.asyncio
async def test_faq_report_for_admin(monkeypatch):
    """Админ получает отчёт по данным телеметрии со счётчиками журнала."""
    engine = _make_engine(is_admin=True)
    _patch_telemetry(monkeypatch, engine, [
        (_iso(1), "кто работал на прошлой неделе", 2, 10.0, 100, None),
        (_iso(2), "Кто работал на прошлой неделе?", 3, 20.0, 200, None),
        (_iso(3), "сколько строк в таблицах", 1, 5.0, 50, None),
    ])
    counts = AsyncMock(return_value={"approve": 2, "match_miss": 1})
    monkeypatch.setattr("app.core.engine.fetch_action_counts", counts)

    resp = await engine.process_message(_msg("/faq"))

    assert "Частые вопросы за последние 30 дн." in resp.text
    assert "1. кто работал на прошлой неделе" in resp.text
    assert "2×" in resp.text
    # Счётчики журнала за период переданы из engine в отчёт.
    assert "одобрений: 2" in resp.text
    assert "промахов матчинга: 1" in resp.text
    counts.assert_awaited_once()


@pytest.mark.asyncio
async def test_faq_report_journal_unavailable(monkeypatch):
    """Журнал недоступен (None) — отчёт не падает, показывает отметку."""
    engine = _make_engine(is_admin=True)
    _patch_telemetry(monkeypatch, engine, [
        (_iso(1), "вопрос", 2, 10.0, 100, None),
    ])
    monkeypatch.setattr(
        "app.core.engine.fetch_action_counts",
        AsyncMock(return_value=None),
    )

    resp = await engine.process_message(_msg("/faq"))

    assert "Журнал действий: данные недоступны" in resp.text
    assert "Частые вопросы за последние 30 дн." in resp.text


@pytest.mark.asyncio
async def test_faq_custom_days_argument():
    """Аргумент дней проходит в запрос; некорректные аргументы — подсказка."""
    engine = _make_engine(is_admin=True)
    calls: list[int] = []

    async def fake_report(days: int) -> str:
        calls.append(days)
        return f"отчёт за {days} дн."

    engine._faq_report = fake_report  # type: ignore[method-assign]

    resp = await engine.process_message(_msg("/faq 7"))
    assert resp.text == "отчёт за 7 дн."
    assert calls == [7]

    resp = await engine.process_message(_msg("/faq abc"))
    assert "Использование: /faq" in resp.text

    resp = await engine.process_message(_msg("/faq 0"))
    assert "от 1 до 365" in resp.text

    resp = await engine.process_message(_msg("/faq 30 лишний"))
    assert "Использование: /faq" in resp.text


@pytest.mark.asyncio
async def test_faq_telemetry_disabled(monkeypatch):
    """Телеметрия выключена — внятное сообщение, чтение БД не выполняется."""
    engine = _make_engine(is_admin=True)
    engine.telemetry = MagicMock()
    engine.telemetry.enabled = False
    fetch = AsyncMock()
    monkeypatch.setattr("app.core.engine.fetch_question_rows", fetch)

    resp = await engine.process_message(_msg("/faq"))

    assert "Телеметрия пуста или выключена" in resp.text
    fetch.assert_not_awaited()


# ------------------------------------------------------------------
# rank_groups / parse_turn_sqls / sqls в выборке
# ------------------------------------------------------------------

def test_rank_groups_returns_key_and_latest_question():
    """rank_groups: ключ, частота и самый свежий сырой вопрос группы."""
    rows = [
        _row("Кто работал на прошлой неделе?", days_ago=3),
        _row("кто работал на прошлой неделе", days_ago=1),
        _row("сколько строк в таблицах", days_ago=2),
    ]
    groups = rank_groups(rows)
    assert groups[0]["key"] == "кто работал на прошлой неделе"
    assert groups[0]["count"] == 2
    # Сырой вопрос самой свежей строки группы (days_ago=1).
    assert groups[0]["question"] == "кто работал на прошлой неделе"
    assert groups[1]["key"] == "сколько строк в таблицах"


def test_rank_groups_items_full_list():
    """rank_groups: items — полный список исходных вопросов группы
    (question/uid/ts, от свежих к старым); логика группировки не меняется."""
    rows = [
        _row("Кто работал на прошлой неделе?", days_ago=3, uid=111),
        _row("кто работал на прошлой неделе", days_ago=1, uid=222),
        _row("сколько строк в таблицах", days_ago=2, uid=333),
    ]
    groups = rank_groups(rows)
    # Ключи/частоты/сортировка — как раньше (grouping не тронут).
    assert groups[0]["key"] == "кто работал на прошлой неделе"
    assert groups[0]["count"] == 2
    assert groups[1]["key"] == "сколько строк в таблицах"
    # items: все вопросы группы, от свежих к старым, с идентификаторами.
    items = groups[0]["items"]
    assert [item["question"] for item in items] == [
        "кто работал на прошлой неделе",
        "Кто работал на прошлой неделе?",
    ]
    assert [item["uid"] for item in items] == [222, 111]
    assert all(item["ts"] for item in items)
    # Одиночная группа — один item.
    assert len(groups[1]["items"]) == 1
    assert groups[1]["items"][0]["uid"] == 333


def test_parse_turn_sqls_variants():
    """parse_turn_sqls: JSON-список, битые данные, None, не-список."""
    assert parse_turn_sqls(json.dumps(["SELECT 1", "SELECT 2"])) == [
        "SELECT 1", "SELECT 2",
    ]
    assert parse_turn_sqls(None) == []
    assert parse_turn_sqls("") == []
    assert parse_turn_sqls("{not json") == []
    assert parse_turn_sqls('{"a": 1}') == []
    assert parse_turn_sqls(json.dumps(["SELECT 1", ""])) == ["SELECT 1"]


# ------------------------------------------------------------------
# /faq approve / list / drop + инъекция в промпт
# ------------------------------------------------------------------

def _make_faq_engine(monkeypatch, rows: list[tuple],
                     faq_rows: list[tuple] | None = None,
                     ) -> tuple[RepdixEngine, FakeFaqPool]:
    """Движок с телеметрией (строки turns) и in-memory faq_examples.

    Args:
        monkeypatch: фикстура pytest (автоматический откат подмены).
        rows: кортежи строк таблицы turns для отчёта /faq.
        faq_rows: начальное содержимое faq_examples (6-кортежи).

    Returns:
        Пара (движок, пул FAQ) — для проверок содержимого таблицы.
    """
    engine = _make_engine(is_admin=True)
    pool = FakeFaqPool(faq_rows)
    _patch_telemetry(monkeypatch, engine, rows)
    engine.telemetry.pool = pool
    return engine, pool


@pytest.mark.asyncio
async def test_faq_approve_saves_example(monkeypatch):
    """/faq approve <N>: вопрос + проверенный SQL хода уходят в faq_examples."""
    engine, pool = _make_faq_engine(monkeypatch, [
        (_iso(1), "кто работал на прошлой неделе", 2, 10.0, 100,
         json.dumps(["SELECT 1", "SELECT name FROM work"])),
    ])
    await engine.process_message(_msg("/faq"))
    resp = await engine.process_message(_msg("/faq approve 1"))

    assert "добавлен" in resp.text
    entries = await load_faq_entries(pool)
    assert len(entries) == 1
    assert entries[0]["question"] == "кто работал на прошлой неделе"
    # Последний SQL хода — тот, что сформировал ответ.
    assert entries[0]["sql"] == "SELECT name FROM work"
    assert entries[0]["approved_by"] == "123"


@pytest.mark.asyncio
async def test_faq_approve_updates_existing(monkeypatch):
    """Повторный approve той же группы обновляет пример (без дублей)."""
    engine, pool = _make_faq_engine(monkeypatch, [
        (_iso(2), "кто работал", 2, 10.0, 100, json.dumps(["SELECT 1"])),
        (_iso(1), "КТО РАБОТАЛ", 3, 20.0, 200, json.dumps(["SELECT 2"])),
    ])
    await engine.process_message(_msg("/faq"))
    resp = await engine.process_message(_msg("/faq approve 1"))
    assert "добавлен" in resp.text
    resp = await engine.process_message(_msg("/faq approve 1"))
    assert "обновлён" in resp.text
    entries = await load_faq_entries(pool)
    assert len(entries) == 1
    # Самый свежий ход с SQL — _iso(1) → SELECT 2.
    assert entries[0]["sql"] == "SELECT 2"


@pytest.mark.asyncio
async def test_faq_approve_writes_action_journal(monkeypatch):
    """/faq approve: действие фиксируется в журнале faq_actions (кто,
    какую группу, добавление/обновление) — сигнал, который нельзя
    восстановить задним числом."""
    engine, pool = _make_faq_engine(monkeypatch, [
        (_iso(1), "кто работал на прошлой неделе", 2, 10.0, 100,
         json.dumps(["SELECT name FROM work"])),
    ])
    await engine.process_message(_msg("/faq"))
    resp = await engine.process_message(_msg("/faq approve 1"))
    assert "добавлен" in resp.text

    assert len(pool.action_rows) == 1
    row = pool.action_rows[0]
    # Порядок полей — как в faq_journal._INSERT_FAQ_ACTION:
    # (uid, ts, action, actor_id, turn_uid, group_index, question,
    #  question_norm, candidate_question, candidate_uid, overlap,
    #  threshold, details).
    assert row[2] == "approve"
    assert row[3] == 123  # actor_id: user_id «123» → int
    assert row[4] is None  # turn_uid: группа может включать много ходов — привязки к конкретному ходу в approve нет
    assert row[5] == 1  # номер группы в отчёте
    assert row[6] == "кто работал на прошлой неделе"
    assert row[7] == question_norm_key("кто работал на прошлой неделе")
    details = json.loads(row[12])
    assert details["updated"] is False
    assert details["source_ts"]

    # Повторный approve той же группы — обновление существующего примера.
    resp = await engine.process_message(_msg("/faq approve 1"))
    assert "обновлён" in resp.text
    assert len(pool.action_rows) == 2
    assert json.loads(pool.action_rows[1][12])["updated"] is True


@pytest.mark.asyncio
async def test_faq_approve_without_prior_report():
    """approve до /faq — подсказка сначала выполнить отчёт."""
    engine = _make_engine(is_admin=True)

    resp = await engine.process_message(_msg("/faq approve 1"))

    assert "Сначала выполните /faq" in resp.text


@pytest.mark.asyncio
async def test_faq_approve_invalid_index(monkeypatch):
    """Номер вне диапазона групп — внятное сообщение."""
    engine, _pool = _make_faq_engine(monkeypatch, [
        (_iso(1), "единственный вопрос", 1, 5.0, 50, json.dumps(["SELECT 1"])),
    ])
    await engine.process_message(_msg("/faq"))

    resp = await engine.process_message(_msg("/faq approve 5"))

    assert "нет в последнем отчёте" in resp.text


@pytest.mark.asyncio
async def test_faq_approve_no_sql_in_turns(monkeypatch):
    """Группа без выполненных SQL — одобрять нечего, таблица не тронута."""
    engine, pool = _make_faq_engine(monkeypatch, [
        (_iso(1), "вопрос без sql", 1, 5.0, 50, None),
    ])
    await engine.process_message(_msg("/faq"))

    resp = await engine.process_message(_msg("/faq approve 1"))

    assert "не выполнено ни одного SQL" in resp.text
    assert pool.rows == []


@pytest.mark.asyncio
async def test_faq_list_and_drop(monkeypatch):
    """/faq list показывает нумерованные примеры; /faq drop <N> удаляет."""
    engine, pool = _make_faq_engine(monkeypatch, [
        (_iso(1), "кто работал", 2, 10.0, 100, json.dumps(["SELECT 1"])),
    ])
    await engine.process_message(_msg("/faq"))
    await engine.process_message(_msg("/faq approve 1"))

    resp = await engine.process_message(_msg("/faq list"))
    assert "FAQ-примеры (1)" in resp.text
    assert "1. кто работал" in resp.text
    assert "SELECT 1" in resp.text

    resp = await engine.process_message(_msg("/faq drop 9"))
    assert "Примера №9 нет" in resp.text

    resp = await engine.process_message(_msg("/faq drop 1"))
    assert "Пример удалён" in resp.text
    assert await load_faq_entries(pool) == []

    resp = await engine.process_message(_msg("/faq drop 1"))
    assert "FAQ пуст" in resp.text


@pytest.mark.asyncio
async def test_faq_list_empty(monkeypatch):
    """Пустой FAQ — подсказка, как добавить."""
    engine, _pool = _make_faq_engine(monkeypatch, [])

    resp = await engine.process_message(_msg("/faq list"))

    assert "FAQ-примеров пока нет" in resp.text


@pytest.mark.asyncio
async def test_faq_list_telemetry_disabled():
    """Список при выключенной телеметрии — явное сообщение о MySQL."""
    engine = _make_engine(is_admin=True)
    engine.telemetry = MagicMock()
    engine.telemetry.enabled = False

    resp = await engine.process_message(_msg("/faq list"))

    assert "Телеметрия пуста или выключена" in resp.text


@pytest.mark.asyncio
async def test_faq_examples_block_similarity():
    """_faq_examples_block: похожий вопрос — блок, несхожий — пусто."""
    engine = _make_engine(is_admin=True)
    engine.telemetry = MagicMock()
    engine.telemetry.enabled = True
    engine.telemetry.pool = FakeFaqPool([
        (1, "кто работал на прошлой неделе",
         "SELECT name FROM work WHERE dt >= '2026-11-30'",
         datetime(2026, 12, 1), "1", None),
    ])

    block = await engine._faq_examples_block(
        "а кто работал на прошлой неделе?"
    )
    assert "Проверенные запросы" in block
    assert "SELECT name FROM work" in block

    assert await engine._faq_examples_block("сколько строк в таблицах") == ""
    # Пустой FAQ (свежий движок, кэш пуст) — тоже пустой блок.
    fresh = _make_engine(is_admin=True)
    fresh.telemetry = MagicMock()
    fresh.telemetry.enabled = True
    fresh.telemetry.pool = FakeFaqPool([])
    assert await fresh._faq_examples_block("кто работал") == ""


@pytest.mark.asyncio
async def test_faq_block_injected_into_prompt(monkeypatch):
    """Интеграция: похожий FAQ-пример попадает в системный промпт LLM-ветки."""
    monkeypatch.setattr(
        "app.core.engine._build_base_prompt", lambda *a, **kw: "SYS",
    )
    engine = _make_engine(is_admin=False)
    engine.db_manager = MagicMock()
    engine.db_manager.get_schemas = AsyncMock(return_value=[])
    engine.db_manager.get_table_list = AsyncMock(return_value=[])
    engine.db_manager.get_db_config = MagicMock(return_value={})
    engine.db_manager.get_db_type = MagicMock(return_value="mysql")
    captured: list[list[dict]] = []

    class FakeLLM:
        def get_context_length(self, model_name):
            return 100000

        async def chat(self, messages, **kw):
            captured.append(messages)
            return {"choices": [{"message": {
                "content": "ok", "tool_calls": None,
            }}]}

    engine.llm_client = FakeLLM()
    # Курируемый пример в faq_examples — похожий на вопрос пользователя.
    engine.telemetry = MagicMock()
    engine.telemetry.enabled = True
    engine.telemetry.pool = FakeFaqPool([
        (1, "кто работал на прошлой неделе", "SELECT name FROM work",
         datetime(2026, 12, 1), "1", None),
    ])
    state = engine.sessions.get("123")
    state.current_db = "db"

    await engine.process_message(_msg("кто работал на прошлой неделе"))

    assert captured, "LLM не вызывалась"
    system_content = captured[0][0]["content"]
    assert "Проверенные запросы" in system_content
    assert "SELECT name FROM work" in system_content
