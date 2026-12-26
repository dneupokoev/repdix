"""Тесты контекста и сжатия.

Покрытие:
- единая оценка токенов (_estimate_tokens) для гейта 60/80% и /tokens;
- auto-compact: резюме живёт только в state.summary, без system-сообщения
  в истории и без двойной инъекции в промпт;
- повторное сжатие обновляет прежнее резюме, а не сжимает его заново;
- /compact: успех (история пуста, резюме в state) и ошибка (история цела);
- MAX_HISTORY из env с fallback и минимумом;
- поправка на изображение в оценке гейта;
- устаревшие system-сообщения в истории не отправляются в промпт;
- инструкции в tool-сообщениях (README 3.2): ошибка валидатора, ошибка
  выполнения, таймаут.
"""

from __future__ import annotations

dv_file_version = '261207.02'

import json
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.core.engine import RepdixEngine
from app.interfaces.base import ChatMessage


def _make_engine() -> RepdixEngine:
    """Движок с MagicMock user_manager (пользователь активен, роль analyst)."""
    um = MagicMock()
    um.is_admin.return_value = False
    um.is_user_active.return_value = True
    um.get_user_roles.return_value = ["analyst"]
    engine = RepdixEngine(
        db_manager=None, llm_client=None, cache_manager=None,
        user_manager=um,
    )
    return engine


def _mock_db(engine: RepdixEngine) -> None:
    """Подключает мок db_manager: БД есть, схемы/таблицы пустые."""
    engine.db_manager = MagicMock()
    engine.db_manager.get_schemas = AsyncMock(return_value=[])
    engine.db_manager.get_table_list = AsyncMock(return_value=[])
    engine.db_manager.get_db_config = MagicMock(return_value={})
    engine.db_manager.get_db_type = MagicMock(return_value="mysql")


def _msg(text: str, image_base64: str | None = None) -> ChatMessage:
    """Входящее сообщение от пользователя."""
    return ChatMessage(
        user_id="123", chat_id="123", text=text, image_base64=image_base64,
    )


def _tool_call(name: str, args: dict) -> dict:
    """tool_call в формате OpenAI для подмены в ответе FakeLLM."""
    return {
        "id": "call_1",
        "type": "function",
        "function": {"name": name, "arguments": json.dumps(args)},
    }


def _llm_with_script(script: list[dict]):
    """FakeLLM с заготовленными ответами и сбором всех вызовов.

    Args:
        script: список message-словарей (content/tool_calls) по порядку
            вызовов; последний используется для всех оставшихся вызовов.

    Returns:
        Кортеж (llm, calls): calls — список сообщений, отправленных модели.
    """
    calls: list[list[dict]] = []

    class FakeLLM:
        def get_context_length(self, model_name):
            return 32768

        async def chat(self, messages, **kw):
            calls.append(messages)
            choice = script[min(len(calls) - 1, len(script) - 1)]
            return {"choices": [{"message": choice}]}

    return FakeLLM(), calls


# ------------------------------------------------------------------
# Единая оценка токенов
# ------------------------------------------------------------------

def test_estimate_tokens_single_source():
    """_estimate_tokens — единая оценка: chars // _CHARS_PER_TOKEN."""
    assert RepdixEngine._estimate_tokens(30) == 10
    assert RepdixEngine._estimate_tokens(RepdixEngine._CHARS_PER_TOKEN - 1) == 0
    assert RepdixEngine._estimate_tokens(-5) == 0


@pytest.mark.asyncio
async def test_tokens_command_uses_same_estimate():
    """/tokens считает историю той же оценкой, что и гейт (без //4)."""
    engine = _make_engine()
    _mock_db(engine)
    llm, _ = _llm_with_script([{"content": "ok", "tool_calls": None}])
    engine.llm_client = llm

    state = engine.sessions.get("123")
    state.current_db = "db"
    state.history = [
        {"role": "user", "content": "а" * 100},
        {"role": "assistant", "content": "б" * 200},
    ]
    expected = engine._estimate_tokens(
        sum(len(str(m)) for m in state.history)
    )

    resp = await engine.process_message(_msg("/tokens"))

    assert f"~{expected} токенов" in resp.text
    # Промпт ещё не собирался — строка «Последний запрос» отсутствует.
    assert "Последний запрос" not in resp.text


# ------------------------------------------------------------------
# Auto-compact и резюме
# ------------------------------------------------------------------

@pytest.mark.asyncio
async def test_auto_compact_single_summary_injection(monkeypatch):
    """После auto-compact резюме только в state.summary: без system-сообщения
    в истории и ровно одна инъекция в промпт."""
    monkeypatch.setattr(
        "app.core.engine._build_base_prompt", lambda *a, **kw: "С" * 300,
    )
    engine = _make_engine()
    _mock_db(engine)

    calls: list[list[dict]] = []

    class FakeLLM:
        def get_context_length(self, model_name):
            return 600

        async def chat(self, messages, **kw):
            calls.append(messages)
            first = messages[0].get("content", "")
            if "Сожми" in first or "Обнови" in first:
                return {"choices": [{"message": {
                    "content": "NEW_SUMMARY", "tool_calls": None,
                }}]}
            return {"choices": [{"message": {"content": "ok", "tool_calls": None}}]}

    engine.llm_client = FakeLLM()
    state = engine.sessions.get("123")
    state.current_db = "db"
    state.history = [
        {"role": "user", "content": "в" * 200},
        {"role": "assistant", "content": "о" * 200},
        {"role": "user", "content": "в" * 200},
        {"role": "assistant", "content": "о" * 200},
    ]

    resp = await engine.process_message(_msg("продолжим"))

    assert resp.text == "ok"
    assert state.summary == "NEW_SUMMARY"
    # Резюме не кладётся в историю system-сообщением.
    assert all(m.get("role") != "system" for m in state.history)
    # Первый вызов — сжатие без прежнего резюме.
    assert "Сожми" in calls[0][0]["content"]
    # В промпте основного запроса резюме ровно одно.
    main_call = calls[-1]
    serialized = json.dumps(main_call, ensure_ascii=False)
    assert serialized.count("NEW_SUMMARY") == 1
    assert "Резюме предыдущего диалога: NEW_SUMMARY" in main_call[0]["content"]


@pytest.mark.asyncio
async def test_compact_history_merges_previous_summary():
    """Повторное сжатие обновляет прежнее резюме, а не сжимает его заново:
    прежнее резюме попадает в промпт модели отдельным блоком."""
    engine = _make_engine()

    captured: list[list[dict]] = []

    class FakeLLM:
        async def chat(self, messages, **kw):
            captured.append(messages)
            return {"choices": [{"message": {"content": "SUM", "tool_calls": None}}]}

    engine.llm_client = FakeLLM()
    state = engine.sessions.get("123")
    state.summary = "Пользователь смотрел продажи за сентябрь."

    result = await engine._compact_history(
        state, "model",
        [{"role": "user", "content": "новые сообщения"}],
    )

    assert result == "SUM"
    system_prompt = captured[0][0]["content"]
    assert "Прежнее резюме диалога" in system_prompt
    assert "продажи за сентябрь" in system_prompt
    assert "Обнови" in system_prompt


@pytest.mark.asyncio
async def test_compact_command_clears_history_and_sets_summary():
    """/compact: вся история уходит в резюме, история пуста, резюме в state."""
    engine = _make_engine()
    _mock_db(engine)
    llm, _ = _llm_with_script([{"content": "РЕЗЮМЕ", "tool_calls": None}])
    engine.llm_client = llm

    state = engine.sessions.get("123")
    state.current_db = "db"
    state.history = [
        {"role": "user", "content": "а" * 50},
        {"role": "assistant", "content": "б" * 50},
        {"role": "user", "content": "в" * 50},
        {"role": "assistant", "content": "г" * 50},
    ]

    resp = await engine.process_message(_msg("/compact"))

    assert "История сжата" in resp.text
    assert state.summary == "РЕЗЮМЕ"
    assert state.history == []
    assert "РЕЗЮМЕ" in resp.text


@pytest.mark.asyncio
async def test_compact_command_failure_keeps_history():
    """Ошибка LLM при /compact: история не теряется (README 5.4)."""
    engine = _make_engine()
    _mock_db(engine)

    class BrokenLLM:
        def get_context_length(self, model_name):
            return 32768

        async def chat(self, messages, **kw):
            raise RuntimeError("llm down")

    engine.llm_client = BrokenLLM()
    state = engine.sessions.get("123")
    state.current_db = "db"
    state.history = [
        {"role": "user", "content": "а" * 50},
        {"role": "assistant", "content": "б" * 50},
        {"role": "user", "content": "в" * 50},
        {"role": "assistant", "content": "г" * 50},
    ]
    history_before = list(state.history)

    resp = await engine.process_message(_msg("/compact"))

    assert "Не удалось сжать историю" in resp.text
    assert state.history == history_before
    assert state.summary == ""


@pytest.mark.asyncio
async def test_legacy_system_messages_not_sent():
    """Устаревшее system-сообщение в истории не отправляется в промпт."""
    engine = _make_engine()
    _mock_db(engine)
    llm, calls = _llm_with_script([{"content": "ok", "tool_calls": None}])
    engine.llm_client = llm

    state = engine.sessions.get("123")
    state.current_db = "db"
    state.history = [
        {"role": "system", "content": "РЕЗЮМЕ-ЛЕГАСИ"},
        {"role": "user", "content": "вопрос"},
        {"role": "assistant", "content": "ответ"},
    ]

    await engine.process_message(_msg("ещё"))

    serialized = json.dumps(calls[-1], ensure_ascii=False)
    assert "РЕЗЮМЕ-ЛЕГАСИ" not in serialized
    assert "вопрос" in serialized


# ------------------------------------------------------------------
# MAX_HISTORY и оценка изображения
# ------------------------------------------------------------------

@pytest.mark.parametrize(
    ("env_value", "expected"),
    [("3", 3), ("abc", 10), (None, 10), ("0", 2), ("1", 2)],
)
def test_max_history_from_env(monkeypatch, env_value, expected):
    """MAX_HISTORY читается из env с fallback 10 и минимумом 2."""
    if env_value is None:
        monkeypatch.delenv("MAX_HISTORY", raising=False)
    else:
        monkeypatch.setenv("MAX_HISTORY", env_value)
    engine = _make_engine()
    assert engine.max_history == expected


@pytest.mark.asyncio
async def test_image_addendum_affects_overflow_gate(monkeypatch):
    """Изображение добавляет _IMAGE_TOKENS_ESTIMATE к оценке гейта:
    при одной и той же истории фото приводит к переполнению, текст — нет."""
    monkeypatch.setattr(
        "app.core.engine._build_base_prompt", lambda *a, **kw: "С" * 300,
    )

    async def _run(with_image: bool, context_length: int) -> str:
        engine = _make_engine()
        _mock_db(engine)

        class FakeLLM:
            def get_context_length(self, model_name):
                return context_length

            async def chat(self, messages, **kw):
                return {"choices": [{"message": {"content": "ok", "tool_calls": None}}]}

        engine.llm_client = FakeLLM()
        state = engine.sessions.get("123")
        state.current_db = "db"
        msg = _msg(
            "" if with_image else "привет",
            image_base64="i" * 100 if with_image else None,
        )
        resp = await engine.process_message(msg)
        return resp.text

    # Без фото система (~300 символов + дата) далёка от 80% от 5000 → "ok".
    assert await _run(False, 5000) == "ok"
    # С фото +1200 токенов → 80% от 1000 превышены, истории <= 2 → отказ.
    assert "Контекст переполнен" in await _run(True, 1000)


# ------------------------------------------------------------------
# Инструкции в tool-сообщениях (README 3.2)
# ------------------------------------------------------------------

@pytest.mark.asyncio
async def test_validator_denial_tool_message_has_fix_instruction():
    """Отказ validate_sql: tool-сообщение содержит «Исправь SQL и повтори»."""
    engine = _make_engine()
    _mock_db(engine)
    llm, calls = _llm_with_script([
        {"content": "", "tool_calls": [_tool_call("execute_sql", {"sql": "DROP TABLE users"})]},
        {"content": "Понятно", "tool_calls": None},
    ])
    engine.llm_client = llm
    state = engine.sessions.get("123")
    state.current_db = "db"

    resp = await engine.process_message(_msg("удали таблицу"))

    assert resp.text == "Понятно"
    tool_msgs = [m for m in calls[-1] if m.get("role") == "tool"]
    assert tool_msgs
    assert "Исправь SQL и повтори" in tool_msgs[0]["content"]


@pytest.mark.asyncio
async def test_execution_error_tool_message_has_fix_instruction():
    """Ошибка выполнения SQL: tool-сообщение содержит инструкцию исправить SQL."""
    engine = _make_engine()
    _mock_db(engine)
    # RBAC требует таблицу; для проверки tool-сообщения об ошибке
    # выполнения пропускаем RBAC-проверку.
    engine.rbac.validate_sql = MagicMock(return_value=(True, ""))
    engine.db_manager.execute_query = AsyncMock(
        side_effect=Exception("Unknown column 'foo' in 'field list'"),
    )
    llm, calls = _llm_with_script([
        {"content": "", "tool_calls": [_tool_call("execute_sql", {"sql": "SELECT 1"})]},
        {"content": "Готово", "tool_calls": None},
    ])
    engine.llm_client = llm
    state = engine.sessions.get("123")
    state.current_db = "db"

    resp = await engine.process_message(_msg("посчитай"))

    assert resp.text == "Готово"
    tool_msgs = [m for m in calls[-1] if m.get("role") == "tool"]
    assert tool_msgs
    assert "Прочитай текст ошибки и исправь SQL" in tool_msgs[0]["content"]
    assert "Unknown column 'foo'" in tool_msgs[0]["content"]


@pytest.mark.asyncio
async def test_timeout_tool_message_has_simplify_advice():
    """Таймаут SQL: tool-сообщение содержит совет «упрости запрос» (README 3.2)."""
    engine = _make_engine()
    _mock_db(engine)
    engine.rbac.validate_sql = MagicMock(return_value=(True, ""))
    engine.db_manager.execute_query = AsyncMock(
        side_effect=Exception("Connection aborted due to timeout"),
    )
    llm, calls = _llm_with_script([
        {"content": "", "tool_calls": [_tool_call("execute_sql", {"sql": "SELECT 1"})]},
        {"content": "Готово", "tool_calls": None},
    ])
    engine.llm_client = llm
    state = engine.sessions.get("123")
    state.current_db = "db"

    resp = await engine.process_message(_msg("посчитай"))

    assert resp.text == "Готово"
    tool_msgs = [m for m in calls[-1] if m.get("role") == "tool"]
    assert tool_msgs
    assert "был прерван" in tool_msgs[0]["content"]
    assert "Упрости запрос (меньше JOIN, уже WHERE)" in tool_msgs[0]["content"]
