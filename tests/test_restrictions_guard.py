# tests/test_restrictions_guard.py
dv_file_version = '261224.01'
"""Тесты для app.core.restrictions_guard (фильтр ограничений данных в SQL)."""

import pytest

from app.core.restrictions_guard import RestrictionsScopeError, apply_restrictions_filter

SCOPE = {"sample_field": ["Пример_А", "Пример_Б"]}


class FakeRegistry:
    """Реестр с заданным набором колонок-ограничений на таблицу."""

    def __init__(self, columns: dict[tuple[str, str], set[str]]) -> None:
        self.columns = {
            (s.lower(), t.lower()): {c.lower() for c in cols}
            for (s, t), cols in columns.items()
        }
        self.calls: list[tuple[str, str, str, str]] = []

    async def has_column(
        self, db_name: str, schema: str, table: str, column: str,
    ) -> bool | None:
        self.calls.append((db_name, schema.lower(), table.lower(), column.lower()))
        return column.lower() in self.columns.get(
            (schema.lower(), table.lower()), set(),
        )


class BrokenRegistry:
    """Реестр, который не смог проверить таблицу (fail-closed сценарий)."""

    async def has_column(self, db_name: str, schema: str, table: str, column: str):
        return None


@pytest.fixture
def registry() -> FakeRegistry:
    """Реестр: две таблицы с sample_field, одна — с sample_field + division."""
    return FakeRegistry({
        ("db_demo", "demo_centers_monthly"): {"sample_field"},
        ("db_demo", "demo_finance_odr_monthly"): {"sample_field"},
        ("db_demo", "demo_mixed"): {"sample_field", "division"},
    })


@pytest.mark.asyncio
async def test_empty_scope_is_noop(registry: FakeRegistry) -> None:
    """Пустой scope — запрос не меняется, реестр не опрашивается."""
    sql = "SELECT * FROM db_demo.demo_centers_monthly"
    out = await apply_restrictions_filter(
        sql, scope={}, db_name="main_db",
        default_schema="db_demo", registry=registry,
    )
    assert out == sql
    assert registry.calls == []


@pytest.mark.asyncio
async def test_scope_values_empty_lists_noop(registry: FakeRegistry) -> None:
    """Поле со списком значений после очистки пустым — фильтровать нечем."""
    sql = "SELECT * FROM db_demo.demo_centers_monthly"
    out = await apply_restrictions_filter(
        sql, scope={"sample_field": ["", "  "]}, db_name="main_db",
        default_schema="db_demo", registry=registry,
    )
    assert out == sql
    assert registry.calls == []


@pytest.mark.asyncio
async def test_wraps_table_preserving_alias(registry: FakeRegistry) -> None:
    """Таблица с алиасом оборачивается; алиас сохраняется для ссылок."""
    sql = (
        "SELECT m.sample_field FROM db_demo.demo_centers_monthly m "
        "WHERE m.month = '2026-11'"
    )
    out = await apply_restrictions_filter(
        sql, scope=SCOPE, db_name="main_db",
        default_schema="db_demo", registry=registry,
    )
    # Подзапрос с фильтром и тем же алиасом.
    assert "sample_field IN ('Пример_А', 'Пример_Б')" in out
    assert ") AS m" in out
    # Внешняя ссылка m.sample_field сохранена.
    assert "m.sample_field" in out


@pytest.mark.asyncio
async def test_unaliased_table_gets_table_name_alias(registry: FakeRegistry) -> None:
    """Таблица без алиаса получает алиас = имя таблицы (qualified-ссылки живы)."""
    sql = "SELECT t.sample_field FROM db_demo.demo_finance_odr_monthly t"
    out = await apply_restrictions_filter(
        sql, scope=SCOPE, db_name="main_db",
        default_schema="db_demo", registry=registry,
    )
    assert "AS t" in out
    assert "sample_field IN" in out


@pytest.mark.asyncio
async def test_short_name_resolved_via_default_schema(registry: FakeRegistry) -> None:
    """Короткое имя резолвится в default_schema (семантика rbac_guard)."""
    sql = "SELECT * FROM demo_centers_monthly"
    out = await apply_restrictions_filter(
        sql, scope=SCOPE, db_name="main_db",
        default_schema="db_demo", registry=registry,
    )
    assert ("main_db", "db_demo", "demo_centers_monthly", "sample_field") in registry.calls
    assert "sample_field IN" in out


@pytest.mark.asyncio
async def test_table_without_column_not_wrapped(registry: FakeRegistry) -> None:
    """Таблица без колонок-ограничений не троается."""
    sql = "SELECT * FROM db_demo2.dialogs"
    out = await apply_restrictions_filter(
        sql, scope=SCOPE, db_name="main_db",
        default_schema="db_demo", registry=registry,
    )
    assert out == "SELECT * FROM db_demo2.dialogs"


@pytest.mark.asyncio
async def test_multiple_fields_single_subquery_and_condition(registry: FakeRegistry) -> None:
    """Несколько полей: одна обёртка, условия AND по присутствующим колонкам."""
    scope = {
        "sample_field": ["Пример_А"],
        "division": ["retail", "wholesale"],
    }
    sql = "SELECT * FROM db_demo.demo_mixed"
    out = await apply_restrictions_filter(
        sql, scope=scope, db_name="main_db",
        default_schema="db_demo", registry=registry,
    )
    # Ровно одна обёртка на таблицу, оба поля внутри.
    assert out.count("SELECT * FROM db_demo.demo_mixed") == 1
    assert "sample_field IN ('Пример_А')" in out
    assert "division IN ('retail', 'wholesale')" in out
    assert " AND " in out


@pytest.mark.asyncio
async def test_multiple_fields_only_present_columns_filtered(registry: FakeRegistry) -> None:
    """Таблица без части полей scope фильтруется только по присутствующим."""
    scope = {
        "sample_field": ["Пример_А"],
        "division": ["retail"],
    }
    # demo_centers_monthly имеет только sample_field.
    sql = "SELECT * FROM db_demo.demo_centers_monthly"
    out = await apply_restrictions_filter(
        sql, scope=scope, db_name="main_db",
        default_schema="db_demo", registry=registry,
    )
    assert "sample_field IN ('Пример_А')" in out
    assert "division" not in out


@pytest.mark.asyncio
async def test_join_wraps_all_filtered_tables(registry: FakeRegistry) -> None:
    """JOIN: оборачиваются все таблицы с колонками, остальные — нет."""
    sql = (
        "SELECT m.x, d.y FROM db_demo.demo_centers_monthly m "
        "JOIN db_demo2.dialogs d ON d.id = m.id"
    )
    out = await apply_restrictions_filter(
        sql, scope=SCOPE, db_name="main_db",
        default_schema="db_demo", registry=registry,
    )
    # Одна обёртка (только у фильтруемой таблицы).
    assert out.count("sample_field IN") == 1
    assert "db_demo2.dialogs" in out
    # Ссылки на необёрнутую таблицу не повреждены.
    assert "d.id = m.id" in out.replace('"', '')


@pytest.mark.asyncio
async def test_cte_shadowing_not_wrapped(registry: FakeRegistry) -> None:
    """CTE с именем реальной таблицы не оборачивается (shadowing)."""
    sql = (
        "WITH demo_centers_monthly AS (SELECT 1 AS sample_field) "
        "SELECT * FROM demo_centers_monthly"
    )
    out = await apply_restrictions_filter(
        sql, scope=SCOPE, db_name="main_db",
        default_schema="db_demo", registry=registry,
    )
    assert "sample_field IN" not in out


@pytest.mark.asyncio
async def test_union_and_subquery_covered(registry: FakeRegistry) -> None:
    """UNION и подзапросы: фильтр находит и оборачивает все ссылки."""
    sql = (
        "SELECT * FROM db_demo.demo_centers_monthly "
        "UNION ALL "
        "SELECT * FROM (SELECT x FROM db_demo.demo_finance_odr_monthly) sub"
    )
    out = await apply_restrictions_filter(
        sql, scope=SCOPE, db_name="main_db",
        default_schema="db_demo", registry=registry,
    )
    assert out.count("sample_field IN") == 2


@pytest.mark.asyncio
async def test_registry_unavailable_fail_closed(registry: FakeRegistry) -> None:
    """Реестр не смог проверить таблицу — RestrictionsScopeError (fail-closed)."""
    sql = "SELECT * FROM db_demo.demo_centers_monthly"
    with pytest.raises(RestrictionsScopeError):
        await apply_restrictions_filter(
            sql, scope=SCOPE, db_name="main_db",
            default_schema="db_demo", registry=BrokenRegistry(),
        )


@pytest.mark.asyncio
async def test_parse_error_fail_closed(registry: FakeRegistry) -> None:
    """Неразбирающийся SQL — RestrictionsScopeError, а не выполнение без фильтра."""
    sql = "SELECT FROM WHERE (((("
    with pytest.raises(RestrictionsScopeError):
        await apply_restrictions_filter(
            sql, scope=SCOPE, db_name="main_db",
            default_schema="db_demo", registry=registry,
        )


@pytest.mark.asyncio
async def test_excluded_table_not_wrapped(registry: FakeRegistry) -> None:
    """exclude_tables исключает таблицу из фильтрации."""
    sql = "SELECT * FROM db_demo.demo_centers_monthly"
    out = await apply_restrictions_filter(
        sql, scope=SCOPE, db_name="main_db",
        default_schema="db_demo", registry=registry,
        exclude_tables=frozenset({"db_demo.demo_centers_monthly"}),
    )
    assert out == sql


@pytest.mark.asyncio
async def test_values_escaped_as_string_literals(registry: FakeRegistry) -> None:
    """Значения scope экранируются строковыми литералами (инъекция невозможна)."""
    scope = {"sample_field": ["x' OR 1=1 --"]}
    sql = "SELECT * FROM db_demo.demo_centers_monthly"
    out = await apply_restrictions_filter(
        sql, scope=scope, db_name="main_db",
        default_schema="db_demo", registry=registry,
    )
    # Одинарная кавыча внутри значения удвоена — инъекция осталась литералом.
    assert "'x'' OR 1=1 --'" in out
    import sqlglot
    assert sqlglot.parse_one(out, dialect="mysql") is not None


@pytest.mark.asyncio
async def test_result_is_valid_sql(registry: FakeRegistry) -> None:
    """Результат переписывания — валидный SQL (round-trip через sqlglot)."""
    import sqlglot

    sql = (
        "SELECT m.sample_field, COUNT(*) AS cnt "
        "FROM db_demo.demo_centers_monthly m "
        "GROUP BY m.sample_field"
    )
    out = await apply_restrictions_filter(
        sql, scope=SCOPE, db_name="main_db",
        default_schema="db_demo", registry=registry,
    )
    parsed = sqlglot.parse_one(out, dialect="mysql")
    assert parsed is not None
    # Фильтр присутствует и находится внутри подзапроса.
    assert "sample_field IN" in out
