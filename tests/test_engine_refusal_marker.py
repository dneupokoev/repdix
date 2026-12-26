# tests/test_engine_refusal_marker.py
from __future__ import annotations

dv_file_version = '261224.01'
"""Регрессия: замена длинного отказа LLM в итоговом ответе (app/core/engine.py).

Ветка финальной проверки в RepdixEngine.process_message: если итоговый текст
— отказ («доступ запрещен»/«доступ запрещён», «извините», «к сожалению»)
длиннее 150 символов, он заменяется коротким «⛔ Нет доступа к данным.».
Раньше искался только вариант «запрещен» без ё — распространённое написание
«доступ запрещён» через проверку не проходило и длинный отказ уходил
пользователю как есть.
"""

from unittest.mock import AsyncMock, MagicMock

import pytest

from app.core.engine import RepdixEngine
from app.interfaces.base import ChatMessage


def _make_engine() -> RepdixEngine:
    """Движок с активным пользователем (роль analyst) и пустой мок-БД."""
    um = MagicMock()
    um.is_admin.return_value = False
    um.is_user_active.return_value = True
    um.get_user_roles.return_value = ["analyst"]
    engine = RepdixEngine(
        db_manager=None, llm_client=None, cache_manager=None,
        user_manager=um,
    )
    engine.db_manager = MagicMock()
    engine.db_manager.get_schemas = AsyncMock(return_value=[])
    engine.db_manager.get_table_list = AsyncMock(return_value=[])
    engine.db_manager.get_db_config = MagicMock(return_value={})
    engine.db_manager.get_db_type = MagicMock(return_value="mysql")
    return engine


def _msg(text: str) -> ChatMessage:
    """Входящее сообщение от пользователя."""
    return ChatMessage(user_id="123", chat_id="123", text=text)


class _RefusalLLM:
    """FakeLLM с заготовленным итоговым ответом (без tool_calls)."""

    def __init__(self, content: str) -> None:
        self.content = content

    def get_context_length(self, model_name):
        return 32768

    async def chat(self, messages, **kw):
        return {
            "choices": [{
                "message": {"content": self.content, "tool_calls": None},
            }],
        }


def _long_refusal(marker: str) -> str:
    """Отказ длиннее 150 символов с указанным маркером в начале."""
    return f"{marker}. " + "подробности запроса недоступны. " * 8


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "marker",
    ["доступ запрещён", "доступ запрещен", "Извините", "К сожалению"],
)
async def test_long_refusal_replaced(marker):
    """Длинный отказ с любым маркером заменяется коротким сообщением."""
    engine = _make_engine()
    engine.llm_client = _RefusalLLM(_long_refusal(marker))
    state = engine.sessions.get("123")
    state.current_db = "db"

    response = await engine.process_message(_msg("покажи выручку"))

    assert response.text == "⛔ Нет доступа к данным."


@pytest.mark.asyncio
async def test_short_refusal_not_replaced():
    """Короткий отказ (<= 150 символов) не заменяется — текст модели цел."""
    text = "Извините, доступ запрещён."
    engine = _make_engine()
    engine.llm_client = _RefusalLLM(text)
    state = engine.sessions.get("123")
    state.current_db = "db"

    response = await engine.process_message(_msg("покажи выручку"))

    assert response.text == text
