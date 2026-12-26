"""Тесты для app.core.user_manager (сохранение users.yaml, карта доступа к командам)."""

import os
from unittest.mock import MagicMock

import pytest

from app.core.user_manager import COMMAND_ACCESS, UserManager, command_allowed


def test_save_users_yaml_calls_fsync(tmp_path, monkeypatch):
    """При сохранении users.yaml должен вызываться os.fsync."""
    calls: list[int] = []

    def fake_fsync(fd: int) -> None:
        calls.append(fd)

    monkeypatch.setattr(os, "fsync", fake_fsync)

    yaml_path = tmp_path / "users.yaml"
    manager = UserManager(str(yaml_path))

    result = manager._save_users_yaml({"1": {"id": "1"}})

    assert result is True
    assert len(calls) >= 1, "os.fsync должен вызываться при сохранении users.yaml"
    assert yaml_path.exists()


def test_save_users_yaml_fsync_oserror_does_not_fail(tmp_path, monkeypatch):
    """OSError внутри fsync не должен ломать сохранение (запись уже прошла)."""

    def failing_fsync(fd: int) -> None:
        raise OSError("fsync failed")

    monkeypatch.setattr(os, "fsync", failing_fsync)

    yaml_path = tmp_path / "users.yaml"
    manager = UserManager(str(yaml_path))

    result = manager._save_users_yaml({"1": {"id": "1"}})

    assert result is True, "Ошибка fsync не должна приводить к неудаче сохранения"
    assert yaml_path.exists()


@pytest.mark.asyncio
async def test_reject_user_clears_roles(tmp_path):
    """reject_user очищает roles (блокировка = отзыв доступа)."""
    users_yaml = tmp_path / "users.yaml"
    users_yaml.write_text("users: []", encoding="utf-8")

    um = UserManager(users_yaml_path=str(users_yaml))
    await um.add_user("123", "user", "Иванов Иван", "IT", "тест")
    await um.approve_user("123", roles=["sales_manager", "sql_executor"])

    assert um.get_user_roles("123") == ["sales_manager", "sql_executor"]

    await um.reject_user("123")

    user = um.get_user("123")
    assert user["is_active"] is False
    assert user["roles"] == []


@pytest.mark.asyncio
async def test_toggle_user_active_clears_roles_on_block(tmp_path):
    """toggle_user_active (блокировка) очищает roles."""
    users_yaml = tmp_path / "users.yaml"
    users_yaml.write_text("users: []", encoding="utf-8")

    um = UserManager(users_yaml_path=str(users_yaml))
    await um.add_user("123", "user", "Иванов Иван", "IT", "тест")
    await um.approve_user("123", roles=["sales_manager", "sql_executor"])

    ok, new_active = await um.toggle_user_active("123")

    assert ok is True
    assert new_active is False
    user = um.get_user("123")
    assert user["roles"] == []


def test_load_users_yaml_reloads_when_mtime_rolls_back(tmp_path):
    """Hot-reload срабатывает и при откате mtime (например, cp -p)."""
    users_yaml = tmp_path / "users.yaml"
    users_yaml.write_text(
        "users:\n  - id: 123\n    roles: [analyst]\n    is_active: true\n",
        encoding="utf-8",
    )
    # Заведомо большое время изменения, затем откатываем его при правке.
    future = 2000000000.0
    os.utime(users_yaml, (future, future))

    um = UserManager(users_yaml_path=str(users_yaml))
    assert um.get_user_roles("123") == ["analyst"]

    users_yaml.write_text(
        "users:\n  - id: 123\n    roles: [admin]\n    is_active: true\n",
        encoding="utf-8",
    )
    older = future - 100.0
    os.utime(users_yaml, (older, older))

    assert um.get_user_roles("123") == ["admin"]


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
    return um


class TestCommandAllowed:
    """Юнит-тесты единой карты доступа COMMAND_ACCESS и command_allowed."""

    def test_public_command_always_allowed(self) -> None:
        # Команд нет в карте — публичные, доступны всем (и без менеджера).
        assert command_allowed(_um(), "123", "/start") is True
        assert command_allowed(None, "123", "/help") is True
        assert command_allowed(None, "123", "/nonexistent") is True

    def test_admin_command_requires_admin(self) -> None:
        assert command_allowed(_um(admin=True), "123", "/faq") is True
        assert command_allowed(_um(), "123", "/faq") is False
        # Роль без ключа admin права не даёт.
        assert command_allowed(_um(roles=["analyst"]), "123", "/faq") is False

    def test_sql_allows_admin_or_sql_executor(self) -> None:
        assert command_allowed(_um(admin=True), "123", "/sql") is True
        assert command_allowed(_um(roles=["sql_executor"]), "123", "/sql") is True
        assert command_allowed(_um(roles=["analyst"]), "123", "/sql") is False

    def test_users_requires_env_admin_not_role_admin(self) -> None:
        # Роль admin НЕ даёт /users — только ADMIN_USERS из env.
        assert command_allowed(_um(admin=True, env_admin=False), "123", "/users") is False
        assert command_allowed(_um(env_admin=True), "123", "/users") is True

    def test_none_user_manager_fail_closed(self) -> None:
        # Без менеджера пользователей ограниченная команда запрещена.
        assert command_allowed(None, "123", "/faq") is False
        assert command_allowed(None, "123", "/sql") is False
        assert command_allowed(None, "123", "/users") is False

    def test_or_semantics_multiple_roles(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # Механика «несколько ролей»: достаточно ЛЮБОГО ключа кортежа.
        monkeypatch.setitem(COMMAND_ACCESS, "/faq", ("admin", "auditor"))
        assert command_allowed(_um(roles=["auditor"]), "123", "/faq") is True
        assert command_allowed(_um(admin=True), "123", "/faq") is True
        assert command_allowed(_um(roles=["analyst"]), "123", "/faq") is False

    def test_unknown_key_in_map_fail_closed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # Неизвестный ключ в карте — отказ (даже админу): опечатка не
        # должна молча открывать команду.
        monkeypatch.setitem(COMMAND_ACCESS, "/faq", ("nosuchkey",))
        assert command_allowed(_um(admin=True, roles=["analyst"]), "123", "/faq") is False

    def test_empty_tuple_denies_everyone(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # Пустой кортеж ключей — «никому» (fail-closed), а не «всем»:
        # ограниченная команда с пустым кортежом недоступна даже админу.
        monkeypatch.setitem(COMMAND_ACCESS, "/faq", ())
        assert command_allowed(_um(admin=True, env_admin=True), "123", "/faq") is False

    def test_map_covers_restricted_commands(self) -> None:
        # Карта покрывает все ограниченные команды проекта (случайное
        # удаление строки сделало бы команду публичной — тест это ловит).
        assert set(COMMAND_ACCESS) == {
            "/users", "/sql", "/faq", "/feedback", "/errors",
        }
        for command, keys in COMMAND_ACCESS.items():
            assert isinstance(keys, tuple) and keys, (
                f"{command}: ключи доступа — непустой кортеж строк"
            )
            for key in keys:
                assert isinstance(key, str) and key, (
                    f"{command}: недопустимый ключ {key!r}"
                )


class TestRestrictionScope:
    """Юнит-тесты ограничений данных (meta.restrictions)."""

    @pytest.mark.asyncio
    async def test_get_restriction_scope_missing_returns_none(
        self, tmp_path,
    ) -> None:
        """Нет пользователя/поля/dict — ограничений нет (None)."""
        users_yaml = tmp_path / "users.yaml"
        users_yaml.write_text("users: []", encoding="utf-8")
        um = UserManager(users_yaml_path=str(users_yaml))
        await um.add_user("123", "user", "Иванов Иван", "IT", "тест")

        assert um.get_restriction_scope("123") is None
        assert um.get_restriction_scope("999") is None

    @pytest.mark.asyncio
    async def test_set_and_get_restriction_scope(self, tmp_path) -> None:
        """set_user_restrictions пишет meta.restrictions; остальные meta целы."""
        users_yaml = tmp_path / "users.yaml"
        users_yaml.write_text("users: []", encoding="utf-8")
        um = UserManager(users_yaml_path=str(users_yaml))
        await um.add_user("123", "user", "Иванов Иван", "IT", "тест")
        # Прочий meta-ключ должен сохраниться.
        await um.update_user_notes("123", meta={"db_login": "ivanov"})

        ok = await um.set_user_restrictions("123", {
            "sample_field": ["Пример_А", "Пример_Б"],
        })

        assert ok is True
        assert um.get_restriction_scope("123") == {
            "sample_field": ["Пример_А", "Пример_Б"],
        }
        user = um.get_user("123")
        assert user["meta"]["db_login"] == "ivanov"

    @pytest.mark.asyncio
    async def test_multiple_fields_roundtrip(self, tmp_path) -> None:
        """Несколько полей: каждое поле со своим списком значений."""
        users_yaml = tmp_path / "users.yaml"
        users_yaml.write_text("users: []", encoding="utf-8")
        um = UserManager(users_yaml_path=str(users_yaml))
        await um.add_user("123", "user", "Иванов Иван", "IT", "тест")

        scope = {
            "sample_field": ["Пример_А"],
            "division": ["retail", "wholesale"],
        }
        ok = await um.set_user_restrictions("123", scope)

        assert ok is True
        assert um.get_restriction_scope("123") == scope

    @pytest.mark.asyncio
    async def test_empty_restrictions_removes_limit(self, tmp_path) -> None:
        """Пустой dict снимает ограничения (get_restriction_scope → None)."""
        users_yaml = tmp_path / "users.yaml"
        users_yaml.write_text("users: []", encoding="utf-8")
        um = UserManager(users_yaml_path=str(users_yaml))
        await um.add_user("123", "user", "Иванов Иван", "IT", "тест")
        await um.set_user_restrictions("123", {"sample_field": ["Пример_А"]})
        assert um.get_restriction_scope("123") == {"sample_field": ["Пример_А"]}

        ok = await um.set_user_restrictions("123", {})

        assert ok is True
        assert um.get_restriction_scope("123") is None

    @pytest.mark.asyncio
    async def test_approve_user_with_restrictions(self, tmp_path) -> None:
        """approve_user(restrictions=...) фиксирует ограничения при одобрении."""
        users_yaml = tmp_path / "users.yaml"
        users_yaml.write_text("users: []", encoding="utf-8")
        um = UserManager(users_yaml_path=str(users_yaml))
        await um.add_user("123", "user", "Иванов Иван", "IT", "тест")

        ok = await um.approve_user(
            "123", roles=["analyst"],
            restrictions={"sample_field": ["Пример_А", "Пример_Т"]},
        )

        assert ok is True
        assert um.get_restriction_scope("123") == {
            "sample_field": ["Пример_А", "Пример_Т"],
        }

    @pytest.mark.asyncio
    async def test_approve_user_without_restrictions_keeps_scope(
        self, tmp_path,
    ) -> None:
        """approve_user без restrictions не трогает существующие ограничения."""
        users_yaml = tmp_path / "users.yaml"
        users_yaml.write_text("users: []", encoding="utf-8")
        um = UserManager(users_yaml_path=str(users_yaml))
        await um.add_user("123", "user", "Иванов Иван", "IT", "тест")
        await um.set_user_restrictions("123", {"sample_field": ["Пример_А"]})

        ok = await um.approve_user("123", roles=["analyst"])

        assert ok is True
        assert um.get_restriction_scope("123") == {"sample_field": ["Пример_А"]}

    @pytest.mark.asyncio
    async def test_approve_user_empty_restrictions_clears(
        self, tmp_path,
    ) -> None:
        """approve_user(restrictions={}) снимает существующие ограничения."""
        users_yaml = tmp_path / "users.yaml"
        users_yaml.write_text("users: []", encoding="utf-8")
        um = UserManager(users_yaml_path=str(users_yaml))
        await um.add_user("123", "user", "Иванов Иван", "IT", "тест")
        await um.set_user_restrictions("123", {"sample_field": ["Пример_А"]})

        ok = await um.approve_user("123", roles=["analyst"], restrictions={})

        assert ok is True
        assert um.get_restriction_scope("123") is None

    @pytest.mark.asyncio
    async def test_restriction_scope_hot_reload(self, tmp_path) -> None:
        """Правка users.yaml админом подхватывается без рестарта."""
        users_yaml = tmp_path / "users.yaml"
        users_yaml.write_text(
            "users:\n"
            "  - id: 123\n"
            "    roles: [analyst]\n"
            "    is_active: true\n"
            "    meta:\n"
            "      restrictions:\n"
            "        sample_field: [Пример_А]\n",
            encoding="utf-8",
        )
        um = UserManager(users_yaml_path=str(users_yaml))
        assert um.get_restriction_scope("123") == {"sample_field": ["Пример_А"]}

        users_yaml.write_text(
            "users:\n"
            "  - id: 123\n"
            "    roles: [analyst]\n"
            "    is_active: true\n"
            "    meta:\n"
            "      restrictions:\n"
            "        sample_field: [Пример_А, Пример_Т]\n",
            encoding="utf-8",
        )
        future = os.path.getmtime(users_yaml) + 10
        os.utime(users_yaml, (future, future))

        assert um.get_restriction_scope("123") == {
            "sample_field": ["Пример_А", "Пример_Т"],
        }

    def test_restriction_scope_invalid_meta_ignored(self, tmp_path) -> None:
        """meta неверного типа / restrictions не dict / пустые значения — None."""
        users_yaml = tmp_path / "users.yaml"
        users_yaml.write_text(
            "users:\n"
            "  - id: 123\n"
            "    roles: [analyst]\n"
            "    is_active: true\n"
            "    meta: restrictions-should-be-dict\n"
            "  - id: 456\n"
            "    roles: [analyst]\n"
            "    is_active: true\n"
            "    meta:\n"
            "      restrictions: not-a-dict\n"
            "  - id: 789\n"
            "    roles: [analyst]\n"
            "    is_active: true\n"
            "    meta:\n"
            "      restrictions:\n"
            "        sample_field: []\n"
            "        division: ['  ']\n",
            encoding="utf-8",
        )
        um = UserManager(users_yaml_path=str(users_yaml))

        assert um.get_restriction_scope("123") is None
        assert um.get_restriction_scope("456") is None
        assert um.get_restriction_scope("789") is None

