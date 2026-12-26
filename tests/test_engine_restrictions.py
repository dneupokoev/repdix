# tests/test_engine_restrictions.py
dv_file_version = '261225.04'
"""Тесты интеграции ограничений данных (meta.restrictions) в engine."""

import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
import yaml

from app.core.engine import RepdixEngine
from app.core.restrictions_config import RestrictionField, RestrictionsConfig
from app.core.restrictions_guard import RestrictionsScopeError
from app.core.user_manager import UserManager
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


def _users_yaml_with_scope(tmp_path: Path, role: str = "analyst") -> Path:
    """users.yaml с пользователем 8925565111 и ограничением center_name."""
    users_path = tmp_path / "users.yaml"
    users_path.write_text(
        yaml.safe_dump(
            {"users": [{
                "id": "8925565111",
                "username": "",
                "full_name": "Тест Дима",
                "is_active": True,
                "roles": [role],
                "comment": "",
                "meta": {"restrictions": {"center_name": ["13_Колпино"]}},
            }]},
            allow_unicode=True,
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    return users_path


def _center_config() -> RestrictionsConfig:
    """Конфиг поля center_name (значения — как в реальном restrictions.yaml)."""
    return RestrictionsConfig(
        fields=(
            RestrictionField(
                field="center_name",
                description="Центр",
                values=("13_Колпино", "01_Москва"),
            ),
        ),
    )


@pytest.mark.asyncio
async def test_process_message_llm_applies_scope_from_real_users_yaml(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """End-to-end LLM-ветка: scope из users.yaml доходит до выполнения SQL.

    Регрессия инцидента: при сохранённом ограничении center_name все
    таблицы с этой колонкой обязаны оборачиваться в подзапрос с фильтром
    до execute_query (а не после / только в промпте).
    """
    monkeypatch.setattr(
        "app.core.engine.load_restrictions", lambda: _center_config(),
    )
    um = UserManager(users_yaml_path=str(_users_yaml_with_scope(tmp_path)))
    engine = _make_engine(um)
    engine.restrictions_registry = FakeRegistry({
        ("db_analysis", "pbi_centers_monthly"): {"center_name"},
    })

    sql = (
        "SELECT `year_month`, COUNT(DISTINCT `center_name`) AS `centers` "
        "FROM `db_analysis`.`pbi_centers_monthly` "
        "GROUP BY `year_month` ORDER BY `year_month`"
    )

    class FakeLLM:
        def __init__(self) -> None:
            self.calls = 0

        def get_context_length(self, model: str) -> int:
            return 32768

        async def chat(self, messages, **kwargs):
            self.calls += 1
            if self.calls == 1:
                return {
                    "choices": [{
                        "message": {
                            "content": "",
                            "tool_calls": [{
                                "id": "call_1",
                                "type": "function",
                                "function": {
                                    "name": "execute_sql",
                                    "arguments": json.dumps({"sql": sql}),
                                },
                            }],
                        },
                    }],
                }
            return {
                "choices": [{
                    "message": {"content": "готово", "tool_calls": None},
                }],
            }

    engine.llm_client = FakeLLM()
    db = MagicMock()
    db.get_schemas = AsyncMock(return_value=[])
    db.get_table_list = AsyncMock(return_value=[])
    db.get_db_config = MagicMock(
        return_value={"type": "mysql", "database": "db_analysis"},
    )
    db.get_db_type = MagicMock(return_value="mysql")
    db.execute_query = AsyncMock(return_value=[{"year_month": "2026-12", "centers": 1}])
    engine.db_manager = db

    state = engine.sessions.get("8925565111")
    state.current_db = "main_db"
    msg = ChatMessage(user_id="8925565111", chat_id="8925565111", text="продажи?")

    await engine.process_message(msg)

    assert db.execute_query.await_count >= 1
    executed_sql = db.execute_query.await_args.args[1]
    assert "FROM (SELECT * FROM `db_analysis`.`pbi_centers_monthly`" in executed_sql
    assert "center_name IN ('13_Колпино')" in executed_sql


@pytest.mark.asyncio
async def test_process_message_manual_sql_applies_scope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ручной /sql также фильтруется по ограничению пользователя."""
    monkeypatch.setattr(
        "app.core.engine.load_restrictions", lambda: _center_config(),
    )
    um = UserManager(
        users_yaml_path=str(_users_yaml_with_scope(tmp_path, role="admin")),
    )
    engine = _make_engine(um)
    engine.restrictions_registry = FakeRegistry({
        ("db_analysis", "pbi_centers_monthly"): {"center_name"},
    })
    db = MagicMock()
    db.get_db_config = MagicMock(
        return_value={"type": "mysql", "database": "db_analysis"},
    )
    db.get_db_type = MagicMock(return_value="mysql")
    db.execute_query = AsyncMock(return_value=[{"centers": 1}])
    engine.db_manager = db

    state = engine.sessions.get("8925565111")
    state.current_db = "main_db"
    msg = ChatMessage(
        user_id="8925565111",
        chat_id="8925565111",
        text="/sql SELECT COUNT(DISTINCT center_name) AS centers FROM pbi_centers_monthly",
    )

    await engine.process_message(msg)

    db.execute_query.assert_awaited()
    executed_sql = db.execute_query.await_args.args[1]
    assert "center_name IN ('13_Колпино')" in executed_sql
