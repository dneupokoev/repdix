# tests/test_engine_restrictions.py
dv_file_version = '261223.01'
"""Тесты интеграции ограничений данных (meta.restrictions) в engine."""

from unittest.mock import AsyncMock, MagicMock

import pytest

from app.core.engine import RepdixEngine
from app.core.restrictions_config import RestrictionField, RestrictionsConfig
from app.core.restrictions_guard import RestrictionsScopeError
from app.interfaces.base import ChatMessage


class FakeRegistry:
    """Реестр с заданным набором колонок-ограничений на таблицу."""

    def __init__(self, columns: dict[tuple[str, str], set[str]]) -> None:
        self.columns = {
            (s.lower(), t.lower()): {c.lower() for c in cols}
            for (s, t), cols in columns.items()
        }

    async def has_column(
        self, db_name: str, schema: str, table: str, column: str,
    ) -> bool | None:
        return column.lower() in self.columns.get(
            (schema.lower(), table.lower()), set(),
        )


class BrokenRegistry:
    """Реестр, который не смог проверить таблицу (fail-closed)."""

    async def has_column(self, db_name: str, schema: str, table: str, column: str):
        return None


def _make_engine(user_manager) -> RepdixEngine:
    """Engine без БД/LLM (только логика ограничений)."""
    return RepdixEngine(
        db_manager=None, llm_client=None, cache_manager=None,
        user_manager=user_manager,
    )


def _config_with_center() -> RestrictionsConfig:
    """Конфиг с одним полем sample_field (описание + значения)."""
    return RestrictionsConfig(
        fields=(
            RestrictionField(
                field="sample_field",
                description="Филиалы (центры)",
                values=("Пример_А", "Пример_Т"),
            ),
        ),
    )


@pytest.fixture
def engine_with_scope(monkeypatch: pytest.MonkeyPatch):
    """Engine c user_manager, отдающим scope, и пустым конфигом."""
    um = MagicMock()
    um.get_restriction_scope.return_value = {"sample_field": ["Пример_А"]}
    engine = _make_engine(um)
    monkeypatch.setattr(
        "app.core.engine.load_restrictions", lambda: _config_with_center(),
    )
    return engine, um


@pytest.mark.asyncio
async def test_filter_no_scope_is_noop(engine_with_scope) -> None:
    """Scope не задан — SQL не меняется, реестр не опрашивается."""
    engine, um = engine_with_scope
    um.get_restriction_scope.return_value = None
    engine.restrictions_registry = FakeRegistry(
        {("public", "tbl"): {"sample_field"}},
    )
    state = engine.sessions.get("123")
    state.current_db = "main_db"

    sql, error = await engine._apply_restrictions_filter(
        "SELECT 1 FROM tbl", state, "123",
    )

    assert error is None
    assert sql == "SELECT 1 FROM tbl"


@pytest.mark.asyncio
async def test_filter_no_user_manager_is_noop(monkeypatch: pytest.MonkeyPatch) -> None:
    """Без user_manager (отладочный запуск) фильтр — no-op."""
    monkeypatch.setattr(
        "app.core.engine.load_restrictions", lambda: _config_with_center(),
    )
    engine = _make_engine(None)
    engine.restrictions_registry = FakeRegistry(
        {("public", "tbl"): {"sample_field"}},
    )
    state = engine.sessions.get("123")
    state.current_db = "main_db"

    sql, error = await engine._apply_restrictions_filter(
        "SELECT 1 FROM tbl", state, "123",
    )

    assert error is None
    assert sql == "SELECT 1 FROM tbl"


@pytest.mark.asyncio
async def test_filter_rewrites_sql_with_scope(engine_with_scope) -> None:
    """Scope задан, колонка есть — SQL переписан фильтром IN(...)."""
    engine, _um = engine_with_scope
    engine.restrictions_registry = FakeRegistry(
        {("public", "tbl"): {"sample_field"}},
    )
    state = engine.sessions.get("123")
    state.current_db = "main_db"

    sql, error = await engine._apply_restrictions_filter(
        "SELECT * FROM tbl", state, "123",
    )

    assert error is None
    assert "sample_field IN ('Пример_А')" in sql


@pytest.mark.asyncio
async def test_filter_table_without_column_not_wrapped(
    engine_with_scope,
) -> None:
    """У таблицы нет колонки-ограничения — SQL не меняется."""
    engine, _um = engine_with_scope
    engine.restrictions_registry = FakeRegistry({})
    state = engine.sessions.get("123")
    state.current_db = "main_db"

    sql, error = await engine._apply_restrictions_filter(
        "SELECT * FROM other_tbl", state, "123",
    )

    assert error is None
    assert sql == "SELECT * FROM other_tbl"


@pytest.mark.asyncio
async def test_filter_fail_closed_on_registry_error(
    engine_with_scope,
) -> None:
    """Реестр не смог проверить таблицу — блокировка (fail-closed)."""
    engine, _um = engine_with_scope
    engine.restrictions_registry = BrokenRegistry()
    state = engine.sessions.get("123")
    state.current_db = "main_db"

    sql, error = await engine._apply_restrictions_filter(
        "SELECT * FROM tbl", state, "123",
    )

    assert error is not None
    assert "заблокирован" in error.lower()
    # SQL не переписан — выполнение запрещено вызывающим кодом.
    assert sql == "SELECT * FROM tbl"


@pytest.mark.asyncio
async def test_filter_exclude_tables_passed_from_config(
    engine_with_scope, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """exclude_tables из конфига доходят до гарда."""
    engine, _um = engine_with_scope
    monkeypatch.setattr(
        "app.core.engine.load_restrictions",
        lambda: RestrictionsConfig(
            fields=(
                RestrictionField(field="sample_field", values=("Пример_А",)),
            ),
            exclude_tables=frozenset({"public.tbl"}),
        ),
    )
    engine.restrictions_registry = FakeRegistry(
        {("public", "tbl"): {"sample_field"}},
    )
    state = engine.sessions.get("123")
    state.current_db = "main_db"

    sql, error = await engine._apply_restrictions_filter(
        "SELECT * FROM tbl", state, "123",
    )

    assert error is None
    assert sql == "SELECT * FROM tbl"


@pytest.mark.asyncio
async def test_format_restriction_details_with_description(
    engine_with_scope,
) -> None:
    """Описание поля берётся из конфига; поле вне конфига — только имя."""
    engine, _um = engine_with_scope

    details = await engine._format_restriction_details({
        "sample_field": ["Пример_А", "Пример_Т"],
        "region": ["Север"],
    })

    assert "sample_field (Филиалы (центры)): Пример_А, Пример_Т" in details
    assert "region: Север" in details
    assert ";" in details


@pytest.mark.asyncio
async def test_restriction_block_in_system_prompt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Scope пользователя попадает в системный промпт (restrictions_block)."""
    um = MagicMock()
    um.is_admin.return_value = False
    um.is_user_active.return_value = True
    um.get_user_roles.return_value = ["analyst"]
    um.get_restriction_scope.return_value = {"sample_field": ["Пример_А"]}
    engine = _make_engine(um)
    monkeypatch.setattr(
        "app.core.engine.load_restrictions", lambda: _config_with_center(),
    )

    captured: dict = {}

    class FakeLLM:
        def get_context_length(self, m):
            return 32768

        async def chat(self, messages, **kw):
            captured["system"] = messages[0]["content"]
            return {
                "choices": [{"message": {"content": "ok", "tool_calls": None}}],
            }

    engine.llm_client = FakeLLM()
    engine.db_manager = MagicMock()
    engine.db_manager.get_schemas = AsyncMock(return_value=[])
    engine.db_manager.get_table_list = AsyncMock(return_value=[])
    engine.db_manager.get_db_config = MagicMock(return_value={})
    engine.db_manager.get_db_type = MagicMock(return_value="mysql")

    state = engine.sessions.get("123")
    state.current_db = "db"

    msg = ChatMessage(user_id="123", chat_id="123", text="привет")
    await engine.process_message(msg)

    system = captured.get("system", "")
    assert "Доступ пользователя к данным ограничен" in system
    assert "sample_field (Филиалы (центры)): Пример_А" in system


@pytest.mark.asyncio
async def test_no_restriction_block_without_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Без scope промпт не содержит блока ограничений."""
    um = MagicMock()
    um.is_admin.return_value = False
    um.is_user_active.return_value = True
    um.get_user_roles.return_value = ["analyst"]
    um.get_restriction_scope.return_value = None
    engine = _make_engine(um)
    monkeypatch.setattr(
        "app.core.engine.load_restrictions", lambda: _config_with_center(),
    )

    captured: dict = {}

    class FakeLLM:
        def get_context_length(self, m):
            return 32768

        async def chat(self, messages, **kw):
            captured["system"] = messages[0]["content"]
            return {
                "choices": [{"message": {"content": "ok", "tool_calls": None}}],
            }

    engine.llm_client = FakeLLM()
    engine.db_manager = MagicMock()
    engine.db_manager.get_schemas = AsyncMock(return_value=[])
    engine.db_manager.get_table_list = AsyncMock(return_value=[])
    engine.db_manager.get_db_config = MagicMock(return_value={})
    engine.db_manager.get_db_type = MagicMock(return_value="mysql")

    state = engine.sessions.get("123")
    state.current_db = "db"

    msg = ChatMessage(user_id="123", chat_id="123", text="привет")
    await engine.process_message(msg)

    assert "Доступ пользователя к данным ограничен" not in captured.get(
        "system", "",
    )
