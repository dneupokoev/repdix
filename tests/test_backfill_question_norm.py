# tests/test_backfill_question_norm.py
from __future__ import annotations

dv_file_version = '261207.01'
"""Тесты ручного батчевого бэкфилла ``turns.question_norm`` (скрипт
``backfill_question_norm.py`` в корне проекта).

Покрытие (живые БД и сеть не используются — ``TelemetryStore`` скрипта
заменён моком с in-memory таблицей ``turns``):

- устаревшие строки (``question_norm_ver IS NULL`` или не текущая версия)
  получают ключ ``question_norm_key(question)`` и текущую версию;
  строки с актуальной версией не трогаются;
- пустой вопрос: ключ NULL + текущая версия (сходимость — повторный
  прогон такую строку пропускает);
- идемпотентность: повторный прогон не выполняет ни одного UPDATE и не
  меняет данные (no-op);
- ``--dry-run``: только подсчёт, запись в БД не выполняется;
- ``--batch-size``: батчи обрабатывают все строки, цикл корректно
  завершается;
- телеметрия выключена (нет БД) — код возврата 1.
"""

import sys

import pytest

import backfill_question_norm
from app.core.faq_report import NORMALIZATION_VERSION, question_norm_key


class _FakeContext:
    """Асинхронный контекст-менеджер: при входе отдаёт оборачиваемый объект."""

    def __init__(self, obj: object) -> None:
        self._obj = obj

    async def __aenter__(self) -> object:
        return self._obj

    async def __aexit__(self, *exc: object) -> bool:
        return False


class _FakeTurnsCursor:
    """Курсор, имитирующий таблицу ``turns`` для скрипта бэкфилла.

    Отвечает на три запроса ``backfill_question_norm.py``: батчевый SELECT
    строк не текущей версии (semantics: ``question_norm_ver IS NULL OR
    <> версия``, ``ORDER BY uid LIMIT batch``), точечный UPDATE по uid и
    ``COUNT(*)`` для ``--dry-run``. Состояние таблицы — список словарей в
    ``pool.rows``; каждый выполненный UPDATE копируется в ``pool.updates``
    (для проверок состава и порядка записи).
    """

    def __init__(self, pool: "_FakeBackfillPool") -> None:
        self._pool = pool
        self._result: list[tuple] = []

    async def execute(self, sql: str, params: tuple | None = None) -> None:
        norm = " ".join(sql.split())
        self._pool.queries.append(norm)
        if norm.startswith("SELECT COUNT(*) FROM turns"):
            stale = [
                row for row in self._pool.rows
                if row["question_norm_ver"] != NORMALIZATION_VERSION
            ]
            self._result = [(len(stale),)]
        elif norm.startswith("SELECT uid, question FROM turns"):
            version, batch = params
            stale = sorted(
                (
                    row for row in self._pool.rows
                    if row["question_norm_ver"] != version
                ),
                key=lambda row: row["uid"],
            )[:batch]
            self._result = [
                (row["uid"], row["question"]) for row in stale
            ]
        elif norm.startswith("UPDATE turns SET"):
            key, version, uid = params
            row = next(
                item for item in self._pool.rows if item["uid"] == uid
            )
            row["question_norm"] = key
            row["question_norm_ver"] = version
            self._pool.updates.append((uid, key, version))
        else:
            raise AssertionError(f"Unexpected SQL: {norm}")

    async def fetchall(self) -> list:
        return list(self._result)

    async def fetchone(self):
        return self._result[0] if self._result else None


class _FakeBackfillConn:
    """Мок соединения aiomysql: используется только cursor()."""

    def __init__(self, pool: "_FakeBackfillPool") -> None:
        self._pool = pool

    def cursor(self) -> _FakeContext:
        return _FakeContext(_FakeTurnsCursor(self._pool))


class _FakeBackfillPool:
    """In-memory замена пула aiomysql для скрипта бэкфилла.

    ``rows`` — состояние таблицы ``turns`` (словари с полями uid,
    question, question_norm, question_norm_ver); ``queries`` — журнал
    выполненных SQL; ``updates`` — кортежи (uid, key, version) каждого
    выполненного UPDATE.
    """

    def __init__(self, rows: list[dict]) -> None:
        self.rows = rows
        self.queries: list[str] = []
        self.updates: list[tuple] = []

    def acquire(self) -> _FakeContext:
        return _FakeContext(_FakeBackfillConn(self))


class _FakeStore:
    """Замена ``TelemetryStore`` скрипта бэкфилла (без сети и .env)."""

    def __init__(self, pool: _FakeBackfillPool | None,
                 enabled: bool = True) -> None:
        self.pool = pool
        self.enabled = enabled

    async def start(self) -> None:
        return None

    async def close(self) -> None:
        return None


def _turn(uid: int, question: str,
          norm: str | None = None, ver: int | None = None) -> dict:
    """Строка ``turns`` для тестов бэкфилла."""
    return {
        "uid": uid, "question": question,
        "question_norm": norm, "question_norm_ver": ver,
    }


async def _run_backfill(monkeypatch, rows: list[dict], *argv: str,
                        enabled: bool = True
                        ) -> tuple[int, _FakeBackfillPool]:
    """Запускает ``backfill_question_norm.main()`` на in-memory таблице.

    Монтирует ``TelemetryStore`` скрипта (fake-пул), отключает ``load_dotenv``
    (тесты не читают .env) и подменяет ``sys.argv`` (аргументы CLI).

    Returns:
        Кортеж (код возврата main(), пул с журналом запросов/UPDATE).
    """
    pool = _FakeBackfillPool(rows)
    monkeypatch.setattr(
        backfill_question_norm, "TelemetryStore",
        lambda: _FakeStore(pool, enabled=enabled),
    )
    monkeypatch.setattr(
        backfill_question_norm, "load_dotenv",
        lambda *args, **kwargs: None,
    )
    monkeypatch.setattr(
        sys, "argv", ["backfill_question_norm.py", *argv],
    )
    rc = await backfill_question_norm.main()
    return rc, pool


@pytest.mark.asyncio
async def test_backfill_updates_stale_and_skips_current(monkeypatch):
    """Устаревшие строки получают ключ и текущую версию; строка с
    актуальной версией в выборку не попадает и не обновляется."""
    rows = [
        _turn(1, "Кто работал?"),  # версия NULL — история до колонок
        # старая версия + устаревший ключ
        _turn(2, "топ 5", norm="stale-key", ver=0),
        _turn(3, "актуальный",
              norm=question_norm_key("актуальный"),
              ver=NORMALIZATION_VERSION),  # уже обработано — не трогаем
    ]
    rc, pool = await _run_backfill(monkeypatch, rows)

    assert rc == 0
    # Строка 1: ключ вычислен той же функцией, что и при записи хода.
    assert rows[0]["question_norm"] == question_norm_key("Кто работал?")
    assert rows[0]["question_norm_ver"] == NORMALIZATION_VERSION
    # Строка 2: ключ пересчитан по текущим правилам (не «stale-key»).
    assert rows[1]["question_norm"] == question_norm_key("топ 5")
    assert rows[1]["question_norm_ver"] == NORMALIZATION_VERSION
    # Обновлены только устаревшие строки, в порядке uid.
    assert [uid for uid, _, _ in pool.updates] == [1, 2]
    # Строка 3 осталась нетронутой.
    assert rows[2]["question_norm"] == question_norm_key("актуальный")


@pytest.mark.asyncio
async def test_backfill_empty_question_gets_version_without_key(monkeypatch):
    """Пустой вопрос: ключ NULL + текущая версия — повторный прогон
    строку пропускает (сходимость идемпотентности не держится на данных)."""
    rows = [_turn(7, "   ")]
    rc, pool = await _run_backfill(monkeypatch, rows)

    assert rc == 0
    assert pool.updates == [(7, None, NORMALIZATION_VERSION)]
    assert rows[0]["question_norm"] is None
    assert rows[0]["question_norm_ver"] == NORMALIZATION_VERSION


@pytest.mark.asyncio
async def test_backfill_rerun_is_noop(monkeypatch):
    """Идемпотентность: после полного прогона повторный запуск не
    выполняет ни одного UPDATE и не меняет данные."""
    rows = [
        _turn(1, "вопрос А"),
        _turn(2, ""),  # пустой вопрос — ключ NULL, версия текущая
        _turn(3, "вопрос Б", norm=None, ver=0),
    ]
    rc1, pool1 = await _run_backfill(monkeypatch, rows)
    snapshot = [dict(row) for row in rows]
    rc2, pool2 = await _run_backfill(monkeypatch, rows)

    assert rc1 == 0 and rc2 == 0
    assert len(pool1.updates) == 3  # первый прогон обработал все строки
    assert pool2.updates == []  # повторный прогон: ни одного UPDATE
    assert rows == snapshot  # данные не изменились


@pytest.mark.asyncio
async def test_backfill_dry_run_does_not_write(monkeypatch):
    """--dry-run: только подсчёт строк, UPDATE не выполняется."""
    rows = [
        _turn(1, "вопрос А"),
        _turn(2, "актуальный",
              norm=question_norm_key("актуальный"),
              ver=NORMALIZATION_VERSION),
    ]
    rc, pool = await _run_backfill(monkeypatch, rows, "--dry-run")

    assert rc == 0
    assert pool.updates == []
    assert rows[0]["question_norm_ver"] is None  # данные не тронуты
    assert any("COUNT(*)" in query for query in pool.queries)
    assert not any(query.startswith("UPDATE") for query in pool.queries)


@pytest.mark.asyncio
async def test_backfill_batch_size_processes_all_rows(monkeypatch):
    """--batch-size 1: три устаревшие строки обрабатываются за три
    итерации; цикл завершается, когда батч меньше размера."""
    rows = [
        _turn(1, "вопрос 1"), _turn(2, "вопрос 2"), _turn(3, "вопрос 3"),
    ]
    rc, pool = await _run_backfill(
        monkeypatch, rows, "--batch-size", "1",
    )

    assert rc == 0
    assert len(pool.updates) == 3
    assert all(
        row["question_norm_ver"] == NORMALIZATION_VERSION for row in rows
    )
    assert all(
        row["question_norm"] == question_norm_key(row["question"])
        for row in rows
    )


@pytest.mark.asyncio
async def test_backfill_without_telemetry_returns_1(monkeypatch):
    """Телеметрия выключена (нет DB_REPDIX_*/связи) — код возврата 1."""
    rc, _pool = await _run_backfill(monkeypatch, [], enabled=False)
    assert rc == 1
