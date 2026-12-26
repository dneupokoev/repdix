# tests/test_engine_schema_catalog.py
"""Тесты блока «Доступные таблицы и поля» (каталог + динамические поля).

Регрессия бага «бот терял таблицы других схем»: после обсуждения темы A
(выручка) таблицы темы B (ASR) исчезали из промпта, потому что при
совпадении хоть одной таблицы выводились ТОЛЬКО совпавшие. Теперь каталог
полных имён присутствует всегда, поля остаются динамическими.
"""

from __future__ import annotations

dv_file_version = '261223.01'

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

from app.core.engine import RepdixEngine
from app.core.rbac_guard import RBACGuard

ROLES_YAML = """
roles:
  analyst:
    tables:
      db_analysis.pbi_centers_monthly:
        allowed_columns: "*"
      db_analysis.pbi_dialogs:
        allowed_columns: "*"
  asr_reviewer:
    tables:
      db_itzamna.c2t_asr_training_src:
        allowed_columns: "*"
      db_itzamna.c2t_queue_transcrib:
        allowed_columns: "*"
"""

ALL_TABLES = [
    "db_analysis.pbi_centers_monthly",
    "db_analysis.pbi_dialogs",
    "db_itzamna.c2t_asr_training_src",
    "db_itzamna.c2t_queue_transcrib",
]


def _make_engine(tmp_path: Path, user_roles: list[str]) -> RepdixEngine:
    """Движок с мок-БД (две схемы, четыре таблицы) и реальным RBACGuard."""
    um = MagicMock()
    um.get_user_roles.return_value = user_roles
    um.is_user_active.return_value = True
    um.is_admin.return_value = False
    engine = RepdixEngine(
        db_manager=MagicMock(),
        llm_client=None,
        cache_manager=None,
        user_manager=um,
        default_db="main_db",
    )
    roles_file = tmp_path / "roles.yaml"
    roles_file.write_text(ROLES_YAML, encoding="utf-8")
    engine.rbac = RBACGuard(roles_config_path=str(roles_file))

    db = engine.db_manager
    db.get_schemas = AsyncMock(return_value=["db_analysis", "db_itzamna"])
    db.get_table_list = AsyncMock(return_value=list(ALL_TABLES))
    db.get_db_config = MagicMock(
        return_value={"type": "mysql", "database": "db_analysis"},
    )
    db.get_db_type = MagicMock(return_value="mysql")
    db.get_table_schema = AsyncMock(return_value=[
        {"column_name": "id", "data_type": "bigint", "column_comment": "ID"},
        {"column_name": "revenue", "data_type": "decimal", "column_comment": ""},
    ])
    return engine


def test_catalog_shows_all_schemas_after_topic_switch(
    tmp_path: Path,
) -> None:
    """Выручка → ASR: каталог содержит таблицы ОБОИХ схем.

    История и last_sqls продолжают матчить pbi_centers_monthly, но каталог
    имён должен включать и таблицы db_itzamna (корневая причина RC1).
    """
    engine = _make_engine(tmp_path, ["analyst", "asr_reviewer"])
    state = engine.sessions.get("u1")
    state.history = [
        {"role": "user", "content": "покажи выручку по центрам"},
        {"role": "assistant", "content": "выручка в pbi_centers_monthly"},
    ]
    state.last_sqls = [
        "SELECT revenue FROM db_analysis.pbi_centers_monthly LIMIT 10",
    ]

    result = asyncio.run(
        engine._get_db_schema(state, "как дела с распознаванием?")
    )

    assert "db_itzamna: " in result
    assert "c2t_asr_training_src" in result
    assert "c2t_queue_transcrib" in result
    assert "pbi_centers_monthly" in result


def test_catalog_present_without_matches(tmp_path: Path) -> None:
    """Совпадений нет — каталог на месте, поля из БД не запрашиваются."""
    engine = _make_engine(tmp_path, ["analyst", "asr_reviewer"])
    state = engine.sessions.get("u1")

    result = asyncio.run(engine._get_db_schema(state, "привет"))

    for full_name in ALL_TABLES:
        assert full_name.rsplit(".", 1)[1] in result
    assert "Поля не описаны" in result
    assert engine.db_manager.get_table_schema.await_count == 0


def test_catalog_trimmed_by_rbac(tmp_path: Path) -> None:
    """Роль analyst: каталог содержит только таблицы db_analysis."""
    engine = _make_engine(tmp_path, ["analyst"])
    state = engine.sessions.get("u1")

    result = asyncio.run(engine._get_db_schema(state, "как дела?"))

    assert "pbi_centers_monthly" in result
    assert "db_itzamna" not in result
    assert "c2t_asr" not in result


def test_no_access_message(tmp_path: Path) -> None:
    """Роль без правил (viewer): явное сообщение об отсутствии доступа."""
    engine = _make_engine(tmp_path, [])
    state = engine.sessions.get("u1")

    result = asyncio.run(engine._get_db_schema(state, "привет"))

    assert result == "У вас нет доступа ни к одной таблице."


def test_fields_only_for_relevant_tables(tmp_path: Path) -> None:
    """Поля описаны только для сматчившейся таблицы; каталог всегда полный."""
    engine = _make_engine(tmp_path, ["analyst", "asr_reviewer"])
    state = engine.sessions.get("u1")

    result = asyncio.run(
        engine._get_db_schema(state, "что в таблице c2t_asr_training_src?")
    )

    assert "Таблица: db_itzamna.c2t_asr_training_src" in result
    assert "- id (bigint): ID" in result
    # Несвязанная таблица: имя есть в каталоге, поля не описаны.
    assert "pbi_centers_monthly" in result
    assert "Таблица: db_analysis.pbi_centers_monthly" not in result
    assert result.count("Таблица: ") == 1


def test_filter_uses_only_last_sql(tmp_path: Path) -> None:
    """_filter_target_tables учитывает только ПОСЛЕДНИЙ SQL (без залипания)."""
    engine = _make_engine(tmp_path, ["analyst", "asr_reviewer"])
    state = engine.sessions.get("u1")
    state.last_sqls = [
        "SELECT * FROM db_analysis.pbi_centers_monthly",
        "SELECT * FROM db_itzamna.c2t_asr_training_src",
    ]
    target = [
        ("db_analysis", "pbi_centers_monthly", None),
        ("db_analysis", "pbi_dialogs", None),
        ("db_itzamna", "c2t_asr_training_src", None),
        ("db_itzamna", "c2t_queue_transcrib", None),
    ]

    relevant, matched = engine._filter_target_tables(target, state, "")

    assert matched is True
    assert {table for _schema, table, _rules in relevant} == {
        "c2t_asr_training_src",
    }
