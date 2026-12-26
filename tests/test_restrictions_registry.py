# tests/test_restrictions_registry.py
dv_file_version = '261224.01'
"""Тесты для app.core.restrictions_registry (кэш колонок-ограничений)."""

import pytest

from app.core import restrictions_registry as rr_module
from app.core.restrictions_registry import RestrictionsRegistry

FIELDS = ["sample_field", "division"]


class FakeDBManager:
    """Заглушка DBManager: записывает запросы, отдаёт заданные строки."""

    def __init__(
        self,
        refresh_rows: list[dict] | None = None,
        point_rows: list[dict] | None = None,
        error: Exception | None = None,
    ) -> None:
        self.refresh_rows = refresh_rows or []
        self.point_rows = point_rows if point_rows is not None else []
        self.error = error
        self.queries: list[tuple[str, str, tuple | None]] = []

    async def execute_query(
        self, name: str, sql: str, params: tuple | None = None,
    ) -> list[dict]:
        self.queries.append((name, sql, params))
        if self.error is not None:
            raise self.error
        if sql.startswith("SELECT table_schema"):
            return list(self.refresh_rows)
        return list(self.point_rows)

    @property
    def refresh_calls(self) -> int:
        return sum(1 for _n, sql, _p in self.queries if sql.startswith("SELECT table_schema"))

    @property
    def point_calls(self) -> int:
        return sum(1 for _n, sql, _p in self.queries if not sql.startswith("SELECT table_schema"))


def _make_registry(dbm: FakeDBManager, fields: list[str] | None = FIELDS) -> RestrictionsRegistry:
    """Реестр с fields_getter по заданному списку полей."""
    field_list = list(fields) if fields is not None else []
    return RestrictionsRegistry(
        dbm, ttl_sec=900, fields_getter=lambda: list(field_list),
    )


@pytest.mark.asyncio
async def test_refresh_populates_flags_for_all_fields() -> None:
    """Полный рефреш наполняет реестр тройками (schema, table, column) → True."""
    dbm = FakeDBManager(refresh_rows=[
        {"table_schema": "db_demo", "table_name": "demo_centers_monthly",
         "column_name": "sample_field"},
        {"table_schema": "DB_DEMO", "table_name": "Demo_Finance_ODR_Monthly",
         "column_name": "Division"},
    ])
    registry = _make_registry(dbm)

    await registry.refresh("main_db")

    assert await registry.has_column(
        "main_db", "db_demo", "demo_centers_monthly", "sample_field",
    ) is True
    assert await registry.has_column(
        "main_db", "db_demo", "demo_finance_odr_monthly", "division",
    ) is True
    # Поле, которого у таблицы нет в результатах рефреша, проверяется
    # точечно; point_rows пусты → достоверный False.
    assert await registry.has_column(
        "main_db", "db_demo", "demo_centers_monthly", "division",
    ) is False
    # Точечный запрос ушёл ровно один (на неизвестную тройку).
    assert dbm.point_calls == 1


@pytest.mark.asyncio
async def test_refresh_passes_configured_fields_as_params() -> None:
    """Рефреш передаёт настроенные поля параметрами IN-запроса."""
    dbm = FakeDBManager(refresh_rows=[])
    registry = _make_registry(dbm)

    await registry.refresh("main_db")

    refresh_queries = [q for q in dbm.queries if q[1].startswith("SELECT table_schema")]
    assert len(refresh_queries) == 1
    _name, sql, params = refresh_queries[0]
    assert params == tuple(FIELDS)
    assert sql.count("%s") == len(FIELDS)


@pytest.mark.asyncio
async def test_empty_fields_skip_refresh_query() -> None:
    """Пустой конфиг (нет полей) — рефреш не ходит в БД."""
    dbm = FakeDBManager(refresh_rows=[
        {"table_schema": "s", "table_name": "t", "column_name": "sample_field"},
    ])
    registry = _make_registry(dbm, fields=[])

    await registry.refresh("main_db")

    assert dbm.queries == []
    # Точечная проверка при этом работает (scope может содержать поле
    # вне конфига — реестр обязан его проверить).
    dbm.point_rows = [{"1": 1}]
    assert await registry.has_column("main_db", "s", "t", "region") is True


@pytest.mark.asyncio
async def test_fields_getter_error_treated_as_empty() -> None:
    """Ошибка fields_getter — рефреш пропускается, реестр не падает."""
    dbm = FakeDBManager(refresh_rows=[])

    def _boom() -> list[str]:
        raise RuntimeError("config broken")

    registry = RestrictionsRegistry(dbm, ttl_sec=900, fields_getter=_boom)
    await registry.refresh("main_db")

    assert dbm.queries == []


@pytest.mark.asyncio
async def test_cache_miss_triggers_point_query_and_caches_result() -> None:
    """Промах кэша — точечный запрос; результат кэшируется."""
    dbm = FakeDBManager(point_rows=[{"1": 1}])
    registry = _make_registry(dbm)
    await registry.refresh("main_db")  # пустой реестр

    first = await registry.has_column("main_db", "db_demo", "new_table", "sample_field")
    second = await registry.has_column("main_db", "db_demo", "new_table", "sample_field")

    assert first is True
    assert second is True
    # Один точечный запрос на две проверки (результат закэширован).
    assert dbm.point_calls == 1
    # Параметры точечного запроса: колонка, схема, таблица (нижний регистр).
    _name, sql, params = dbm.queries[-1]
    assert params == ("sample_field", "db_demo", "new_table")


@pytest.mark.asyncio
async def test_point_query_error_returns_none_fail_closed() -> None:
    """Ошибка БД при точечной проверке — None (fail-closed), не False."""
    dbm = FakeDBManager(error=RuntimeError("connection lost"))
    registry = _make_registry(dbm)

    result = await registry.has_column("main_db", "db_demo", "any_table", "sample_field")

    assert result is None


@pytest.mark.asyncio
async def test_empty_parts_return_none_without_query() -> None:
    """Пустая схема/таблица/колонка — проверка невозможна (None), запросов нет."""
    dbm = FakeDBManager()
    registry = _make_registry(dbm)

    assert await registry.has_column("main_db", "", "any_table", "sample_field") is None
    assert await registry.has_column("main_db", "db_demo", "", "sample_field") is None
    assert await registry.has_column("main_db", "db_demo", "any_table", "") is None
    assert dbm.queries == []


@pytest.mark.asyncio
async def test_refresh_error_keeps_old_flags(monkeypatch: pytest.MonkeyPatch) -> None:
    """Ошибка рефреша не стирает старые данные (устаревший лучше пустого)."""
    dbm = FakeDBManager(refresh_rows=[
        {"table_schema": "db_demo", "table_name": "demo_centers_monthly",
         "column_name": "sample_field"},
    ])
    registry = _make_registry(dbm)
    await registry.refresh("main_db")
    assert await registry.has_column(
        "main_db", "db_demo", "demo_centers_monthly", "sample_field",
    ) is True

    # Теперь БД падает; принудительно устаревший TTL.
    dbm.error = RuntimeError("boom")
    now = [1000.0]
    monkeypatch.setattr(rr_module.time, "monotonic", lambda: now[0])
    now[0] += 10_000  # TTL давно истёк
    await registry.refresh("main_db")

    # Старые флаги на месте, точечный запрос не нужен.
    assert await registry.has_column(
        "main_db", "db_demo", "demo_centers_monthly", "sample_field",
    ) is True


@pytest.mark.asyncio
async def test_ttl_expiry_triggers_refresh(monkeypatch: pytest.MonkeyPatch) -> None:
    """По истечении TTL has_column выполняет полный рефреш."""
    dbm = FakeDBManager(refresh_rows=[])
    registry = _make_registry(dbm)

    now = [1000.0]
    monkeypatch.setattr(rr_module.time, "monotonic", lambda: now[0])

    await registry.refresh("main_db")
    assert dbm.refresh_calls == 1

    # В пределах TTL — рефреш не повторяется, точечный запрос по промаху.
    dbm.point_rows = []
    await registry.has_column("main_db", "db_demo", "other_table", "sample_field")
    assert dbm.refresh_calls == 1

    # TTL истёк — следующий вызов делает полный рефреш.
    now[0] += 901
    await registry.has_column("main_db", "db_demo", "other_table", "division")
    assert dbm.refresh_calls == 2
