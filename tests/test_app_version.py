# tests/test_app_version.py
from __future__ import annotations

dv_file_version = '261225.01'
"""Тесты единой версии приложения (app/core/settings.py::APP_VERSION).

Покрытие (живые БД и сеть не используются):
- отображение версии в Telegram (/start, все ветки приветствия);
- отображение версии в CLI (стартовый баннер);
- отображение версии в ответах engine (/settings, /help);
- запись версии в audit.log (старт/остановка app/main.py, сводки хода,
  SQL-аудит, развёртывание SELECT *);
- миграция migrations/V002__app_version_columns.sql: ALTER TABLE для
  четырёх таблиц телеметрии (turns, turn_feedback, faq_actions,
  sql_errors).
"""

import asyncio
import logging
from unittest.mock import AsyncMock, MagicMock

import pytest

import app.main as main_module
from app.core.engine import RepdixEngine
from app.core.settings import APP_VERSION
from app.interfaces.base import ChatMessage
from app.interfaces.cli_adapter import CLIAdapter
from app.interfaces.telegram_adapter import TelegramAdapter


def _engine(user_manager=None) -> RepdixEngine:
    return RepdixEngine(
        db_manager=None, llm_client=None, cache_manager=None,
        user_manager=user_manager,
    )


# ------------------------------------------------------------------
# Telegram: приветствие /start
# ------------------------------------------------------------------

def _make_tg_message() -> MagicMock:
    msg = MagicMock()
    msg.from_user.id = 123
    msg.from_user.full_name = "Иван"
    msg.from_user.username = "ivan"
    msg.answer = AsyncMock()
    return msg


def _make_tg_adapter(user_manager: MagicMock) -> TelegramAdapter:
    adapter = TelegramAdapter.__new__(TelegramAdapter)
    adapter.bot = AsyncMock()
    adapter.user_manager = user_manager
    return adapter


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("is_admin", "is_active", "existing", "expected"),
    [
        (True, False, None, "Администратор"),
        (False, True, None, "С возвращением"),
        (False, False, {"user_id": "123"}, "на рассмотрении"),
        (False, False, None, "Привет! Я AI-аналитик"),
    ],
)
async def test_telegram_start_shows_version(
    is_admin, is_active, existing, expected,
) -> None:
    um = MagicMock()
    um.is_admin.return_value = is_admin
    um.is_user_active.return_value = is_active
    um.get_user.return_value = existing
    um.update_user_profile.return_value = None
    adapter = _make_tg_adapter(um)
    message = _make_tg_message()
    state = MagicMock()
    state.clear = AsyncMock()
    state.set_state = AsyncMock()

    await adapter.handle_start_or_unknown(message, state)

    text = message.answer.await_args.args[0]
    assert expected in text
    assert f"Версия: {APP_VERSION}" in text


# ------------------------------------------------------------------
# CLI: стартовый баннер
# ------------------------------------------------------------------

def test_cli_banner_shows_version(monkeypatch, capsys) -> None:
    adapter = CLIAdapter(_engine())
    monkeypatch.setattr(adapter, "_check_cli_role", lambda: None)
    monkeypatch.setattr("builtins.input", lambda _prompt: (_ for _ in ()).throw(EOFError()))

    asyncio.run(adapter.start())

    out = capsys.readouterr().out
    assert f"Версия: {APP_VERSION}" in out


# ------------------------------------------------------------------
# Engine: /settings и /help
# ------------------------------------------------------------------

def _um_admin() -> MagicMock:
    um = MagicMock()
    um.is_admin.return_value = True
    um.is_env_admin.return_value = True
    um.is_user_active.return_value = True
    um.get_user_roles.return_value = ["admin"]
    return um


def test_settings_shows_version() -> None:
    engine = _engine(_um_admin())
    resp = asyncio.run(engine.process_message(ChatMessage(
        user_id="123", chat_id="123", text="/settings",
    )))
    assert f"Версия: {APP_VERSION}" in resp.text


def test_help_shows_version() -> None:
    engine = _engine(_um_admin())
    resp = asyncio.run(engine.process_message(ChatMessage(
        user_id="123", chat_id="123", text="/help",
    )))
    assert f"Версия: {APP_VERSION}" in resp.text


# ------------------------------------------------------------------
# Аудит и телеметрия
# ------------------------------------------------------------------

def test_audit_and_telemetry_records_include_version(caplog) -> None:
    engine = _engine()
    engine.telemetry = MagicMock()
    state = engine.sessions.get("123")
    msg = ChatMessage(user_id="123", chat_id="123", text="вопрос")

    with caplog.at_level(logging.INFO, logger="audit"):
        engine._log_audit(state, msg, "вопрос", "ответ")
        engine._log_turn_summary(state, "123", "123", "вопрос", "ответ")
        engine._log_sql_audit("SELECT 1", 0.1, "success")
        engine._log_star_expansion("SELECT * FROM t", "SELECT a FROM t")

    record = engine.telemetry.log_turn.call_args[0][0]
    assert record["app_version"] == APP_VERSION

    audit_entries = []
    for item in caplog.records:
        if item.name != "audit":
            continue
        import json
        audit_entries.append(json.loads(item.getMessage()))
    assert len(audit_entries) == 4
    for entry in audit_entries:
        assert entry["app_version"] == APP_VERSION


def test_main_startup_banner_uses_app_version(caplog) -> None:
    with caplog.at_level(logging.INFO, logger="app.main"):
        main_module._log_startup_banner()
    assert f"version={APP_VERSION}" in caplog.text


def test_main_shutdown_banner_uses_app_version(caplog) -> None:
    engine = MagicMock()
    engine.sessions.stop_cleanup_task = AsyncMock()
    engine.db_manager.close = AsyncMock()
    engine.llm_client = None
    engine.cache_manager = None
    engine.telemetry.close = AsyncMock()

    with caplog.at_level(logging.INFO, logger="app.main"):
        asyncio.run(main_module._shutdown(engine, None))
    assert f"REPDIX STOP | version={APP_VERSION}" in caplog.text


# ------------------------------------------------------------------
# Миграция V002
# ------------------------------------------------------------------

def test_v002_app_version_migration_structure() -> None:
    from pathlib import Path

    sql = Path("migrations/V002__app_version_columns.sql").read_text(
        encoding="utf-8",
    )
    tables = []
    for line in sql.splitlines():
        stripped = line.strip()
        if stripped.startswith("ALTER TABLE "):
            tables.append(stripped.split()[2])
    assert tables == ["turns", "turn_feedback", "faq_actions", "sql_errors"]
    assert sql.count("ADD COLUMN app_version VARCHAR(32) NULL") == 4
    assert "NULL — история" in sql
