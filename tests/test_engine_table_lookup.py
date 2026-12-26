# tests/test_engine_table_lookup.py
"""Тесты детерминированной ветки поиска имени таблицы.

Регрессия бага «написал имя таблицы — говорит, что нет»: ветка искала
только в схеме по умолчанию. Теперь: поиск по ВСЕМ доступным схемам,
RBAC-гейт (существует, но нет доступа — отказ, а не «не найдена»),
принятие qualified-имени "schema.table" и предложение похожих имён.
"""

from __future__ import annotations

dv_file_version = '261223.01'

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

from app.core.engine import RepdixEngine
from app.core.rbac_guard import RBACGuard
from app.interfaces.base import ChatMessage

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

COLUMNS = [
    {"column_name": "id", "data_type": "bigint", "column_comment": "ID"},
    {"column_name": "revenue", "data_type": "decimal", "column_comment": ""},
]


def _make_engine(tmp_path: Path, user_roles: list[str]) -> RepdixEngine:
    """Движок с мок-БД (дефолтная схема db_analysis) и реальным RBACGuard."""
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
    db.get_table_schema = AsyncMock(return_value=list(COLUMNS))
    db.execute_query = AsyncMock(return_value=[])
    return engine


def _msg(text: str) -> ChatMessage:
    """Входящее сообщение от пользователя."""
    return ChatMessage(text=text, user_id="u1", chat_id="c1")


def test_short_name_found_in_other_schema(tmp_path: Path) -> None:
    """Таблица db_itzamna найдена по короткому имени (дефолт — db_analysis)."""
    engine = _make_engine(tmp_path, ["asr_reviewer"])

    response = asyncio.run(
        engine.process_message(_msg("c2t_asr_training_src"))
    )

    assert "не найдена" not in response.text
    assert "⛔" not in response.text
    # Структура запрошена именно в той схеме, где таблица существует.
    assert engine.db_manager.get_table_schema.await_args.args == (
        "main_db", "c2t_asr_training_src", "db_itzamna",
    )


def test_qualified_name_accepted(tmp_path: Path) -> None:
    """Ввод "schema.table" разбирается и ищется в указанной схеме."""
    engine = _make_engine(tmp_path, ["asr_reviewer"])

    response = asyncio.run(
        engine.process_message(_msg("db_itzamna.c2t_queue_transcrib"))
    )

    assert "не найдена" not in response.text
    assert engine.db_manager.get_table_schema.await_args.args == (
        "main_db", "c2t_queue_transcrib", "db_itzamna",
    )


def test_exists_but_no_access(tmp_path: Path) -> None:
    """Таблица существует, но роль без доступа: отказ RBAC, не «не найдена»."""
    engine = _make_engine(tmp_path, ["analyst"])

    response = asyncio.run(
        engine.process_message(_msg("c2t_asr_training_src"))
    )

    assert "⛔" in response.text
    assert "нет к ней доступа" in response.text
    # Структура недоступной таблицы из БД не запрашивается (защита от утечки).
    assert engine.db_manager.get_table_schema.await_count == 0


def test_not_found_suggests_similar(tmp_path: Path) -> None:
    """Неизвестное имя: «не найдена» + похожие таблицы доступного каталога."""
    engine = _make_engine(tmp_path, ["asr_reviewer"])

    response = asyncio.run(engine.process_message(_msg("asr_training")))

    assert "не найдена" in response.text
    assert (
        "Похожие доступные таблицы: db_itzamna.c2t_asr_training_src"
        in response.text
    )


def test_time_context_uses_found_schema(tmp_path: Path) -> None:
    """Временной маркер: MAX(дата) выполняется для найденной схемы (RBAC-гейт)."""
    engine = _make_engine(tmp_path, ["asr_reviewer"])
    state = engine.sessions.get("u1")
    state.history = [
        {"role": "user", "content": "когда последняя запись?"},
    ]
    engine.db_manager.get_table_schema = AsyncMock(return_value=[
        {"column_name": "created_at", "data_type": "datetime",
         "column_comment": ""},
    ])
    engine.db_manager.execute_query = AsyncMock(
        return_value=[{"last_date": "2026-12-20"}],
    )

    response = asyncio.run(
        engine.process_message(_msg("c2t_asr_training_src"))
    )

    assert "Последняя запись" in response.text
    assert "2026-12-20" in response.text
    # MAX посчитан именно для схемы, где таблица существует.
    sql = engine.db_manager.execute_query.await_args.args[1]
    assert "`db_itzamna`.`c2t_asr_training_src`" in sql
