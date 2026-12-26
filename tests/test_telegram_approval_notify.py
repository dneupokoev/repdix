# tests/test_telegram_approval_notify.py
dv_file_version = '261223.01'
"""Тесты уведомления админов об одобрении заявки (telegram_adapter).

Покрытие (живые БД и сеть не используются):
- _admin_recipients: env-админы (ADMIN_USERS) + YAML-админы (роль admin)
  минус одобривший;
- _approval_notice_text: состав сообщения (кто/кого/роли/отдел),
  HTML-экранирование;
- _notify_admins_of_approval: рассылка всем, кроме одобрившего;
  fail-soft (ошибка у одного админа не ломает остальных);
- handle_role_choice (arole_done): интеграция — после approve_user
  уведомление уходит другим админам, одобрившему — нет.
"""

from unittest.mock import AsyncMock, MagicMock

import pytest

from app.core.user_manager import UserManager
from app.interfaces.telegram_adapter import TelegramAdapter


def _make_adapter(user_manager: object) -> TelegramAdapter:
    """Адаптер без __init__ (не нужен TELEGRAM_TOKEN): bot/user_manager подменены."""
    adapter = TelegramAdapter.__new__(TelegramAdapter)
    adapter.bot = AsyncMock()
    adapter.user_manager = user_manager
    return adapter


class _StubUserManager:
    """Минимальный UserManager для тестов адаптера."""

    def __init__(
        self,
        admins: list[str],
        users: list[dict] | None = None,
    ) -> None:
        self.admins = admins
        self._users = users or []
        self.approved: tuple[str, list[str] | None] | None = None

    def is_admin(self, user_id: str) -> bool:
        return str(user_id) in self.admins

    def list_users(self, exclude_admins: bool = True) -> list[dict]:
        return list(self._users)

    def get_user(self, user_id: str) -> dict | None:
        for u in self._users:
            if str(u.get("id")) == str(user_id):
                return u
        return None

    async def approve_user(
        self, user_id: str, roles: list[str] | None = None,
    ) -> bool:
        self.approved = (user_id, roles)
        return True


TARGET = {
    "id": "222",
    "username": "ivanov",
    "full_name": "Иванов Иван",
    "department": "Отдел продаж",
    "roles": [],
}


class TestAdminRecipients:
    """Кто получает уведомление об одобрении."""

    def test_env_plus_yaml_admins_minus_approver(
        self, tmp_path, monkeypatch,
    ) -> None:
        monkeypatch.setenv("ADMIN_USERS", "111, 333")
        users_yaml = tmp_path / "users.yaml"
        users_yaml.write_text(
            "users:\n"
            "  - id: '222'\n"
            "    full_name: Иванов\n"
            "    roles: []\n"
            "  - id: '444'\n"
            "    full_name: Второй админ\n"
            "    roles: [admin]\n",
            encoding="utf-8",
        )
        um = UserManager(users_yaml_path=str(users_yaml))
        adapter = _make_adapter(um)

        assert adapter._admin_recipients("111") == ["333", "444"]
        assert adapter._admin_recipients("444") == ["111", "333"]
        # env-админ, отсутствующий в списке, исключению не мешает.
        assert adapter._admin_recipients("999") == ["111", "333", "444"]


class TestApprovalNoticeText:
    """Состав и экранирование текста уведомления."""

    def test_text_contains_parties_and_roles(self) -> None:
        text = TelegramAdapter._approval_notice_text(
            "@admin1", "111", TARGET, ["viewer", "sales_manager"],
        )
        assert "Заявка одобрена" in text
        assert "@admin1" in text
        assert "<code>111</code>" in text
        assert "Иванов Иван" in text
        assert "<code>222</code>" in text
        assert "Отдел продаж" in text
        assert "<code>viewer</code>" in text
        assert "<code>sales_manager</code>" in text

    def test_text_escapes_untrusted_values(self) -> None:
        evil = dict(TARGET, full_name="<b>Злой</b>", department="A<B>")
        text = TelegramAdapter._approval_notice_text(
            "<script>x</script>", "111", evil, ["viewer"],
        )
        assert "<script>" not in text
        assert "<b>Злой</b>" not in text
        assert "&lt;b&gt;Злой&lt;/b&gt;" in text

    def test_text_without_department_and_roles(self) -> None:
        text = TelegramAdapter._approval_notice_text(
            "Без имени", "111", {"id": "555"}, [],
        )
        assert "Отдел:" not in text
        assert "Выданные роли: —" in text
        assert "<code>555</code>" in text


class TestNotifyAdminsOfApproval:
    """Рассылка и fail-soft."""

    @pytest.mark.asyncio
    async def test_sends_to_all_except_approver(self) -> None:
        um = _StubUserManager(["111", "333", "444"], [TARGET])
        adapter = _make_adapter(um)

        await adapter._notify_admins_of_approval(
            "111", "@admin1", "222", ["viewer"],
        )

        chats = [c.kwargs["chat_id"] for c in adapter.bot.send_message.call_args_list]
        assert chats == [333, 444]
        for call in adapter.bot.send_message.call_args_list:
            assert "Заявка одобрена" in call.kwargs["text"]
            assert call.kwargs["parse_mode"] == "HTML"

    @pytest.mark.asyncio
    async def test_one_failure_does_not_break_others(self) -> None:
        um = _StubUserManager(["111", "333", "444"], [TARGET])
        adapter = _make_adapter(um)
        adapter.bot.send_message.side_effect = [
            RuntimeError("бот недоступен"), None,
        ]

        # Не должно бросить исключение.
        await adapter._notify_admins_of_approval(
            "111", "@admin1", "222", ["viewer"],
        )

        assert adapter.bot.send_message.call_count == 2

    @pytest.mark.asyncio
    async def test_approver_is_only_admin_no_messages(self) -> None:
        um = _StubUserManager(["111"], [TARGET])
        adapter = _make_adapter(um)

        await adapter._notify_admins_of_approval(
            "111", "@admin1", "222", ["viewer"],
        )

        adapter.bot.send_message.assert_not_awaited()


def _done_callback(approver_id: int = 111) -> MagicMock:
    """CallbackQuery с data=arole_done (кнопка «Применить» экран ролей)."""
    cb = MagicMock()
    cb.data = "arole_done"
    cb.from_user.id = approver_id
    cb.from_user.username = "admin1"
    cb.from_user.full_name = "Админ Один"
    cb.answer = AsyncMock()
    msg = MagicMock()
    msg.text = "🔔 Одобрение заявки"
    msg.edit_text = AsyncMock()
    cb.message = msg
    return cb


def _role_choice_state() -> AsyncMock:
    """FSMContext с состоянием выбора ролей (цель — пользователь 222)."""
    state = AsyncMock()
    state.get_data.return_value = {
        "roles": [
            {"name": "viewer", "description": "Просмотр"},
            {"name": "sales_manager", "description": "Продажи"},
        ],
        "selected": [0],
        "page": 0,
        "total_pages": 1,
        "user_data": TARGET,
        "target_user_id": "222",
    }
    return state


class TestRoleChoiceDoneIntegration:
    """arole_done: одобрение + уведомление других админов."""

    @pytest.mark.asyncio
    async def test_done_approves_and_notifies_other_admins(self) -> None:
        um = _StubUserManager(["111", "333"], [TARGET])
        adapter = _make_adapter(um)
        cb = _done_callback()
        state = _role_choice_state()

        await adapter.handle_role_choice(cb, state)

        # Пользователь одобрен с выбранной ролью.
        assert um.approved == ("222", ["viewer"])
        # Уведомления: пользователю 222 (🎉) и админу 333 (одобрение);
        # одобрившему 111 — нет.
        chats = [c.kwargs["chat_id"] for c in adapter.bot.send_message.call_args_list]
        assert chats == [222, 333]
        notice = adapter.bot.send_message.call_args_list[-1].kwargs["text"]
        assert "Заявка одобрена" in notice
        assert "@admin1" in notice
        assert "<code>viewer</code>" in notice
        state.clear.assert_awaited_once()
        cb.answer.assert_awaited_with("Одобрено.")

    @pytest.mark.asyncio
    async def test_done_without_admins_still_approves(self) -> None:
        # Остальных админов нет — одобрение проходит, уведомлений нет.
        um = _StubUserManager(["111"], [TARGET])
        adapter = _make_adapter(um)
        cb = _done_callback()
        state = _role_choice_state()

        await adapter.handle_role_choice(cb, state)

        assert um.approved == ("222", ["viewer"])
        chats = [c.kwargs["chat_id"] for c in adapter.bot.send_message.call_args_list]
        assert chats == [222]
