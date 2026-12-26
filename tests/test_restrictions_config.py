# tests/test_restrictions_config.py
dv_file_version = '261224.01'
"""Тесты для app.core.restrictions_config (загрузчик config/restrictions.yaml)."""

import app.core.restrictions_config as rc
from app.core.restrictions_config import (
    RestrictionsConfig,
    load_restrictions,
)


def _write_yaml(tmp_path, text: str) -> str:
    """Записать YAML в tmp-файл и вернуть путь."""
    path = tmp_path / "restrictions.yaml"
    path.write_text(text, encoding="utf-8")
    return str(path)


def test_missing_file_returns_empty_config(tmp_path) -> None:
    """Файла нет — пустой конфиг (штатный сценарий, без исключения)."""
    config = load_restrictions(str(tmp_path / "nope.yaml"))

    assert isinstance(config, RestrictionsConfig)
    assert config.is_empty
    assert config.field_names() == []
    assert config.exclude_tables == frozenset()


def test_parses_fields_and_exclude_tables(tmp_path) -> None:
    """Обычный конфиг: поля с описаниями/значениями + исключения."""
    path = _write_yaml(tmp_path, (
        "restrictions:\n"
        "  - field: sample_field\n"
        '    description: "Филиалы"\n'
        "    values:\n"
        '      - "Пример_А"\n'
        '      - "Пример_Б"\n'
        "  - field: division\n"
        '    description: "Дивизионы"\n'
        "    values:\n"
        '      - "retail"\n'
        "exclude_tables:\n"
        '  - "DB_Demo.Demo_Settings"\n'
    ))

    config = load_restrictions(path)

    assert config.field_names() == ["sample_field", "division"]
    center = config.field_by_name("sample_field")
    assert center is not None
    assert center.description == "Филиалы"
    assert center.values == ("Пример_А", "Пример_Б")
    division = config.field_by_name("division")
    assert division is not None
    assert division.values == ("retail",)
    # Исключения — нижний регистр.
    assert config.exclude_tables == frozenset({"db_demo.demo_settings"})
    assert config.field_by_name("nope") is None


def test_field_without_values_has_empty_tuple(tmp_path) -> None:
    """Поле без values — пустой кортеж (в UI не показывается)."""
    path = _write_yaml(tmp_path, (
        "restrictions:\n"
        '  - field: region\n'
        '    description: "Регионы"\n'
    ))

    config = load_restrictions(path)

    region = config.field_by_name("region")
    assert region is not None
    assert region.values == ()


def test_broken_entries_skipped_without_breaking_others(tmp_path) -> None:
    """Битые записи (не карта, без field, дубликат) пропускаются, остальные целы."""
    path = _write_yaml(tmp_path, (
        "restrictions:\n"
        "  - not_a_map\n"
        "  - description: 'без field'\n"
        "    values: []\n"
        "  - field: sample_field\n"
        "    values: ['a']\n"
        "  - field: sample_field\n"
        "    values: ['b']\n"
        "  - field: division\n"
        "    values: ['c', '', '  ']\n"
    ))

    config = load_restrictions(path)

    assert config.field_names() == ["sample_field", "division"]
    center = config.field_by_name("sample_field")
    assert center is not None
    assert center.values == ("a",)  # дубликат пропущен
    division = config.field_by_name("division")
    assert division is not None
    assert division.values == ("c",)  # пустые значения вычищены


def test_malformed_yaml_returns_empty_config(tmp_path) -> None:
    """Битый YAML — пустой конфиг (ERROR в лог), без исключения наружу."""
    path = _write_yaml(tmp_path, "restrictions: [\n")

    config = load_restrictions(path)

    assert config.is_empty


def test_top_level_not_dict_returns_empty_config(tmp_path) -> None:
    """YAML-список на верхнем уровне — пустой конфиг."""
    path = _write_yaml(tmp_path, "- a\n- b\n")

    config = load_restrictions(path)

    assert config.is_empty


def test_mtime_cache_returns_same_object(tmp_path) -> None:
    """Повторный вызов без изменения файла — тот же объект из кэша."""
    path = _write_yaml(tmp_path, (
        "restrictions:\n"
        "  - field: sample_field\n"
        "    values: ['a']\n"
    ))

    first = load_restrictions(path)
    second = load_restrictions(path)

    assert first is second


def test_mtime_change_reloads_config(tmp_path) -> None:
    """Изменение файла (новый mtime) — перечитывание, а не кэш."""
    path = _write_yaml(tmp_path, (
        "restrictions:\n"
        "  - field: sample_field\n"
        "    values: ['a']\n"
    ))
    first = load_restrictions(path)
    assert first.field_names() == ["sample_field"]

    # Новый mtime и новое содержимое: гарантируем смену mtime через utime.
    import os
    import time
    from pathlib import Path

    time.sleep(0.01)
    Path(path).write_text(
        "restrictions:\n  - field: division\n    values: ['b']\n",
        encoding="utf-8",
    )
    future = os.path.getmtime(path) + 10
    os.utime(path, (future, future))

    second = load_restrictions(path)
    assert second is not first
    assert second.field_names() == ["division"]


def test_invalid_types_inside_list_ignored(tmp_path) -> None:
    """restrictions — не список (строка) — пустой конфиг."""
    path = _write_yaml(tmp_path, "restrictions: sample_field\n")

    config = load_restrictions(path)

    assert config.is_empty
