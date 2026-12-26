# tests/test_uid_gen.py
from __future__ import annotations

dv_file_version = '261207.01'
"""Тесты генератора uid (app/core/uid_gen.py).

Покрытие (внешние ресурсы не нужны — модуль зависит только от stdlib):
- формат: ровно 18 цифр, timestamp-часть ≈ текущее время (1/100 секунды),
  инкремент в младших 6 разрядах;
- уникальность и монотонность синхронной серии (50k вызовов);
- инкремент начинается с 0; переполнение: используется 999999, счётчик
  обнуляется, пауза 1/100 с сдвигает timestamp;
- async: generate() в работающем loop возвращает Task, после await — int;
  переполнение в async-режиме (999999 → пауза asyncio.sleep → инкремент 0);
- смешанные вызовы: потоки (синхронно) и корутины (асинхронно) на одном
  генераторе — без дублей (защита единым локом);
- защита от отката часов: шаг назад → timestamp искусственно сдвигается
  вперёд; большой скачок назад — заворот 10**12 принимается;
- независимость счётчиков разных экземпляров UidGenerator.
"""

import asyncio
import threading
import time

import pytest

from app.core.uid_gen import (
    _TIMESTAMP_MOD,
    _TS_SHIFT,
    UidGenerator,
    uid_gen,
)


def test_sync_result_is_int_18_digits():
    """generate(_sync=True) вне loop — int ровно из 18 цифр."""
    uid = uid_gen.generate(_sync=True)
    assert isinstance(uid, int)
    assert len(str(uid)) == 18


def test_auto_context_without_loop_returns_int():
    """generate() без работающего loop — int (автоопределение контекста)."""
    uid = uid_gen.generate()
    assert isinstance(uid, int)
    assert len(str(uid)) == 18


def test_structure_timestamp_and_increment():
    """Старшие 12 цифр — timestamp (1/100 с), младшие 6 — инкремент < 10**6."""
    before = int(time.time() * 100)
    uid = uid_gen.generate(_sync=True)
    after = int(time.time() * 100)
    ts_part, inc_part = divmod(uid, _TS_SHIFT)
    assert before - 1 <= ts_part <= after + 1  # допуск на границы вызова
    assert 0 <= inc_part < 10 ** 6


def test_first_increment_is_zero():
    """Первый uid нового генератора использует инкремент 0."""
    gen = UidGenerator()
    assert gen.generate(_sync=True) % _TS_SHIFT == 0


def test_sync_series_unique_and_monotonic():
    """50k последовательных uid — все уникальны и неубывающие."""
    gen = UidGenerator()
    uids = [gen.generate(_sync=True) for _ in range(50_000)]
    assert len(set(uids)) == len(uids)
    assert all(b >= a for a, b in zip(uids, uids[1:]))


def test_overflow_uses_max_then_resets_with_pause():
    """Переполнение: 999999 используется, счётчик → 0, пауза сдвигает timestamp."""
    gen = UidGenerator()
    gen._increment = 999_998
    u1 = gen.generate(_sync=True)  # инкремент 999998
    u2 = gen.generate(_sync=True)  # инкремент 999999 → пауза 1/100 с + сброс
    u3 = gen.generate(_sync=True)  # инкремент 0 после паузы
    assert u1 % _TS_SHIFT == 999_998
    assert u2 % _TS_SHIFT == 999_999
    assert u3 % _TS_SHIFT == 0
    # Пауза (≥ 10 мс) гарантирует сдвиг timestamp минимум на 1 сотую секунды.
    assert u3 // _TS_SHIFT > u2 // _TS_SHIFT


@pytest.mark.asyncio
async def test_async_generate_returns_task_then_int():
    """generate() в loop — Task; после await — int (18 цифр)."""
    task = uid_gen.generate()
    assert asyncio.isfuture(task)
    uid = await task
    assert isinstance(uid, int)
    assert len(str(uid)) == 18


@pytest.mark.asyncio
async def test_async_sync_true_returns_int_directly():
    """_sync=True внутри loop — int сразу, без обёртки Task."""
    uid = uid_gen.generate(_sync=True)
    assert isinstance(uid, int)
    assert not asyncio.isfuture(uid)


@pytest.mark.asyncio
async def test_async_overflow_pause_and_uniqueness():
    """Async-переполнение: 999999 → пауза → инкремент 0; параллельно — уникальность."""
    gen = UidGenerator()
    gen._increment = 999_999
    u1 = await gen.generate()
    assert u1 % _TS_SHIFT == 999_999
    u2 = await gen.generate()
    assert u2 % _TS_SHIFT == 0
    assert u2 // _TS_SHIFT > u1 // _TS_SHIFT  # пауза сдвинула timestamp

    uids = await asyncio.gather(*(gen.generate() for _ in range(5_000)))
    assert len(set(uids)) == len(uids)
    assert all(u >= u2 for u in uids)


@pytest.mark.asyncio
async def test_mixed_sync_threads_and_async_no_duplicates():
    """Смешанные вызовы: 4 потока (синхронно) + 3 корутины — без дублей.

    Регрессия на дефект оригинала: два независимых лока (threading и asyncio)
    не исключали синхронный и асинхронный пути друг с другом → гонка по
    инкременту. Здесь единый threading.Lock на оба пути.
    """
    gen = UidGenerator()
    per_worker = 5_000
    thread_results: list[list[int]] = [[] for _ in range(4)]

    def sync_worker(index: int) -> None:
        local = thread_results[index]
        for _ in range(per_worker):
            local.append(gen.generate(_sync=True))

    threads = [threading.Thread(target=sync_worker, args=(i,)) for i in range(4)]
    for t in threads:
        t.start()

    async def async_worker() -> list[int]:
        return [await gen.generate() for _ in range(per_worker)]

    async_results = await asyncio.gather(*(async_worker() for _ in range(3)))
    for t in threads:
        t.join()

    all_uids = [u for part in thread_results for u in part]
    all_uids += [u for part in async_results for u in part]
    assert len(all_uids) == 7 * per_worker
    assert len(set(all_uids)) == len(all_uids)


def test_clock_regression_advances_timestamp(monkeypatch):
    """Шаг часов назад (NTP): timestamp искусственно сдвигается вперёд."""
    gen = UidGenerator()
    clock = {"ts": 1_000_000}
    monkeypatch.setattr(gen, "_now_cs", lambda: clock["ts"])
    u1 = gen.generate(_sync=True)
    assert u1 // _TS_SHIFT == 1_000_000
    clock["ts"] = 900_000  # откат на 100 тыс. сотых долей секунды (≈ 1000 с)
    u2 = gen.generate(_sync=True)
    assert u2 // _TS_SHIFT == 1_000_001  # сдвинут искусственно на 1
    u3 = gen.generate(_sync=True)
    assert u3 // _TS_SHIFT == 1_000_002
    assert u1 < u2 < u3  # uid не убывают при откате часов


def test_timestamp_wraparound_accepted(monkeypatch):
    """Большой скачок назад (> допуска) — заворот 10**12, новое значение принимается."""
    gen = UidGenerator()
    clock = {"ts": _TIMESTAMP_MOD - 5}
    monkeypatch.setattr(gen, "_now_cs", lambda: clock["ts"])
    u1 = gen.generate(_sync=True)
    assert u1 // _TS_SHIFT == _TIMESTAMP_MOD - 5
    clock["ts"] = 3  # «заворот» в начало эпохи
    u2 = gen.generate(_sync=True)
    assert u2 // _TS_SHIFT == 3


def test_instances_have_independent_counters():
    """Разные экземпляры UidGenerator: счётчики независимы, каждый с 0."""
    a = UidGenerator()
    b = UidGenerator()
    assert a.generate(_sync=True) % _TS_SHIFT == 0
    assert b.generate(_sync=True) % _TS_SHIFT == 0
    assert a.generate(_sync=True) % _TS_SHIFT == 1
    assert b.generate(_sync=True) % _TS_SHIFT == 1
