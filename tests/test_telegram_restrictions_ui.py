# tests/test_telegram_restrictions_ui.py
dv_file_version = '261225.01'
"""Тесты UI ограничений данных в telegram_adapter.

Покрытие (живые БД и сеть не используются, конфиг ограничений
подменяется через monkeypatch):
- _prepare_res_fields: снимок полей из конфига, предвыбор текущих
  meta.restrictions, псевдозаписи для полей не из конфига;
- рендер экранов ограничений (обзор/значения): описания из конфига,
  HTML-экранирование, пагинация;
- клавиатуры: индексы вместо имён (callback_data <= 64 байт), префиксы;
- мастер одобрения: arole_restrictions / arole_r_* / arole_done с
  ограничениями (approve_user получает restrictions только после шага);
- админ-панель: adm_user_res_* / adm_res_* (сохранение в users.yaml,
  отмена, отказ для env-админа);
- карточка пользователя и уведомление админам — строка ограничений;
- диспетчеризация удаления: adm_user_del_confirm_* достижим.
"""

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
import yaml

from app.core.restrictions_config import RestrictionField, RestrictionsConfig
from app.core.user_manager import UserManager
from app.interfaces.telegram_adapter import AdminState, TelegramAdapter

CENTERS = (
    "Москва", "Казань", "Новосибирск", "Сочи", "Екатеринбург",
    "Самара", "Ростов-на-Дону", "Уфа", "Пермь", "Волгоград",
)


def _make_config() -> RestrictionsConfig:
    """Тестовый конфиг: два поля, у первого 10 значений (пагинация)."""
    return RestrictionsConfig(
        fields=(
            RestrictionField(
                field="sample_field",
                description="Филиал / центр",
                values=CENTERS,
            ),
            RestrictionField(
                field="region",
                description="Регион",
                values=("Центр", "Поволжье", "Урал"),
            ),
        ),
    )


def _patch_config(monkeypatch: pytest.MonkeyPatch, config: RestrictionsConfig) -> None:
    """Подменить загрузчик конфига ограничений в модуле адаптера."""
    monkeypatch.setattr(
        "app.interfaces.telegram_adapter.load_restrictions",
        lambda *args, **kwargs: config,
    )


def _make_adapter(user_manager: object) -> TelegramAdapter:
    """Адаптер без __init__ (не нужен TELEGRAM_TOKEN): bot/user_manager подменены."""
    adapter = TelegramAdapter.__new__(TelegramAdapter)
    adapter.bot = AsyncMock()
    adapter.user_manager = user_manager
    return adapter


class _RecordingUserManager:
    """Минимальный user_manager, записывающий вызовы изменений."""

    def __init__(self, admins: list[str], users: list[dict] | None = None) -> None:
        self.admins = admins
        self._users = users or []
        self.approve_calls: list[tuple[str, list[str] | None, dict | None]] = []
        self.restrictions_calls: list[tuple[str, dict]] = []

    def is_admin(self, user_id: str) -> bool:
        return str(user_id) in self.admins

    def is_env_admin(self, user_id: str) -> bool:
        return str(user_id) in self.admins

    def list_users(self, exclude_admins: bool = True) -> list[dict]:
        return list(self._users)

    def get_user(self, user_id: str) -> dict | None:
        for u in self._users:
            if str(u.get("id")) == str(user_id):
                return u
        return None

    async def approve_user(
        self,
        user_id: str,
        role: str = "viewer",
        roles: list[str] | None = None,
        restrictions: dict[str, list[str]] | None = None,
    ) -> bool:
        self.approve_calls.append((user_id, roles, restrictions))
        return True

    async def set_user_restrictions(
        self, user_id: str, restrictions: dict[str, list[str]],
    ) -> bool:
        self.restrictions_calls.append((user_id, restrictions))
        return True


TARGET = {
    "id": "222",
    "username": "ivanov",
    "full_name": "Иванов Иван",
    "department": "Отдел продаж",
    "roles": [],
}


def _callback(data: str, user_id: int = 111) -> MagicMock:
    """CallbackQuery-заглушка с заданными данными."""
    cb = MagicMock()
    cb.data = data
    cb.from_user.id = user_id
    cb.from_user.username = "admin1"
    cb.from_user.full_name = "Админ Один"
    cb.answer = AsyncMock()
    msg = MagicMock()
    msg.text = "экран"
    msg.edit_text = AsyncMock()
    cb.message = msg
    return cb


def _wizard_state(**extra: object) -> AsyncMock:
    """FSM-контекст мастера одобрения (цель — пользователь 222)."""
    state = AsyncMock()
    data: dict = {
        "roles": [
            {"name": "viewer", "description": "Просмотр"},
            {"name": "sales_manager", "description": "Продажи"},
        ],
        "selected": [0],
        "page": 0,
        "total_pages": 1,
        "user_data": TARGET,
        "target_user_id": "222",
        "res_available": True,
    }
    data.update(extra)
    state.get_data.return_value = data
    return state


def _snapshot(config: RestrictionsConfig | None = None) -> list[dict]:
    """Снимок полей конфига в FSM-формате (list of dict)."""
    cfg = config or _make_config()
    return [
        {"field": f.field, "description": f.description, "values": list(f.values)}
        for f in cfg.fields
    ]


def _users_yaml(tmp_path: Path) -> Path:
    """users.yaml с пользователем 222 и env-админом 111."""
    p = tmp_path / "users.yaml"
    p.write_text(
        "users:\n"
        "  - id: '222'\n"
        "    full_name: Иванов Иван\n"
        "    username: ivanov\n"
        "    department: Отдел продаж\n"
        "    purpose: анализ\n"
        "    is_active: true\n"
        "    roles: [viewer]\n"
        "    comment: ''\n"
        "    meta: {}\n"
        "  - id: '111'\n"
        "    full_name: Админ Один\n"
        "    username: admin1\n"
        "    is_active: true\n"
        "    roles: [admin]\n"
        "    comment: ''\n"
        "    meta: {}\n",
        encoding="utf-8",
    )
    return p


def _edited_text(cb: MagicMock) -> str:
    """Текст последнего edit_text сообщения (в адаптере — позиционный аргумент)."""
    args = cb.message.edit_text.await_args.args
    return str(args[0])


def _all_callbacks(markup) -> list[str]:
    """Все callback_data клавиатуры."""
    return [b.callback_data for row in markup.inline_keyboard for b in row]


# ----------------------------------------------------------------------
# Снимок полей и начальные выбранные значения
# ----------------------------------------------------------------------
class TestPrepareResFields:
    """_prepare_res_fields: конфиг + существующие meta.restrictions."""

    def test_snapshot_from_config(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _patch_config(monkeypatch, _make_config())
        adapter = _make_adapter(_RecordingUserManager(["111"]))

        fields, selected = adapter._prepare_res_fields({"id": "222"})

        assert [f["field"] for f in fields] == ["sample_field", "region"]
        assert fields[0]["description"] == "Филиал / центр"
        assert fields[0]["values"][0] == "Москва"
        assert selected == {}

    def test_existing_restrictions_preselected(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _patch_config(monkeypatch, _make_config())
        adapter = _make_adapter(_RecordingUserManager(["111"]))
        user = {
            "id": "222",
            "meta": {"restrictions": {"sample_field": ["Москва", "Казань"]}},
        }

        fields, selected = adapter._prepare_res_fields(user)

        assert selected == {"sample_field": ["Москва", "Казань"]}
        assert fields[0]["values"][:2] == ["Москва", "Казань"]

    def test_unknown_field_kept_as_pseudo_entry(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _patch_config(monkeypatch, _make_config())
        adapter = _make_adapter(_RecordingUserManager(["111"]))
        user = {
            "id": "222",
            "meta": {"restrictions": {"old_field": ["х"], "sample_field": ["Сочи"]}},
        }

        fields, selected = adapter._prepare_res_fields(user)

        names = [f["field"] for f in fields]
        assert "old_field" in names
        old = fields[names.index("old_field")]
        assert "нет в restrictions.yaml" in old["description"]
        assert old["values"] == ["х"]
        # Выбор — полная копия существующих ограничений (fail-closed:
        # сохранение не должно молча расширять доступ).
        assert selected == {"old_field": ["х"], "sample_field": ["Сочи"]}

    def test_value_missing_in_config_appended(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _patch_config(monkeypatch, _make_config())
        adapter = _make_adapter(_RecordingUserManager(["111"]))
        user = {"id": "222", "meta": {"restrictions": {"sample_field": ["Новый филиал"]}}}

        fields, selected = adapter._prepare_res_fields(user)

        assert "Новый филиал" in fields[0]["values"]
        assert selected == {"sample_field": ["Новый филиал"]}

    def test_empty_config_and_meta(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _patch_config(monkeypatch, RestrictionsConfig())
        adapter = _make_adapter(_RecordingUserManager(["111"]))

        fields, selected = adapter._prepare_res_fields({"id": "222"})

        assert fields == []
        assert selected == {}


# ----------------------------------------------------------------------
# Рендер экранов ограничений
# ----------------------------------------------------------------------
class TestRenderResScreens:
    """Обзор полей и экран значений: описания из конфига, экранирование."""

    def test_overview_shows_config_descriptions(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _patch_config(monkeypatch, _make_config())
        adapter = _make_adapter(_RecordingUserManager(["111"]))

        text = adapter._render_res_overview(
            _snapshot(), {"sample_field": ["Москва", "Казань"]},
        )

        assert "Филиал / центр" in text
        assert "sample_field" in text
        assert "Москва" in text and "Казань" in text
        assert "Выбрано: 2" in text
        assert "Регион" in text
        assert "Без ограничения" in text

    def test_overview_escapes_untrusted_values(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _patch_config(monkeypatch, _make_config())
        adapter = _make_adapter(_RecordingUserManager(["111"]))

        text = adapter._render_res_overview(
            _snapshot(), {"sample_field": ["<b>Злой</b>"]},
        )

        assert "<b>Злой</b>" not in text
        assert "&lt;b&gt;Злой&lt;/b&gt;" in text

    def test_values_screen_pagination_and_checkboxes(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _patch_config(monkeypatch, _make_config())
        adapter = _make_adapter(_RecordingUserManager(["111"]))

        # 10 значений, RES_VALUES_PER_PAGE=8 → вторая страница: индексы 8-9.
        text = adapter._render_res_values(
            _snapshot(), {"sample_field": ["Пермь"]}, 0, 1,
        )

        assert "стр. 2/2" in text
        assert "☑ Пермь" in text
        assert "☐ Волгоград" in text
        assert "Выбрано для поля: 1" in text

    def test_format_res_pairs_cap(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _patch_config(monkeypatch, _make_config())
        pairs = TelegramAdapter._format_res_pairs(
            {"sample_field": list(CENTERS)},
            TelegramAdapter._res_desc_map(),
            max_values=5,
        )
        assert "Филиал / центр:" in pairs
        assert "…(+5)" in pairs

    def test_res_footer(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _patch_config(monkeypatch, _make_config())
        adapter = _make_adapter(_RecordingUserManager(["111"]))

        assert adapter._res_footer(False, {"sample_field": ["Москва"]}) == ""
        assert "нет (полный доступ)" in adapter._res_footer(True, {})
        footer = adapter._res_footer(True, {"sample_field": ["Москва"]})
        assert "Филиал / центр: Москва" in footer


# ----------------------------------------------------------------------
# Клавиатуры ограничений
# ----------------------------------------------------------------------
class TestResKeyboards:
    """Индексы в callback_data, префиксы, лимит 64 байта Telegram."""

    def test_callback_data_within_64_bytes(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _patch_config(monkeypatch, _make_config())
        adapter = _make_adapter(_RecordingUserManager(["111"]))

        keyboards = (
            adapter._build_res_overview_keyboard(
                _snapshot(), "arole_r_", done_label="💾 Применить",
            ),
            adapter._build_res_values_keyboard(
                _snapshot(), {"sample_field": ["Москва"]}, 0, 1, 2, "adm_res_",
                done_label="💾 Сохранить",
            ),
        )
        for kb in keyboards:
            for data in _all_callbacks(kb):
                assert len(data.encode("utf-8")) <= 64

    def test_overview_prefixes(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _patch_config(monkeypatch, _make_config())
        adapter = _make_adapter(_RecordingUserManager(["111"]))

        datas = _all_callbacks(
            adapter._build_res_overview_keyboard(_snapshot(), "arole_r_"),
        )

        assert "arole_r_open_0" in datas
        assert "arole_r_open_1" in datas
        assert "arole_r_clear" in datas
        assert "arole_r_done" in datas

    def test_values_keyboard_pagination_and_back(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _patch_config(monkeypatch, _make_config())
        adapter = _make_adapter(_RecordingUserManager(["111"]))

        datas = _all_callbacks(
            adapter._build_res_values_keyboard(_snapshot(), {}, 0, 1, 2, "arole_r_"),
        )

        assert "arole_r_p_0_0" in datas
        assert "arole_r_all_0" in datas
        assert "arole_r_none_0" in datas
        assert "arole_r_ov" in datas
        assert "arole_r_v_0_8" in datas

    def test_values_keyboard_done_button_and_label(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """На экране значений есть кнопка сохранения (выбор не теряется)."""
        _patch_config(monkeypatch, _make_config())
        adapter = _make_adapter(_RecordingUserManager(["111"]))

        kb_admin = adapter._build_res_values_keyboard(
            _snapshot(), {"sample_field": ["Москва"]}, 0, 0, 2, "adm_res_",
            done_label="💾 Сохранить",
        )
        kb_approval = adapter._build_res_values_keyboard(
            _snapshot(), {"sample_field": ["Москва"]}, 0, 0, 2, "arole_r_",
            done_label="💾 Применить",
        )

        assert "adm_res_done" in _all_callbacks(kb_admin)
        assert "adm_res_ov" in _all_callbacks(kb_admin)
        assert "arole_r_done" in _all_callbacks(kb_approval)
        labels = [
            b.text for row in kb_admin.inline_keyboard for b in row
        ]
        assert "💾 Сохранить" in labels
        # «Назад» явно ведёт к списку полей, а не «сохраняет».
        assert "◀ К полям" in labels


# ----------------------------------------------------------------------
# Мастер одобрения: шаг ограничений
# ----------------------------------------------------------------------
class TestApprovalRestrictionsStep:
    """arole_restrictions / arole_r_* в handle_role_choice."""

    @pytest.mark.asyncio
    async def test_restrictions_opens_overview(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _patch_config(monkeypatch, _make_config())
        adapter = _make_adapter(_RecordingUserManager(["111"], [TARGET]))
        cb = _callback("arole_restrictions")
        state = _wizard_state()

        await adapter.handle_role_choice(cb, state)

        kwargs = state.update_data.await_args.kwargs
        assert kwargs["res_active"] is True
        assert [f["field"] for f in kwargs["res_fields"]] == ["sample_field", "region"]
        assert kwargs["res_selected"] == {}
        assert kwargs["res_field"] == -1
        text = _edited_text(cb)
        assert "Филиал / центр" in text
        assert "одобрение заявки" in text.lower()

    @pytest.mark.asyncio
    async def test_open_field_shows_values(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _patch_config(monkeypatch, _make_config())
        adapter = _make_adapter(_RecordingUserManager(["111"], [TARGET]))
        cb = _callback("arole_r_open_0")
        state = _wizard_state(
            res_active=True, res_fields=_snapshot(),
            res_selected={}, res_field=-1, res_page=0,
        )

        await adapter.handle_role_choice(cb, state)

        text = _edited_text(cb)
        assert "Филиал / центр" in text
        assert "☐ Москва" in text
        assert "стр. 1/2" in text

    @pytest.mark.asyncio
    async def test_toggle_value(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _patch_config(monkeypatch, _make_config())
        adapter = _make_adapter(_RecordingUserManager(["111"], [TARGET]))
        cb = _callback("arole_r_v_0_1")
        state = _wizard_state(
            res_active=True, res_fields=_snapshot(),
            res_selected={}, res_field=0, res_page=0,
        )

        await adapter.handle_role_choice(cb, state)

        kwargs = state.update_data.await_args.kwargs
        assert kwargs["res_selected"]["sample_field"] == ["Казань"]
        assert "☑ Казань" in _edited_text(cb)

    @pytest.mark.asyncio
    async def test_done_returns_to_roles_with_footer(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _patch_config(monkeypatch, _make_config())
        adapter = _make_adapter(_RecordingUserManager(["111"], [TARGET]))
        cb = _callback("arole_r_done")
        state = _wizard_state(
            res_active=True, res_fields=_snapshot(),
            res_selected={"sample_field": ["Москва"]}, res_field=0, res_page=0,
        )

        await adapter.handle_role_choice(cb, state)

        text = _edited_text(cb)
        assert "Выбор ролей" not in text  # это не экран ролей...
        assert "Выбрано: 1" in text  # ...а экран ролей с футером ограничений
        assert "Филиал / центр: Москва" in text
        cb.answer.assert_awaited_with("Ограничения сохранены.")

    @pytest.mark.asyncio
    async def test_apply_directly_from_values_screen(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """«Применить» с экрана значений возвращает к ролям с итогом выбора."""
        _patch_config(monkeypatch, _make_config())
        adapter = _make_adapter(_RecordingUserManager(["111"]))
        cb = _callback("arole_r_done")
        state = _wizard_state(
            res_active=True,
            res_fields=_snapshot(),
            res_selected={"sample_field": ["Москва"]},
            res_field=0,
            res_page=0,
        )

        await adapter.handle_role_choice(cb, state)

        state.update_data.assert_any_await(res_field=-1, res_page=0)
        text = _edited_text(cb)
        assert "Ограничения данных: Филиал / центр: Москва" in text
        cb.answer.assert_awaited_with("Ограничения сохранены.")

    @pytest.mark.asyncio
    async def test_clear_resets_selection(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _patch_config(monkeypatch, _make_config())
        adapter = _make_adapter(_RecordingUserManager(["111"], [TARGET]))
        cb = _callback("arole_r_clear")
        state = _wizard_state(
            res_active=True, res_fields=_snapshot(),
            res_selected={"sample_field": ["Москва"]}, res_field=0, res_page=0,
        )

        await adapter.handle_role_choice(cb, state)

        kwargs = state.update_data.await_args.kwargs
        assert kwargs["res_selected"] == {}
        assert kwargs["res_field"] == -1


# ----------------------------------------------------------------------
# Мастер одобрения: arole_done с ограничениями
# ----------------------------------------------------------------------
class TestApprovalDoneWithRestrictions:
    """approve_user получает restrictions только после шага ограничений."""

    @pytest.mark.asyncio
    async def test_done_passes_restrictions(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _patch_config(monkeypatch, _make_config())
        um = _RecordingUserManager(["111", "333"], [TARGET])
        adapter = _make_adapter(um)
        cb = _callback("arole_done")
        state = _wizard_state(
            res_active=True,
            res_selected={"sample_field": ["Москва", "Казань"]},
        )

        await adapter.handle_role_choice(cb, state)

        assert um.approve_calls == [
            ("222", ["viewer"], {"sample_field": ["Москва", "Казань"]}),
        ]
        notice = adapter.bot.send_message.call_args_list[-1].kwargs["text"]
        assert "Ограничения данных: Филиал / центр: Москва, Казань" in notice
        # Подтверждение одобрившему — тоже с ограничениями.
        confirm = str(cb.message.edit_text.await_args.args[0])
        assert "Ограничения данных: Филиал / центр: Москва, Казань" in confirm

    @pytest.mark.asyncio
    async def test_done_without_step_passes_none(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _patch_config(monkeypatch, RestrictionsConfig())
        um = _RecordingUserManager(["111"], [TARGET])
        adapter = _make_adapter(um)
        cb = _callback("arole_done")
        state = _wizard_state()

        await adapter.handle_role_choice(cb, state)

        assert um.approve_calls == [("222", ["viewer"], None)]
        notice = adapter.bot.send_message.call_args_list[-1].kwargs["text"]
        assert "Ограничения данных" not in notice

    @pytest.mark.asyncio
    async def test_done_empty_selection_clears_restrictions(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _patch_config(monkeypatch, _make_config())
        um = _RecordingUserManager(["111", "333"], [TARGET])
        adapter = _make_adapter(um)
        cb = _callback("arole_done")
        state = _wizard_state(res_active=True, res_selected={})

        await adapter.handle_role_choice(cb, state)

        # Пустой dict — «ограничений нет», а не None (шаг пройден).
        assert um.approve_calls == [("222", ["viewer"], {})]
        # Уведомление ВТОРОМУ админу (333) содержит отметку об ограничениях.
        notice = adapter.bot.send_message.call_args_list[-1].kwargs["text"]
        assert "Ограничения данных: нет (полный доступ)" in notice


# ----------------------------------------------------------------------
# Кнопка на экране ролей (вход в шаг ограничений)
# ----------------------------------------------------------------------
class TestApprovalEntryButton:
    """handle_approval: видимость кнопки «Ограничения данных»."""

    @pytest.mark.asyncio
    async def test_button_shown_when_config_has_fields(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _patch_config(monkeypatch, _make_config())
        um = _RecordingUserManager(["111"], [dict(TARGET, is_active=False)])
        adapter = _make_adapter(um)
        adapter._load_roles = lambda: [
            {"name": "viewer", "description": "Просмотр"},
        ]
        cb = _callback("approve_222")
        state = AsyncMock()

        await adapter.handle_approval(cb, state)

        kwargs = state.update_data.await_args.kwargs
        assert kwargs["res_available"] is True
        assert "arole_restrictions" in _all_callbacks(
            cb.message.edit_text.await_args.kwargs["reply_markup"],
        )

    @pytest.mark.asyncio
    async def test_button_hidden_when_nothing_configured(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _patch_config(monkeypatch, RestrictionsConfig())
        um = _RecordingUserManager(["111"], [dict(TARGET, is_active=False)])
        adapter = _make_adapter(um)
        adapter._load_roles = lambda: [
            {"name": "viewer", "description": "Просмотр"},
        ]
        cb = _callback("approve_222")
        state = AsyncMock()

        await adapter.handle_approval(cb, state)

        assert "arole_restrictions" not in _all_callbacks(
            cb.message.edit_text.await_args.kwargs["reply_markup"],
        )

    @pytest.mark.asyncio
    async def test_button_shown_for_existing_restrictions_only(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # Конфиг пуст, но у пользователя уже есть ограничения — кнопку
        # показываем (их можно посмотреть/снять).
        _patch_config(monkeypatch, RestrictionsConfig())
        user = dict(TARGET, is_active=False, meta={"restrictions": {"x": ["y"]}})
        um = _RecordingUserManager(["111"], [user])
        adapter = _make_adapter(um)
        adapter._load_roles = lambda: [
            {"name": "viewer", "description": "Просмотр"},
        ]
        cb = _callback("approve_222")
        state = AsyncMock()

        await adapter.handle_approval(cb, state)

        assert "arole_restrictions" in _all_callbacks(
            cb.message.edit_text.await_args.kwargs["reply_markup"],
        )


# ----------------------------------------------------------------------
# Админ-панель: редактор ограничений
# ----------------------------------------------------------------------
class TestAdminResEditor:
    """adm_user_res_* / adm_res_* в handle_admin_callback."""

    @pytest.mark.asyncio
    async def test_open_editor(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("ADMIN_USERS", "111")
        _patch_config(monkeypatch, _make_config())
        um = UserManager(users_yaml_path=str(_users_yaml(tmp_path)))
        adapter = _make_adapter(um)
        cb = _callback("adm_user_res_222")
        state = AsyncMock()

        await adapter.handle_admin_callback(cb, state)

        state.set_state.assert_awaited_with(AdminState.editing_restrictions)
        text = _edited_text(cb)
        assert "Филиал / центр" in text
        assert "Иванов Иван" in text

    @pytest.mark.asyncio
    async def test_save_writes_restrictions(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("ADMIN_USERS", "111")
        _patch_config(monkeypatch, _make_config())
        yaml_path = _users_yaml(tmp_path)
        um = UserManager(users_yaml_path=str(yaml_path))
        adapter = _make_adapter(um)

        state = AsyncMock()
        state.get_data.return_value = {
            "target_user_id": "222",
            "res_fields": _snapshot(),
            "res_selected": {"sample_field": ["Москва"]},
            "res_field": -1,
            "res_page": 0,
            "user_data": um.get_user("222"),
        }
        cb = _callback("adm_res_done")

        await adapter.handle_admin_callback(cb, state)

        saved = yaml.safe_load(yaml_path.read_text(encoding="utf-8"))
        record = next(u for u in saved["users"] if str(u["id"]) == "222")
        assert record["meta"]["restrictions"] == {"sample_field": ["Москва"]}
        # Карточка пользователя показана снова, с ограничениями.
        assert "Филиал / центр: Москва" in _edited_text(cb)
        cb.answer.assert_awaited_with("Ограничения сохранены.")

    @pytest.mark.asyncio
    async def test_save_directly_from_values_screen(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """«Сохранить» с экрана выбора значений сразу пишет users.yaml."""
        monkeypatch.setenv("ADMIN_USERS", "111")
        _patch_config(monkeypatch, _make_config())
        yaml_path = _users_yaml(tmp_path)
        um = UserManager(users_yaml_path=str(yaml_path))
        adapter = _make_adapter(um)

        state = AsyncMock()
        state.get_data.return_value = {
            "target_user_id": "222",
            "res_fields": _snapshot(),
            "res_selected": {"sample_field": ["Москва"]},
            "res_field": 0,
            "res_page": 0,
            "user_data": um.get_user("222"),
        }
        # На экране значений нажали кнопку сохранения (callback adm_res_done).
        cb = _callback("adm_res_done")

        await adapter.handle_admin_callback(cb, state)

        saved = yaml.safe_load(yaml_path.read_text(encoding="utf-8"))
        record = next(u for u in saved["users"] if str(u["id"]) == "222")
        assert record["meta"]["restrictions"] == {"sample_field": ["Москва"]}
        assert um.get_restriction_scope("222") == {"sample_field": ["Москва"]}
        assert "Филиал / центр: Москва" in _edited_text(cb)

    @pytest.mark.asyncio
    async def test_save_empty_clears_restrictions(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("ADMIN_USERS", "111")
        _patch_config(monkeypatch, _make_config())
        yaml_path = _users_yaml(tmp_path)
        # Пользователь уже имеет ограничения.
        data = yaml.safe_load(yaml_path.read_text(encoding="utf-8"))
        data["users"][0]["meta"] = {"restrictions": {"sample_field": ["Сочи"]}}
        yaml_path.write_text(
            yaml.dump(data, allow_unicode=True, sort_keys=False),
            encoding="utf-8",
        )
        um = UserManager(users_yaml_path=str(yaml_path))
        adapter = _make_adapter(um)

        state = AsyncMock()
        state.get_data.return_value = {
            "target_user_id": "222",
            "res_fields": _snapshot(),
            "res_selected": {},
            "res_field": -1,
            "res_page": 0,
            "user_data": um.get_user("222"),
        }
        cb = _callback("adm_res_done")

        await adapter.handle_admin_callback(cb, state)

        saved = yaml.safe_load(yaml_path.read_text(encoding="utf-8"))
        record = next(u for u in saved["users"] if str(u["id"]) == "222")
        assert "restrictions" not in record.get("meta", {})

    @pytest.mark.asyncio
    async def test_cancel_returns_to_card_without_save(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("ADMIN_USERS", "111")
        _patch_config(monkeypatch, _make_config())
        yaml_path = _users_yaml(tmp_path)
        um = UserManager(users_yaml_path=str(yaml_path))
        adapter = _make_adapter(um)

        state = AsyncMock()
        state.get_data.return_value = {
            "target_user_id": "222",
            "res_fields": _snapshot(),
            "res_selected": {"sample_field": ["Москва"]},
            "res_field": -1,
            "res_page": 0,
            "user_data": um.get_user("222"),
        }
        cb = _callback("adm_res_cancel")

        await adapter.handle_admin_callback(cb, state)

        saved = yaml.safe_load(yaml_path.read_text(encoding="utf-8"))
        record = next(u for u in saved["users"] if str(u["id"]) == "222")
        assert not (record.get("meta") or {}).get("restrictions")
        assert "Иванов Иван" in _edited_text(cb)
        cb.answer.assert_awaited_with("Отменено.")

    @pytest.mark.asyncio
    async def test_env_admin_target_rejected(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("ADMIN_USERS", "111")
        _patch_config(monkeypatch, _make_config())
        um = UserManager(users_yaml_path=str(_users_yaml(tmp_path)))
        adapter = _make_adapter(um)
        cb = _callback("adm_user_res_111")
        state = AsyncMock()

        await adapter.handle_admin_callback(cb, state)

        cb.answer.assert_awaited_with(
            "env-админ: ограничения не редактируются.", show_alert=True,
        )
        state.set_state.assert_not_awaited()


# ----------------------------------------------------------------------
# Карточка пользователя
# ----------------------------------------------------------------------
class TestUserCardRestrictions:
    """_render_user_card / _build_user_card_keyboard — строка и кнопка."""

    def test_card_with_restrictions(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _patch_config(monkeypatch, _make_config())
        adapter = _make_adapter(_RecordingUserManager(["111"]))
        user = {
            "id": "222", "full_name": "Иванов",
            "meta": {"restrictions": {"sample_field": ["Москва"]}},
        }

        text = adapter._render_user_card(user)

        assert "🔒 Ограничения: Филиал / центр: Москва" in text

    def test_card_without_restrictions(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _patch_config(monkeypatch, _make_config())
        adapter = _make_adapter(_RecordingUserManager(["111"]))

        text = adapter._render_user_card({"id": "222", "full_name": "Иванов"})

        assert "🔒 Ограничения: нет (полный доступ)" in text

    def test_keyboard_button_visibility(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        adapter = _make_adapter(_RecordingUserManager(["111"]))
        user = {"id": "222", "is_active": True}

        # Конфиг есть → кнопка видна.
        _patch_config(monkeypatch, _make_config())
        assert "adm_user_res_222" in _all_callbacks(
            adapter._build_user_card_keyboard(user),
        )

        # Конфиг пуст, ограничений нет → кнопки нет.
        _patch_config(monkeypatch, RestrictionsConfig())
        assert "adm_user_res_222" not in _all_callbacks(
            adapter._build_user_card_keyboard(user),
        )

        # Конфиг пуст, но ограничения есть → кнопка есть (можно снять).
        user_with_res = dict(user, meta={"restrictions": {"x": ["y"]}})
        assert "adm_user_res_222" in _all_callbacks(
            adapter._build_user_card_keyboard(user_with_res),
        )


# ----------------------------------------------------------------------
# Уведомление админам
# ----------------------------------------------------------------------
class TestApprovalNoticeRestrictions:
    """_approval_notice_text: опциональная строка ограничений."""

    def test_none_omits_line(self) -> None:
        text = TelegramAdapter._approval_notice_text(
            "@admin1", "111", TARGET, ["viewer"],
        )
        assert "Ограничения данных" not in text

    def test_empty_dict_shows_full_access(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _patch_config(monkeypatch, _make_config())
        text = TelegramAdapter._approval_notice_text(
            "@admin1", "111", TARGET, ["viewer"], {},
        )
        assert "Ограничения данных: нет (полный доступ)" in text

    def test_values_with_descriptions(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _patch_config(monkeypatch, _make_config())
        text = TelegramAdapter._approval_notice_text(
            "@admin1", "111", TARGET, ["viewer"],
            {"sample_field": ["Москва", "Казань"]},
        )
        assert "Ограничения данных: Филиал / центр: Москва, Казань" in text


# ----------------------------------------------------------------------
# Диспетчеризация удаления (adm_user_del_confirm_ был недостижим)
# ----------------------------------------------------------------------
class TestDeleteConfirmDispatch:
    """adm_user_del_confirm_* должен доходить до delete_user."""

    @pytest.mark.asyncio
    async def test_confirm_deletes_user(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("ADMIN_USERS", "111")
        _patch_config(monkeypatch, _make_config())
        yaml_path = _users_yaml(tmp_path)
        um = UserManager(users_yaml_path=str(yaml_path))
        adapter = _make_adapter(um)
        cb = _callback("adm_user_del_confirm_222")
        state = AsyncMock()

        await adapter.handle_admin_callback(cb, state)

        saved = yaml.safe_load(yaml_path.read_text(encoding="utf-8"))
        ids = {str(u["id"]) for u in saved["users"]}
        assert "222" not in ids
        cb.answer.assert_awaited_with("Удалён.")

    @pytest.mark.asyncio
    async def test_del_shows_confirm_screen(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("ADMIN_USERS", "111")
        _patch_config(monkeypatch, _make_config())
        um = UserManager(users_yaml_path=str(_users_yaml(tmp_path)))
        adapter = _make_adapter(um)
        cb = _callback("adm_user_del_222")
        state = AsyncMock()

        await adapter.handle_admin_callback(cb, state)

        assert "Удалить пользователя?" in _edited_text(cb)
        datas = _all_callbacks(
            cb.message.edit_text.await_args.kwargs["reply_markup"],
        )
        assert "adm_user_del_confirm_222" in datas
