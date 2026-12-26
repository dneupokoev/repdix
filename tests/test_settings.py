# tests/test_settings.py
from __future__ import annotations

dv_file_version = '261225.01'
"""Тесты настроек проекта (app/core/settings.py: PROMPTS/ENGINE/FAQ).

Покрытие (живые БД и сеть не используются):
- чтение значений и fallback при отсутствующем ключе/секции;
- некорректные значения (мусор вместо числа/списка/словаря) → default
  + WARNING;
- prompt(): текст промпта, KeyError при отсутствии или пустом значении;
- все ключи промптов, которые читает код (engine.py/faq_store.py),
  присутствуют в PROMPTS и непусты (защита от опечаток и удаления ключа);
- плейсхолдеры шаблонов на месте ({schemas}/{default_schema}/{date}/
  {table}/{prev_summary});
- реальные константы settings.py согласованы с fallback-значениями
  app/core/engine.py и app/core/faq_store.py (иначе правка настроек
  молча меняла бы поведение);
- синглтон get_settings();
- единая версия приложения APP_VERSION (формат YYMMDD.NN).
"""

import logging
import re
from pathlib import Path

import pytest

from app.core import engine as engine_module
from app.core import faq_store
from app.core import settings as settings_module
from app.core.settings import Settings, get_settings


class TestGetters:
    """Чтение значений и fallback-значения."""

    def test_values_and_defaults(self) -> None:
        s = Settings()
        assert s.get("engine", "chars_per_token") == settings_module.ENGINE[
            "chars_per_token"]
        assert s.get("engine", "missing") is None
        assert s.get("nope", "chars_per_token", "default") == "default"
        assert s.get_int("engine", "missing", 3) == 3
        assert s.get_int("faq", "min_similarity", 0.5) == 0.5
        assert s.get_list("engine", "missing", ["x"]) == ["x"]
        assert s.get_dict("engine", "missing", {"a": 1}) == {"a": 1}

    def test_invalid_values_use_defaults(
        self, monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        monkeypatch.setitem(
            settings_module.ENGINE, "turn_meta_limit", "много",
        )
        monkeypatch.setitem(
            settings_module.ENGINE, "auto_compact_ratio", [0.6],
        )
        monkeypatch.setitem(
            settings_module.ENGINE, "time_markers", "не список",
        )
        monkeypatch.setitem(
            settings_module.ENGINE, "table_keyword_hints", [1, 2],
        )
        s = Settings()
        with caplog.at_level(logging.WARNING, logger="app.core.settings"):
            assert s.get_int("engine", "turn_meta_limit", 500) == 500
            assert s.get_float("engine", "auto_compact_ratio", 0.6) == 0.6
            assert s.get_list("engine", "time_markers", ["x"]) == ["x"]
            assert s.get_dict(
                "engine", "table_keyword_hints", {"a": ["b"]},
            ) == {"a": ["b"]}
        assert len(caplog.records) == 4

    def test_numeric_strings_are_accepted(self) -> None:
        # Значения могут прийти строкой (правилка константы вручную) —
        # get_int/get_float терпят «123»/«0.5».
        s = Settings()
        assert s.get_int("engine", "chars_per_token", 3) == 3
        assert s.get_float("faq", "min_similarity", 0.5) == 0.5


class TestPromptAccess:
    """prompt(): fail-fast контракт."""

    def test_prompt_returns_text(self) -> None:
        s = Settings()
        assert s.prompt("summary_prefix") == "Резюме предыдущего диалога:"

    def test_prompt_missing_key_raises(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.delitem(settings_module.PROMPTS, "summary_prefix")
        s = Settings()
        with pytest.raises(KeyError):
            s.prompt("summary_prefix")

    @pytest.mark.parametrize("value", ["", "   ", "\n"])
    def test_prompt_empty_raises(
        self, monkeypatch: pytest.MonkeyPatch, value: str,
    ) -> None:
        monkeypatch.setitem(settings_module.PROMPTS, "image_hint", value)
        s = Settings()
        with pytest.raises(KeyError):
            s.prompt("image_hint")


class TestRealSettingsConsistency:
    """Константы settings.py согласованы с fallback-значениями кода."""

    def test_all_prompt_keys_used_by_code_exist(self) -> None:
        """Каждый prompt(...) из engine.py/faq_store.py есть в PROMPTS."""
        pattern = re.compile(r"\.prompt\(\s*[\"']([A-Za-z0-9_]+)[\"']")
        used: set[str] = set()
        for module in (engine_module, faq_store):
            source = Path(module.__file__).read_text(encoding="utf-8")
            used.update(pattern.findall(source))
        assert used, "не найдено ни одного вызова .prompt() — проверь тест"
        s = Settings()
        for key in used:
            assert isinstance(s.prompt(key), str), f"PROMPTS[{key!r}] отсутствует"

    def test_prompt_placeholders_present(self) -> None:
        s = Settings()
        schemas = s.prompt("base_prompt_schemas")
        assert "{schemas}" in schemas
        assert "{default_schema}" in schemas
        assert "{date}" in s.prompt("today_hint")
        assert "{table}" in s.prompt("time_topic_hint")
        assert "{prev_summary}" in s.prompt("compact_update")

    def test_engine_values_match_code_fallbacks(self) -> None:
        s = Settings()
        assert (
            s.get_int("engine", "chars_per_token",
                      engine_module.RepdixEngine._CHARS_PER_TOKEN)
            == engine_module.RepdixEngine._CHARS_PER_TOKEN
        )
        assert (
            s.get_int("engine", "image_tokens_estimate",
                      engine_module.RepdixEngine._IMAGE_TOKENS_ESTIMATE)
            == engine_module.RepdixEngine._IMAGE_TOKENS_ESTIMATE
        )
        assert (
            s.get_int("engine", "schema_history_messages",
                      engine_module.RepdixEngine._SCHEMA_HISTORY_MESSAGES)
            == engine_module.RepdixEngine._SCHEMA_HISTORY_MESSAGES
        )
        assert (
            s.get_int("engine", "turn_meta_limit",
                      engine_module._TURN_META_LIMIT)
            == engine_module._TURN_META_LIMIT
        )
        assert (
            s.get_int("engine", "question_preview_limit",
                      engine_module._QUESTION_PREVIEW_LIMIT)
            == engine_module._QUESTION_PREVIEW_LIMIT
        )
        assert (
            s.get_float("engine", "faq_cache_ttl_sec",
                        engine_module._FAQ_CACHE_TTL)
            == engine_module._FAQ_CACHE_TTL
        )
        assert (
            s.get_int("engine", "faq_inject_limit",
                      engine_module._FAQ_INJECT_LIMIT)
            == engine_module._FAQ_INJECT_LIMIT
        )
        assert s.get_int("engine", "last_sqls_recent", 3) == 3
        assert s.get_float("engine", "auto_compact_ratio", 0.6) == 0.6
        assert s.get_float("engine", "overflow_ratio", 0.8) == 0.8
        assert s.get_int("engine", "compact_summary_limit", 1000) == 1000
        assert (
            s.get_list("engine", "time_markers", engine_module.TIME_MARKERS)
            == engine_module.TIME_MARKERS
        )
        assert (
            s.get_list("engine", "structure_markers",
                       engine_module.STRUCTURE_MARKERS)
            == engine_module.STRUCTURE_MARKERS
        )
        assert set(
            s.get_list("engine", "table_token_stopwords",
                       list(engine_module._TABLE_TOKEN_STOPWORDS)),
        ) == set(engine_module._TABLE_TOKEN_STOPWORDS)
        assert s.get_dict(
            "engine", "table_keyword_hints",
            {k: list(v) for k, v in
             engine_module.RepdixEngine._TABLE_KEYWORD_HINTS.items()},
        ) == {k: list(v) for k, v in
              engine_module.RepdixEngine._TABLE_KEYWORD_HINTS.items()}

    def test_faq_threshold_matches_code_fallback(self) -> None:
        s = Settings()
        assert (
            s.get_float("faq", "min_similarity", faq_store._MIN_SIMILARITY)
            == faq_store._MIN_SIMILARITY
        )


class TestSingleton:
    """get_settings() — синглтон процесса."""

    def test_same_instance(self) -> None:
        assert get_settings() is get_settings()
        assert isinstance(get_settings(), Settings)


class TestBasePromptIntegration:
    """Сборка системного промпта из настроек (боевой путь)."""

    def test_build_base_prompt_substitutes_schemas(self) -> None:
        prompt = engine_module._build_base_prompt(
            "mysql", ["db_one", "db_two"], "db_one",
        )
        assert "MySQL" in prompt
        assert "Доступные схемы: db_one, db_two" in prompt
        assert "Схема по умолчанию: db_one" in prompt
        # Плейсхолдеры должны быть подставлены, а не остаться в тексте.
        assert "{schemas}" not in prompt
        assert "{default_schema}" not in prompt

    def test_build_base_prompt_rejects_non_mysql(self) -> None:
        with pytest.raises(ValueError):
            engine_module._build_base_prompt("postgres")


class TestAppVersion:
    """Единая версия приложения APP_VERSION."""

    def test_app_version_format(self) -> None:
        """APP_VERSION в формате YYMMDD.NN (как dv_file_version)."""
        assert re.fullmatch(r"\d{6}\.\d{2}", settings_module.APP_VERSION)

    def test_app_version_importable(self) -> None:
        from app.core.settings import APP_VERSION
        assert APP_VERSION == settings_module.APP_VERSION
