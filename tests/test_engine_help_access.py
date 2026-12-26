# tests/test_engine_help_access.py
"""Проверка фильтрации /help по правам доступа (engine).

Покрытие (живые БД и сеть не используются):
- _filter_help_by_access: строки ограниченных команд скрыты у пользователя
  без прав, публичные команды видны всем, passthrough при отсутствии
  user_manager; источник истины прав — карта COMMAND_ACCESS
  (app/core/user_manager.py), маркеры в help.md не используются;
- интеграция process_message("/help"): обычный пользователь не видит
  ограниченные команды, админ видит все, sql_executor — /sql без /faq.
"""

from __future__ import annotations

dv_file_version = '261223.04'

import asyncio
from unittest.mock import MagicMock

import pytest

from app.core.engine import RepdixEngine
from app.interfaces.base import ChatMessage


def run(coro):
    """Синхронный запуск корутины (как в остальных тестах проекта)."""
    return asyncio.run(coro)


def _make_engine(user_manager) -> RepdixEngine:
    return RepdixEngine(
        db_manager=None, llm_client=None, cache_manager=None,
        user_manager=user_manager,
    )


def _msg(text: str) -> ChatMessage:
    return ChatMessage(user_id="123", chat_id="123", text=text)


def _um(
    admin: bool = False,
    env_admin: bool = False,
    roles: list[str] | None = None,
) -> MagicMock:
    """MagicMock UserManager с заданными правами."""
    um = MagicMock()
    um.is_admin.return_value = admin
    um.is_env_admin.return_value = env_admin
    um.get_user_roles.return_value = roles or []
    um.is_user_active.return_value = True
    return um


SAMPLE = """# Справка

- `/start` — начать.
- `/faq` — отчёт.
  Подкоманды: `/faq list`.
- `/sql` — вручную.
- `/users` — панель.
- `/errors` — ошибки.
"""


class TestFilterHelpByAccess:
    """Юнит-тесты _filter_help_by_access (фильтрация по карте COMMAND_ACCESS)."""

    def test_regular_user_sees_only_public_commands(self) -> None:
        engine = _make_engine(_um())
        out = engine._filter_help_by_access(SAMPLE, "123")
        assert "/start" in out
        for cmd in ("/faq", "/sql", "/users", "/errors"):
            assert cmd not in out

    def test_admin_sees_everything(self) -> None:
        engine = _make_engine(_um(admin=True, env_admin=True))
        out = engine._filter_help_by_access(SAMPLE, "123")
        for cmd in ("/faq", "/sql", "/users", "/errors"):
            assert cmd in out
        assert "Подкоманды" in out

    def test_sql_executor_sees_sql_but_not_admin_commands(self) -> None:
        engine = _make_engine(_um(roles=["sql_executor"]))
        out = engine._filter_help_by_access(SAMPLE, "123")
        assert "/sql" in out
        for cmd in ("/faq", "/users", "/errors"):
            assert cmd not in out

    def test_admin_sees_sql_regardless_of_role(self) -> None:
        engine = _make_engine(_um(admin=True))
        out = engine._filter_help_by_access(SAMPLE, "123")
        assert "/sql" in out
        assert "/faq" in out

    def test_env_admin_sees_users_command(self) -> None:
        # Роль admin НЕ даёт /users — только env-админ (ADMIN_USERS).
        engine = _make_engine(_um(admin=True, env_admin=True))
        out = engine._filter_help_by_access(SAMPLE, "123")
        assert "/users" in out

        engine_role_admin = _make_engine(_um(admin=True))
        out_role_admin = engine_role_admin._filter_help_by_access(SAMPLE, "123")
        assert "/users" not in out_role_admin

    def test_no_user_manager_passthrough(self) -> None:
        engine = _make_engine(None)
        assert engine._filter_help_by_access(SAMPLE, "123") == SAMPLE

    def test_trailing_newline_preserved(self) -> None:
        engine = _make_engine(_um())
        out = engine._filter_help_by_access(SAMPLE + "\n", "123")
        assert out.endswith("\n")

    def test_line_without_restricted_commands_untouched(self) -> None:
        # Строки, не упоминающие ограниченных команд, проходят как есть.
        engine = _make_engine(_um())
        text = "Произвольный текст без команд.\n- `/start` — начать.\n"
        assert engine._filter_help_by_access(text, "123") == text

    def test_multiple_overlapping_roles(self) -> None:
        # Много ролей не мешают друг другу: каждая строка проверяется
        # независимо по карте (OR-семантика ключей доступа).
        engine = _make_engine(_um(roles=["analyst", "sql_executor", "viewer"]))
        out = engine._filter_help_by_access(SAMPLE, "123")
        assert "/sql" in out  # даёт роль sql_executor
        for cmd in ("/faq", "/users", "/errors"):
            assert cmd not in out  # нет ключей admin/env-admin


class TestHelpCommandIntegration:
    """Интеграция: process_message("/help") читает реальный config/help.md."""

    def test_regular_user_help_hides_restricted(self) -> None:
        engine = _make_engine(_um())
        text = run(engine.process_message(_msg("/help"))).text
        for cmd in ("/faq", "/users", "/feedback", "/errors", "/sql"):
            assert cmd not in text
        # Публичные команды остаются.
        for cmd in ("/start", "/help", "/history", "/remember", "/settings"):
            assert cmd in text

    def test_admin_help_has_all_commands(self) -> None:
        engine = _make_engine(_um(admin=True, env_admin=True))
        text = run(engine.process_message(_msg("/help"))).text
        for cmd in ("/faq", "/users", "/feedback", "/errors", "/sql"):
            assert cmd in text
        # Маркеры в help.md не используются — в выдаче их нет.
        for marker in ("[admin]", "[sql_executor]", "[env-admin]"):
            assert marker not in text

    def test_sql_executor_help_has_sql_without_faq(self) -> None:
        engine = _make_engine(_um(roles=["sql_executor"]))
        text = run(engine.process_message(_msg("/help"))).text
        assert "/sql" in text
        assert "/faq" not in text

    def test_filter_works_on_any_help_text(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Фильтрация не зависит от оформления help.md: любой текст
        с упоминаниями ограниченных команд фильтруется по карте."""
        monkeypatch.setattr(
            RepdixEngine, "_read_help_file",
            staticmethod(lambda: SAMPLE),
        )
        engine = _make_engine(_um())
        text = run(engine.process_message(_msg("/help"))).text
        for cmd in ("/faq", "/users", "/errors", "/sql", "Подкоманды"):
            assert cmd not in text
        assert "/start" in text
