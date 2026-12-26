# app/interfaces/telegram_adapter.py
dv_file_version = '261226.01'
"""Telegram-адаптер на aiogram 3

Оценка ответов (кнопки 👍/👎 под итоговым анализом): callback'и rate_*/
fb_comment_*, FSM-ввод комментария (FeedbackState), перерисовка клавиатуры
после оценки; отчёт админу — /feedback (роутинг в engine).

Уведомление админов об одобрении заявки: после «✅ Одобрить» → выбор ролей →
«Применить» (arole_done) все админы, кроме одобрившего, получают сообщение
«кто кого одобрил и с какими ролями» (_notify_admins_of_approval, fail-soft).

Ограничения данных (meta.restrictions): шаг выбора в мастере одобрения
(arole_restrictions/arole_r*) и редактор в админ-панели (adm_res_*);
поля, описания и допустимые значения — из локального конфига
config/restrictions.yaml (restrictions_config), в коде не хардкодятся.
"""

import asyncio
import base64
import html
import logging
import os
import re
import time

import yaml
from aiogram import Bot, Dispatcher, F, types
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    BotCommand,
    BotCommandScopeChat,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
)

from app.core.engine import RepdixEngine
from app.core.restrictions_config import load_restrictions
from app.core.settings import APP_VERSION
from app.core.user_manager import command_allowed
from app.interfaces.base import BaseChatInterface, ChatMessage, ChatResponse

logger = logging.getLogger(__name__)


# ----------------------------------------------------------------------
# Санитизация HTML из ответов LLM
# ----------------------------------------------------------------------
# Теги, которые Telegram parse_mode="HTML" понимает и которые безопасны:
# не выполняют код и не подгружают внешние ресурсы.
_SAFE_TAGS = frozenset({
    "b", "strong", "i", "em", "u", "s", "code", "pre", "blockquote",
    "tg-spoiler", "a",
})

# Любой тег: <name ...>, </name>, <name>.
_TAG_RE = re.compile(r"</?([a-zA-Z][a-zA-Z0-9-]*)\b[^<>]*>")

# Для <a> разрешаем только http(s):// и tg:// — javascript:/data: отсекаются.
_HREF_RE = re.compile(
    r"""href\s*=\s*["']((?:https?://|tg://)[^"'<>]*)["']""",
    re.IGNORECASE,
)


def sanitize_telegram_html(text: str) -> str:
    """Экранирует HTML, оставляя только безопасные теги Telegram.

    Модель по промпту отвечает с разметкой (<b>, <code> и т.п.), но может
    сгенерировать и потенциально опасные конструкции (<script>, <img>,
    произвольные атрибуты, javascript:-ссылки). Такие теги превращаются
    в обычный текст.

    Args:
        text: Сырой текст ответа LLM.

    Returns:
        Текст, безопасный для parse_mode="HTML".
    """
    if not text:
        return ""

    placeholders: list[str] = []

    def _keep(match: re.Match[str]) -> str:
        """Обработчик re.sub: пропускает разрешённые HTML-теги как есть,
        остальные оставляет в тексте (будут экранированы позже)."""
        raw = match.group(0)
        name = match.group(1).lower()
        if name not in _SAFE_TAGS:
            return raw  # останется в тексте и будет экранирован ниже

        is_closing = raw.startswith("</")
        if name == "a":
            if is_closing:
                normalized = "</a>"
            else:
                href = _HREF_RE.search(raw)
                if href is None:
                    return raw
                normalized = f'<a href="{href.group(1)}">'
        else:
            normalized = f"</{name}>" if is_closing else f"<{name}>"

        token = f"\x00{len(placeholders)}\x00"
        placeholders.append(normalized)
        return token

    masked = _TAG_RE.sub(_keep, text)
    result = html.escape(masked)
    for idx, tag in enumerate(placeholders):
        result = result.replace(f"\x00{idx}\x00", tag)
    return _balance_html_tags(result)


# Максимальная длина содержимого парного тега (<b>...</b>). Если разметка
# получилась длиннее, оба тега удаляются: лучше без выделения, чем жирный
# текст на несколько абзацев.
MAX_TAG_CONTENT_CHARS = 500


def _balance_html_tags(text: str, max_open_chars: int = 300) -> str:
    """Балансирует безопасные HTML-теги в тексте.

    Проходит по тексту, ведёт стек открытых тегов (имя + позиция):

    * открывающий тег — push в стек;
    * закрывающий тег при совпадении с вершиной стека — pop; если текст
      внутри пары длиннее ``MAX_TAG_CONTENT_CHARS``, удаляются оба тега;
    * лишний закрывающий тег (стек пуст или вершина не совпадает) —
      удаляется из текста.

    В конце для оставшихся в стеке тегов:
    * если с момента открытия прошло больше ``max_open_chars`` символов —
      открывающий тег удаляется (незакрытый тег не должен «красить» весь
      остаток ответа);
    * иначе к строке дописываются закрывающие теги в обратном порядке.

    Args:
        text: Текст после восстановления безопасных тегов.
        max_open_chars: Сколько символов незакрытый тег может висеть,
            прежде чем будет удалён.

    Returns:
        Текст с корректно сбалансированной HTML-разметкой.
    """
    if not text:
        return ""

    stack: list[tuple[str, int, int]] = []  # (имя, начало тега, конец тега)
    removals: list[tuple[int, int]] = []    # диапазоны, которые надо вырезать

    for match in _TAG_RE.finditer(text):
        name = match.group(1).lower()
        if name not in _SAFE_TAGS:
            continue

        start, end = match.start(), match.end()

        if not match.group(0).startswith("</"):
            stack.append((name, start, end))
            continue

        if stack and stack[-1][0] == name:
            _open_name, open_start, open_end = stack.pop()
            # Пара <tag>...</tag> слишком длинная — убираем оба тега.
            if start - open_end > MAX_TAG_CONTENT_CHARS:
                removals.append((open_start, open_end))
                removals.append((start, end))
            continue

        # Лишний закрывающий тег — удаляем его из текста.
        removals.append((start, end))

    tail_parts: list[str] = []
    for name, open_start, open_end in reversed(stack):
        if len(text) - open_end > max_open_chars:
            # Незакрытый тег «висит» слишком долго — удаляем открывающий.
            removals.append((open_start, open_end))
        else:
            tail_parts.append(f"</{name}>")

    pieces: list[str] = []
    last = 0
    for remove_start, remove_end in sorted(removals):
        if remove_start < last:
            remove_start = last
        if remove_end <= remove_start:
            continue
        pieces.append(text[last:remove_start])
        last = remove_end
    pieces.append(text[last:])

    return "".join(pieces) + "".join(tail_parts)


# ----------------------------------------------------------------------
# Нарезка длинных сообщений
# ----------------------------------------------------------------------
# Ограничение Telegram на длину одного сообщения (берём с запасом).
MAX_MESSAGE_LENGTH = 4000


def _split_long_text(text: str, max_length: int = MAX_MESSAGE_LENGTH) -> list[str]:
    """Режет текст на части длиной не более max_length.

    Приоритет точек разреза: перевод строки → пробел → жёсткая нарезка.
    Разрез не попадает внутрь HTML-тега ``<...>``: если граница оказалась
    между ``<`` и ``>``, она сдвигается к началу тега (иначе Telegram
    отклонит разметку этой части).

    Args:
        text: Исходный текст (может содержать HTML-разметку).
        max_length: Максимальная длина одной части в символах.

    Returns:
        Список непустых частей. Для короткого текста — ``[text]``.
    """
    if max_length <= 0:
        raise ValueError("max_length должен быть положительным")
    if len(text) <= max_length:
        return [text]

    parts: list[str] = []
    remaining = text

    while len(remaining) > max_length:
        # 1. Мягкая граница: сначала перевод строки, затем пробел.
        split_idx = remaining.rfind("\n", 0, max_length)
        if split_idx <= 0:
            split_idx = remaining.rfind(" ", 0, max_length)
        if split_idx <= 0:
            # 2. Жёсткая нарезка: подходящих пробелов нет.
            split_idx = max_length

        # 3. Не разрываем HTML-тег.
        candidate = split_idx
        lt_pos = remaining.rfind("<", 0, split_idx)
        if lt_pos != -1:
            gt_pos = remaining.find(">", lt_pos)
            if gt_pos == -1 or gt_pos >= split_idx:
                candidate = lt_pos
                while candidate > 0 and remaining[candidate - 1] in " \n\t\r":
                    candidate -= 1
                if candidate <= 0:
                    # Тег начинается с первого символа — режем жёстко.
                    candidate = split_idx

        parts.append(remaining[:candidate])
        remaining = remaining[candidate:].lstrip()
        if not remaining:
            break

    if remaining:
        parts.append(remaining)
    return parts


# ----------------------------------------------------------------------
# Константы
# ----------------------------------------------------------------------
# Служебные команды, которые НЕ должны перехватываться регистрацией.
# ВНИМАНИЕ: /users сюда НЕ включён — он обрабатывается отдельным
# хэндлером с фильтром по env-админам, а для остальных ловится
# handle_users_forbidden (тоже отдельным хэндлером).
SERVICE_COMMANDS = {
    "/start", "/help", "/stop", "/history", "/compact",
    "/tokens", "/clear", "/settings", "/db", "/model",
    "/models", "/sql", "/faq", "/feedback", "/errors",
    "/remember", "/memory", "/forget", "/reset",
}

# Сколько ролей показывать на одной странице (3 ряда по 2)
ROLES_PER_PAGE = 6

# Сколько пользователей на странице в /users
USERS_PER_PAGE = 10

# Показывать ли роль "admin" в списке выбора.
SHOW_ADMIN_ROLE = False

# Максимальная длина описания роли в тексте сообщения
ROLE_DESC_MAX_LEN = 200

# Сколько значений ограничения показывать на одной странице экрана выбора
# (4 ряда по 2). Значения с длинными названиями не ломают клавиатуру.
RES_VALUES_PER_PAGE = 8


# ----------------------------------------------------------------------
# FSM-состояния
# ----------------------------------------------------------------------
class RegistrationState(StatesGroup):
    """Состояния FSM для процесса регистрации пользователя."""

    waiting_for_name = State()
    waiting_for_department = State()
    waiting_for_purpose = State()


class ApprovalState(StatesGroup):
    """Состояние выбора ролей при одобрении заявки."""

    choosing_roles = State()


class AdminState(StatesGroup):
    """Состояния FSM для админ-панели /users."""

    browsing_users = State()
    viewing_user = State()
    editing_roles = State()
    editing_restrictions = State()


class MemoryState(StatesGroup):
    """Состояния FSM для редактирования долгосрочной памяти."""

    editing = State()
    adding = State()


class FeedbackState(StatesGroup):
    """FSM-состояние ввода комментария к оценке ответа (после 👍/👎)."""

    commenting = State()


def _feedback_done_markup(turn_uid: int, user_id: str) -> dict:
    """Клавиатура после оценки: «✅ Оценено» (no-op) + «💬 Комментарий».

    Заменяет клавиатуру «👍 / 👎» через edit_reply_markup. Во «✅ Оценено»
    зашит user_id автора оценки — хэндлер-заглушка (rated_*) не даёт
    нажатию висеть без ответа Telegram.

    Args:
        turn_uid: uid оценённого хода (18-значный bigint).
        user_id: ID автора оценки.

    Returns:
        dict-клавиатура Telegram.
    """
    return {"inline_keyboard": [[
        {"text": "✅ Оценено", "callback_data": f"rated_{user_id}_{turn_uid}"},
        {
            "text": "💬 Комментарий",
            "callback_data": f"fb_comment_{user_id}_{turn_uid}",
        },
    ]]}


class TelegramAdapter(BaseChatInterface):
    """Адаптер Telegram на базе aiogram 3."""

    def __init__(self, engine: RepdixEngine) -> None:
        """Инициализация адаптера: Bot, Dispatcher, UserManager, лимиты
        троттлинга статусов и приёма изображений."""
        self.engine = engine
        self.bot = Bot(token=os.environ["TELEGRAM_TOKEN"])
        self.dp = Dispatcher()
        self.user_manager = engine.user_manager
        # Идентичность бота (@username из getMe()): проставляется в
        # ChatMessage.bot_id и пишется в телеметрию (turns.bot_id) — при
        # нескольких ботах на общей БД ходы атрибутируются конкретному боту.
        # Заполняется в start() (см. _ensure_bot_identity); до успеха None.
        self.bot_username: str | None = None
        # Моотоническая метка последней попытки getMe (ограничитель
        # повторных попыток при временном сбое сети).
        self._bot_identity_retry_at: float = 0.0

        # Троттлинг промежуточных статусов Chain of Thought: не чаще, чем
        # раз в STATUS_MIN_INTERVAL_SEC секунд на пользователя. Дефолт 10 —
        # как в README 5.2 (ранее в коде стояло 19 без объяснения).
        self._last_status_sent_at: dict[str, float] = {}
        self._status_min_interval_sec: float = float(
            os.environ.get("STATUS_MIN_INTERVAL_SEC") or "10"
        )

        # Лимит размера принимаемого изображения (байты). Telegram отдаёт
        # фото до 10 МБ, base64 увеличивает размер примерно на треть.
        try:
            self.max_image_bytes = max(
                1,
                int(
                    os.environ.get("MAX_IMAGE_BYTES")
                    or str(10 * 1024 * 1024)
                ),
            )
        except (TypeError, ValueError):
            logger.warning(
                "Некорректное значение MAX_IMAGE_BYTES=%r, использую 10485760",
                os.environ.get("MAX_IMAGE_BYTES"),
            )
            self.max_image_bytes = 10 * 1024 * 1024

    # ------------------------------------------------------------------
    # Env-админы (для /users и меню)
    # ------------------------------------------------------------------
    def _env_admin_ids(self) -> set[int]:
        """Возвращает set[int] ID админов из ADMIN_USERS.

        Невалидные (не цифры) ID пропускаются с предупреждением.
        """
        result: set[int] = set()
        for a in self.user_manager.admins:
            try:
                result.add(int(str(a).strip()))
            except (TypeError, ValueError):
                logger.warning("ADMIN_USERS: невалидный ID %r, пропущен", a)
        return result

    async def _refresh_admin_commands(self) -> None:
        """Устанавливает меню команд: базовое — всем, расширенное — env-админам."""
        public_commands = [
            BotCommand(command="start", description="Начать работу / регистрация"),
            BotCommand(command="help", description="Справка по командам"),
            BotCommand(command="stop", description="Остановить текущий анализ"),
            BotCommand(command="history", description="История диалога"),
            BotCommand(command="compact", description="Сжать историю"),
            BotCommand(command="tokens", description="Расход токенов контекста"),
            BotCommand(command="clear", description="Очистить историю"),
            BotCommand(command="settings", description="Настройки и доступные данные"),
            BotCommand(command="remember", description="Запомнить факт"),
            BotCommand(command="memory", description="Что я помню"),
            BotCommand(command="forget", description="Удалить факт из памяти"),
            BotCommand(command="reset", description="Сбросить историю и память"),
        ]
        admin_commands = public_commands + [
            BotCommand(command="users", description="Пользователи и доступы"),
        ]

        # 1. Базовый набор для всех
        try:
            await self.bot.set_my_commands(public_commands)
        except Exception as e:
            logger.error("Не удалось установить базовое меню команд: %s", e)

        # 2. Расширенный набор — только для env-админов
        for admin_id in await asyncio.to_thread(self._env_admin_ids):
            try:
                await self.bot.set_my_commands(
                    admin_commands,
                    scope=BotCommandScopeChat(chat_id=admin_id),
                )
            except Exception as e:
                # Telegram возвращает ошибку, если бот не может установить
                # команды для конкретного чата (например, пользователь
                # ещё не начинал диалог с ботом).
                logger.warning(
                    "Не удалось установить admin-меню для %s: %s", admin_id, e,
                )

    # ------------------------------------------------------------------
    # Запуск
    # ------------------------------------------------------------------
    async def _ensure_bot_identity(self) -> None:
        """Получает @username бота для телеметрии (turns.bot_id).

        Вызывается при start() и перед обработкой каждого сообщения, пока
        идентичность не получена. При ошибке (временный сбой сети/DNS)
        повторяется не чаще раза в 60 секунд; до успеха bot_id остаётся
        NULL — ходы не теряются, лишь не атрибутируются боту.
        """
        if self.bot_username is not None:
            return
        now = time.monotonic()
        if now - self._bot_identity_retry_at < 60.0:
            return
        self._bot_identity_retry_at = now
        try:
            me = await self.bot.get_me()
            self.bot_username = me.username
            logger.info("Telegram bot identity: @%s", self.bot_username)
        except Exception as e:
            logger.warning(
                "getMe не удался — bot_id в телеметрии пока NULL: %s", e
            )

    async def start(self) -> None:
        """Регистрация хэндлеров и запуск polling."""

        # Идентичность бота для телеметрии (turns.bot_id); при сбое —
        # повтор на следующих сообщениях (см. _ensure_bot_identity).
        await self._ensure_bot_identity()

        # Меню команд: базовое всем, расширенное env-админам
        await self._refresh_admin_commands()

        # --- Служебные команды ---
        self.dp.message.register(self.handle_start_or_unknown, Command("start"))
        self.dp.message.register(self.handle_stop, Command("stop"))

        # --- /users: только env-админы ---
        env_admin_ids = await asyncio.to_thread(self._env_admin_ids)
        self.dp.message.register(
            self.handle_users_command,
            Command("users"),
            F.from_user.id.in_(env_admin_ids) if env_admin_ids else F.from_user.id.in_(set()),
        )
        # Fallback: все остальные (не env-админы) при попытке /users
        self.dp.message.register(
            self.handle_users_forbidden,
            Command("users"),
        )

        # --- Callback: модерация (approve / reject / reset) ---
        self.dp.callback_query.register(
            self.handle_approval,
            F.data.startswith("approve_")
            | F.data.startswith("reject_")
            | F.data.startswith("reset_"),
        )

        # --- Callback: выбор ролей при одобрении ---
        self.dp.callback_query.register(
            self.handle_role_choice,
            ApprovalState.choosing_roles,
            F.data.startswith("arole_"),
        )
        self.dp.callback_query.register(
            self.handle_role_stale,
            F.data.startswith("arole_"),
        )

        # --- Callback: админ-панель ---
        self.dp.callback_query.register(
            self.handle_admin_callback,
            F.data.startswith("adm_"),
        )

        # --- Callback: долгосрочная память ---
        self.dp.callback_query.register(
            self.handle_memory_callback,
            F.data.startswith("mem_"),
        )

        # --- Callback: оценка ответов (rate_* / rated_* / fb_comment_*) ---
        self.dp.callback_query.register(
            self.handle_feedback_callback,
            F.data.startswith("rate_")
            | F.data.startswith("rated_")
            | F.data.startswith("fb_comment_"),
        )

        # --- FSM-регистрация ---
        self.dp.message.register(self.process_name, RegistrationState.waiting_for_name)
        self.dp.message.register(self.process_department, RegistrationState.waiting_for_department)
        self.dp.message.register(self.process_purpose, RegistrationState.waiting_for_purpose)

        # --- FSM-память (ввод нового / изменённого факта) ---
        self.dp.message.register(self.process_memory_edit, MemoryState.editing)
        self.dp.message.register(self.process_memory_add, MemoryState.adding)

        # --- FSM-комментарий к оценке ответа ---
        self.dp.message.register(
            self.process_feedback_comment, FeedbackState.commenting,
        )

        # --- Изображения (ДО handle_non_text: у него фильтр ~F.text) ---
        self.dp.message.register(self.handle_photo, F.photo)

        # --- Не-текстовые сообщения ---
        self.dp.message.register(self.handle_non_text, ~F.text)

        # --- Обычные текстовые сообщения (в самом конце) ---
        self.dp.message.register(self.handle_message, F.text)

        await self.dp.start_polling(self.bot)

    # ------------------------------------------------------------------
    # /start и обработка незнакомых пользователей
    # ------------------------------------------------------------------
    async def handle_start_or_unknown(self, message: types.Message, state: FSMContext | None) -> None:
        """Обработка команды /start и незнакомых сообщений с проверкой доступа."""
        user_id = str(message.from_user.id)

        is_admin = await asyncio.to_thread(self.user_manager.is_admin, user_id)
        is_active = False
        if not is_admin:
            is_active = await asyncio.to_thread(
                self.user_manager.is_user_active, user_id
            )
        if is_admin or is_active:
            tg_name = message.from_user.full_name
            tg_username = message.from_user.username or ""
            try:
                await self.user_manager.update_user_profile(user_id, tg_username, tg_name)
            except Exception as e:
                logger.warning("Не удалось обновить профиль %s: %s", user_id, e)

        if is_admin:
            await message.answer(
                "👑 Привет, Администратор! Я ваш AI-аналитик: спросите, "
                "что происходит с продажами, выручкой или клиентами, — "
                "разберусь в данных и подскажу, что делать.\n"
                f"Версия: {APP_VERSION}"
            )
            if state is not None:
                await state.clear()
            return

        if is_active:
            await message.answer(
                "👋 С возвращением! Задайте вопрос о данных своими словами — "
                "я разберусь и подготовлю выводы.\n"
                f"Версия: {APP_VERSION}"
            )
            if state is not None:
                await state.clear()
            return

        if await asyncio.to_thread(self.user_manager.get_user, user_id):
            await message.answer(
                "⏳ Ваша заявка на рассмотрении у администратора. "
                "Мы сообщим, когда доступ откроют.\n"
                f"Версия: {APP_VERSION}"
            )
            if state is not None:
                await state.clear()
            return

        await message.answer(
            "👋 Привет! Я AI-аналитик — помогу разобраться в ваших данных "
            "и ответить на вопросы о показателях. Чтобы открыть доступ, "
            "расскажите немного о себе.\n\n"
            f"Версия: {APP_VERSION}\n\n"
            "Напишите ваше **ФИО**:",
            parse_mode=None,
        )
        if state is not None:
            await state.set_state(RegistrationState.waiting_for_name)

    # ------------------------------------------------------------------
    # /stop
    # ------------------------------------------------------------------
    async def handle_stop(self, message: types.Message,
                          state: FSMContext) -> None:
        """Отмена текущей задачи анализа пользователя командой /stop.

        Дополнительно отменяет FSM-ввод комментария к оценке: /stop
        зарегистрирован раньше FSM-хэндлеров, но без сброса состояния
        следующий текст пользователя был бы принят за комментарий.
        """
        user_id = str(message.from_user.id)
        current_state = await state.get_state()
        if current_state == FeedbackState.commenting.state:
            await state.clear()
            await message.answer("💬 Ввод комментария отменён.")
        session_state = self.engine.sessions.peek(user_id)

        if session_state is None:
            await message.answer("Нет активного анализа. Нечего останавливать.")
            return

        if session_state.current_task and not session_state.current_task.done():
            session_state.current_task.cancel()
            logger.info("Пользователь %s прервал анализ командой /stop", user_id)
        else:
            await message.answer("Нет активного анализа. Нечего останавливать.")

    # ------------------------------------------------------------------
    # FSM-регистрация
    # ------------------------------------------------------------------
    async def process_name(self, message: types.Message, state: FSMContext) -> None:
        """FSM-шаг регистрации: приём ФИО (минимум два слова), переход к отделу."""
        name = (message.text or "").strip()
        if len(name.split()) < 2:
            await message.answer("⚠️ Пожалуйста, укажите вашу настоящую Фамилию и Имя (например: Иванов Иван).")
            return
        await state.update_data(full_name=name)
        await message.answer(
            "Отлично. Теперь напишите ваш **Отдел / Должность**:",
            parse_mode=None,
        )
        await state.set_state(RegistrationState.waiting_for_department)

    async def process_department(self, message: types.Message, state: FSMContext) -> None:
        """FSM-шаг регистрации: приём отдела/должности, переход к цели."""
        dep = (message.text or "").strip()
        if len(dep) < 2:
            await message.answer("⚠️ Пожалуйста, укажите ваш отдел (например: Отдел продаж).")
            return
        await state.update_data(department=dep)
        await message.answer(
            "И последнее. Опишите **зачем** вам нужен доступ "
            "(например: 'анализирую продажи и выручку по филиалам'):",
            parse_mode=None,
        )
        await state.set_state(RegistrationState.waiting_for_purpose)

    async def process_purpose(self, message: types.Message, state: FSMContext) -> None:
        """FSM-шаг регистрации: приём цели доступа (минимум 5 символов),
        создание заявки на рассмотрение."""
        purpose = (message.text or "").strip()
        if len(purpose) < 5:
            await message.answer("⚠️ Пожалуйста, опишите цель подробнее (минимум 5 символов).")
            return

        data = await state.get_data()
        user_id = str(message.from_user.id)

        try:
            await self.user_manager.add_user(
                user_id=user_id,
                username=message.from_user.username or "",
                full_name=data.get("full_name", ""),
                department=data.get("department", ""),
                purpose=purpose,
            )
        except Exception as e:
            logger.exception("Ошибка сохранения заявки %s", user_id)
            await message.answer("⚠️ Не удалось сохранить заявку. Попробуйте позже.")
            await state.clear()
            return

        await state.clear()
        await message.answer("✅ Заявка отправлена администраторам. Ожидайте подтверждения.")

        if not self.user_manager.admins:
            logger.warning(
                "ADMIN_USERS пуст — заявка от %s никому не отправлена. "
                "Настройте ADMIN_USERS в .env.", user_id,
            )
            return

        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(text="✅ Одобрить", callback_data=f"approve_{user_id}"),
                    InlineKeyboardButton(text="❌ Отклонить", callback_data=f"reject_{user_id}"),
                ]
            ]
        )

        admin_text = (
            f"🔔 <b>Новая заявка на доступ</b>\n\n"
            f"ID: <code>{html.escape(user_id)}</code>\n"
            f"Username: @{html.escape(message.from_user.username or 'нет')}\n"
            f"ФИО: {html.escape(data.get('full_name', ''))}\n"
            f"Отдел: {html.escape(data.get('department', ''))}\n"
            f"Цель: {html.escape(purpose)}"
        )

        for admin_id in self.user_manager.admins:
            try:
                await self.bot.send_message(
                    chat_id=int(admin_id),
                    text=admin_text,
                    reply_markup=kb,
                    parse_mode="HTML",
                )
            except Exception as e:
                logger.error("Не удалось отправить сообщение админу %s: %s", admin_id, e)

    # ------------------------------------------------------------------
    # Загрузка ролей из config/roles.yaml
    # ------------------------------------------------------------------
    def _load_roles(self) -> list[dict]:
        """Загружает роли из config/roles.yaml."""
        try:
            with open("config/roles.yaml", "r", encoding="utf-8") as f:
                data = yaml.safe_load(f) or {}
            roles_dict = data.get("roles", {}) or {}
        except FileNotFoundError:
            logger.warning("config/roles.yaml не найден")
            return []
        except yaml.YAMLError as e:
            logger.error("Ошибка парсинга roles.yaml: %s", e)
            return []
        except Exception as e:
            logger.error("Не удалось загрузить roles.yaml: %s", e)
            return []

        result: list[dict] = []
        for name, conf in roles_dict.items():
            if not isinstance(conf, dict):
                continue
            name_str = str(name).strip()
            if not name_str:
                continue
            if name_str == "admin" and not SHOW_ADMIN_ROLE:
                continue
            desc = str(conf.get("description", "") or "").strip()
            result.append({"name": name_str, "description": desc})

        priority = {"viewer": 0}
        result.sort(key=lambda r: (priority.get(r["name"], 10), r["name"].lower()))
        return result

    # ------------------------------------------------------------------
    # Универсальная клавиатура ролей (одобрение + админка)
    # ------------------------------------------------------------------
    def _build_roles_keyboard(
        self,
        roles: list[dict],
        selected: set[int],
        page: int,
        total_pages: int,
        prefix: str = "arole_",
        done_label: str = "💾 Применить",
        cancel_label: str = "🚫 Отмена",
        show_restrictions: bool = False,
    ) -> InlineKeyboardMarkup:
        """Строит клавиатуру с чек-боксами для выбора ролей."""
        rows: list[list[InlineKeyboardButton]] = []

        start = page * ROLES_PER_PAGE
        end = min(start + ROLES_PER_PAGE, len(roles))

        current_row: list[InlineKeyboardButton] = []
        for idx in range(start, end):
            role = roles[idx]
            check = "☑" if idx in selected else "☐"
            label = role["name"]
            if len(label) > 30:
                label = label[:27] + "..."
            current_row.append(InlineKeyboardButton(
                text=f"{check} {label}",
                callback_data=f"{prefix}toggle_{idx}",
            ))
            if len(current_row) == 2:
                rows.append(current_row)
                current_row = []
        if current_row:
            rows.append(current_row)

        if total_pages > 1:
            nav: list[InlineKeyboardButton] = []
            if page > 0:
                nav.append(InlineKeyboardButton(
                    text="◀", callback_data=f"{prefix}page_{page - 1}",
                ))
            nav.append(InlineKeyboardButton(
                text=f"{page + 1}/{total_pages}", callback_data=f"{prefix}noop",
            ))
            if page < total_pages - 1:
                nav.append(InlineKeyboardButton(
                    text="▶", callback_data=f"{prefix}page_{page + 1}",
                ))
            rows.append(nav)

        rows.append([
            InlineKeyboardButton(text="✅ Все на стр.", callback_data=f"{prefix}all"),
            InlineKeyboardButton(text="❌ Снять на стр.", callback_data=f"{prefix}none"),
        ])

        if show_restrictions:
            rows.append([
                InlineKeyboardButton(
                    text="🔒 Ограничения данных",
                    callback_data=f"{prefix}restrictions",
                ),
            ])

        rows.append([
            InlineKeyboardButton(text=done_label, callback_data=f"{prefix}done"),
            InlineKeyboardButton(text=cancel_label, callback_data=f"{prefix}cancel"),
        ])

        return InlineKeyboardMarkup(inline_keyboard=rows)

    # ------------------------------------------------------------------
    # Универсальный текст экрана ролей
    # ------------------------------------------------------------------
    def _render_roles_message(
        self,
        user_data: dict,
        roles: list[dict],
        selected: set[int],
        page: int,
        total_pages: int,
        title: str = "🔔 <b>Одобрение заявки</b>",
        show_purpose: bool = True,
        show_status: bool = False,
        footer: str = "",
    ) -> str:
        """Формирует текст экрана выбора ролей."""
        uid = html.escape(str(user_data.get("id", "—")))
        full_name = html.escape(str(user_data.get("full_name", "—")))
        department = html.escape(str(user_data.get("department", "—")))

        lines = [title + "\n", f"ID: <code>{uid}</code>", f"ФИО: {full_name}"]

        if show_purpose:
            purpose = html.escape(str(user_data.get("purpose", "—"))[:300])
            lines.append(f"Отдел: {department}")
            lines.append(f"Цель: {purpose}\n")
        else:
            lines.append(f"Отдел: {department}")

        if show_status:
            is_active = bool(user_data.get("is_active"))
            status = "✅ активен" if is_active else "⏸ заблокирован"
            lines.append(f"Статус: {status}")

        lines.append("")

        if not roles:
            lines.append("⚠️ В <code>config/roles.yaml</code> нет ролей.")
            return "\n".join(lines)

        start = page * ROLES_PER_PAGE
        end = min(start + ROLES_PER_PAGE, len(roles))

        lines.append(f"<b>Роли (стр. {page + 1}/{total_pages}):</b>")
        for idx in range(start, end):
            role = roles[idx]
            check = "☑" if idx in selected else "☐"
            name = html.escape(role["name"])
            desc_raw = role.get("description", "")
            desc = html.escape(desc_raw[:ROLE_DESC_MAX_LEN])
            if len(desc_raw) > ROLE_DESC_MAX_LEN:
                desc += "…"
            if desc:
                lines.append(f"{check} <b>{name}</b> — {desc}")
            else:
                lines.append(f"{check} <b>{name}</b>")

        lines.append(f"\n<b>Выбрано: {len(selected)}</b>")
        if footer:
            lines.append(footer)
        return "\n".join(lines)

    # ------------------------------------------------------------------
    # UI ограничений данных (мастер одобрения + админ-панель /users)
    #
    # Поля, описания и допустимые значения — из локального конфига
    # config/restrictions.yaml (restrictions_config.load_restrictions);
    # в коде адаптера поля-ограничения не хардкодятся. Клавиатуры отдают
    # ИНДЕКСЫ полей/значений: callback_data ограничен 64 байтами Telegram.
    # ------------------------------------------------------------------
    @staticmethod
    def _extract_restrictions(user_data: dict) -> dict[str, list[str]]:
        """Извлечь чистые meta.restrictions пользователя из его карточки.

        Args:
            user_data: запись пользователя (dict из users.yaml).

        Returns:
            Dict {поле: [непустые значения]}; пустой dict — ограничений нет.
        """
        meta = user_data.get("meta")
        if not isinstance(meta, dict):
            return {}
        raw = meta.get("restrictions")
        if not isinstance(raw, dict):
            return {}
        result: dict[str, list[str]] = {}
        for key, values in raw.items():
            if not isinstance(values, list):
                continue
            cleaned = [str(v) for v in values if str(v).strip()]
            if cleaned:
                result[str(key)] = cleaned
        return result

    def _prepare_res_fields(
        self, user_data: dict,
    ) -> tuple[list[dict], dict[str, list[str]]]:
        """Снимок полей-ограничений + начальные выбранные значения.

        Снимок нужен для FSM: индексы в callback'ах не должны «съезжать»
        при горячей подмене конфига посреди сессии. Поля, уже выданные
        пользователю (meta.restrictions), но отсутствующие в текущем
        конфиге, добавляются псевдозаписями — чтобы админ видел и мог
        снять их, а не потерял при сохранении (fail-closed: сохранение
        не должно расширять доступ молча). Для полей из конфига в
        значения дописываются текущие значения пользователя, которых
        нет в конфиге (по той же причине).

        Args:
            user_data: запись пользователя (dict из users.yaml).

        Returns:
            (fields, selected):
              - fields: список {field, description, values} (JSON-безопасно);
              - selected: {поле: [значения]} — копия текущих ограничений.
        """
        config = load_restrictions()
        fields: list[dict] = [
            {
                "field": f.field,
                "description": f.description,
                "values": list(f.values),
            }
            for f in config.fields
        ]

        existing = self._extract_restrictions(user_data)

        known = {str(f["field"]) for f in fields}
        for name in existing:
            if name not in known:
                fields.append({
                    "field": name,
                    "description": f"{name} (нет в restrictions.yaml)",
                    "values": list(existing[name]),
                })

        for f in fields:
            have = set(f["values"])
            for value in existing.get(str(f["field"]), []):
                if value not in have:
                    f["values"].append(value)
                    have.add(value)

        selected: dict[str, list[str]] = {
            name: list(values) for name, values in existing.items()
        }
        return fields, selected

    @staticmethod
    def _res_desc_map() -> dict[str, str]:
        """Сопоставление поле → описание из config/restrictions.yaml.

        Returns:
            Dict {имя поля: описание}; описание пустое — имя поля.
            Поля не из конфига в карте отсутствуют (вызывающий сам
            подставляет имя поля при форматировании).
        """
        return {
            f.field: (f.description or f.field)
            for f in load_restrictions().fields
        }

    @staticmethod
    def _format_res_pairs(
        restrictions: dict[str, list[str]],
        desc_map: dict[str, str],
        max_values: int | None = None,
    ) -> str:
        """Отформатировать ограничения как «описание: значение, значение».

        Args:
            restrictions: Dict {поле: [значения]}.
            desc_map: поле → описание (нет в карте — используется имя поля).
            max_values: кап числа значений на поле (None — без капа);
                переполнение показывается как «…(+N)».

        Returns:
            Пары, соединённые «; »; пустые ограничения — пустая строка.
            Все значения HTML-экранированы.
        """
        parts: list[str] = []
        for field in sorted(restrictions):
            values = restrictions[field] or []
            if not values:
                continue
            description = desc_map.get(field) or field
            if max_values is not None:
                shown = ", ".join(str(v) for v in values[:max_values])
                if len(values) > max_values:
                    shown += f" …(+{len(values) - max_values})"
            else:
                shown = ", ".join(str(v) for v in values)
            parts.append(f"{html.escape(description)}: {html.escape(shown)}")
        return "; ".join(parts)

    def _res_header(self, user_data: dict, approval: bool) -> str:
        """Заголовок экрана ограничений для мастера одобрения / админки."""
        name = str(
            user_data.get("full_name")
            or user_data.get("username")
            or user_data.get("id")
            or "—"
        )
        if approval:
            return (
                "🔒 <b>Ограничения данных</b> — одобрение заявки: "
                f"{html.escape(name)}"
            )
        return f"🔒 <b>Ограничения данных</b> — {html.escape(name)}"

    def _render_res_overview(
        self,
        fields: list[dict],
        selected: dict[str, list[str]],
        header: str = "",
    ) -> str:
        """Текст экрана-обзора полей-ограничений (HTML)."""
        lines: list[str] = []
        if header:
            lines.append(header + "\n")

        lines.append("<b>Поля-ограничения</b> (коснитесь поля, чтобы выбрать значения):")
        if not fields:
            lines.append("⚠️ В <code>config/restrictions.yaml</code> нет полей.")
            return "\n".join(lines)

        for i, field in enumerate(fields, 1):
            name = str(field.get("field") or "")
            description = str(field.get("description") or name or "—")
            values = selected.get(name) or []
            if values:
                shown = ", ".join(html.escape(str(v)) for v in values[:5])
                if len(values) > 5:
                    shown += f" …(+{len(values) - 5})"
                chosen = f"Выбрано: {len(values)} — {shown}"
            else:
                chosen = "Без ограничения (любые значения)"
            lines.append(f"{i}. <b>{html.escape(description)}</b> (<code>{html.escape(name)}</code>)")
            lines.append(f"   {chosen}")

        lines.append("\nПустые ограничения = полный доступ к данным.")
        return "\n".join(lines)

    def _render_res_values(
        self,
        fields: list[dict],
        selected: dict[str, list[str]],
        field_idx: int,
        page: int,
        header: str = "",
    ) -> str:
        """Текст экрана выбора значений одного поля-ограничения (HTML)."""
        if not (0 <= field_idx < len(fields)):
            return "⚠️ Поле не найдено."

        field = fields[field_idx]
        name = str(field.get("field") or "")
        description = str(field.get("description") or name or "—")
        values = field.get("values") or []

        lines: list[str] = []
        if header:
            lines.append(header + "\n")
        lines.append(
            f"<b>{html.escape(description)}</b> "
            f"(<code>{html.escape(name)}</code>)"
        )

        if not values:
            lines.append("⚠️ Для поля нет предустановленных значений.")
            return "\n".join(lines)

        total_pages = max(1, (len(values) + RES_VALUES_PER_PAGE - 1) // RES_VALUES_PER_PAGE)
        page = max(0, min(page, total_pages - 1))
        start = page * RES_VALUES_PER_PAGE
        end = min(start + RES_VALUES_PER_PAGE, len(values))

        chosen_values = set(selected.get(name) or [])
        lines.append(f"Значения (стр. {page + 1}/{total_pages}):")
        for vi in range(start, end):
            value = str(values[vi])
            check = "☑" if value in chosen_values else "☐"
            lines.append(f"{check} {html.escape(value)}")

        lines.append(f"\nВыбрано для поля: {len(chosen_values)}")
        return "\n".join(lines)

    def _build_res_overview_keyboard(
        self,
        fields: list[dict],
        prefix: str,
        done_label: str = "💾 Применить",
        cancel_label: str | None = None,
    ) -> InlineKeyboardMarkup:
        """Клавиатура экрана-обзора: кнопки полей + сброс/применить/отмена.

        Args:
            fields: Снимок полей-ограничений (list of {field, description, values}).
            prefix: Префикс callback'ов, завершён подчёркиванием
                ("arole_r_" / "adm_res_").
            done_label: Подпись кнопки «Применить»/«Сохранить»;
                None — кнопку не добавлять.
            cancel_label: Подпись кнопки «Отмена»; None — не добавлять.
        """
        rows: list[list[InlineKeyboardButton]] = []

        for i, field in enumerate(fields):
            description = str(field.get("description") or field.get("field") or "—")
            if len(description) > 40:
                description = description[:37] + "…"
            rows.append([
                InlineKeyboardButton(
                    text=f"{i + 1}. {description}",
                    callback_data=f"{prefix}open_{i}",
                ),
            ])

        bottom: list[InlineKeyboardButton] = [
            InlineKeyboardButton(text="🗑 Снять все", callback_data=f"{prefix}clear"),
        ]
        if done_label:
            bottom.append(
                InlineKeyboardButton(text=done_label, callback_data=f"{prefix}done"),
            )
        if cancel_label:
            bottom.append(
                InlineKeyboardButton(text=cancel_label, callback_data=f"{prefix}cancel"),
            )
        rows.append(bottom)

        return InlineKeyboardMarkup(inline_keyboard=rows)

    def _build_res_values_keyboard(
        self,
        fields: list[dict],
        selected: dict[str, list[str]],
        field_idx: int,
        page: int,
        total_pages: int,
        prefix: str,
        done_label: str | None = None,
    ) -> InlineKeyboardMarkup:
        """Клавиатура выбора значений поля: чек-боксы + пагинация + назад/сохранить.

        Args:
            fields: Снимок полей-ограничений (list of {field, description, values}).
            selected: Текущий выбор {поле: [значения]}.
            field_idx: Индекс редактируемого поля в fields.
            page: Текущая страница значений (0-based).
            total_pages: Всего страниц значений.
            prefix: Префикс callback'ов, завершён подчёркиванием
                ("arole_r_" / "adm_res_").
            done_label: Подпись кнопки сохранения/применения прямо с
                экрана значений; None — кнопку не добавлять.
        """
        if not (0 <= field_idx < len(fields)):
            return InlineKeyboardMarkup(inline_keyboard=[])

        field = fields[field_idx]
        name = str(field.get("field") or "")
        values = field.get("values") or []
        chosen_values = set(selected.get(name) or [])

        rows: list[list[InlineKeyboardButton]] = []
        start = page * RES_VALUES_PER_PAGE
        end = min(start + RES_VALUES_PER_PAGE, len(values))

        current_row: list[InlineKeyboardButton] = []
        for vi in range(start, end):
            value = str(values[vi])
            check = "☑" if value in chosen_values else "☐"
            label = value[:30] + "…" if len(value) > 31 else value
            current_row.append(
                InlineKeyboardButton(
                    text=f"{check} {label}",
                    callback_data=f"{prefix}v_{field_idx}_{vi}",
                )
            )
            if len(current_row) == 2:
                rows.append(current_row)
                current_row = []
        if current_row:
            rows.append(current_row)

        if values:
            rows.append([
                InlineKeyboardButton(
                    text="✅ Все на стр.",
                    callback_data=f"{prefix}all_{field_idx}",
                ),
                InlineKeyboardButton(
                    text="❌ Снять на стр.",
                    callback_data=f"{prefix}none_{field_idx}",
                ),
            ])

        if total_pages > 1:
            nav: list[InlineKeyboardButton] = []
            if page > 0:
                nav.append(
                    InlineKeyboardButton(
                        text="◀", callback_data=f"{prefix}p_{field_idx}_{page - 1}",
                    )
                )
            nav.append(
                InlineKeyboardButton(
                    text=f"{page + 1}/{total_pages}", callback_data=f"{prefix}noop",
                )
            )
            if page < total_pages - 1:
                nav.append(
                    InlineKeyboardButton(
                        text="▶", callback_data=f"{prefix}p_{field_idx}_{page + 1}",
                    )
                )
            rows.append(nav)

        bottom_row: list[InlineKeyboardButton] = [
            InlineKeyboardButton(text="◀ К полям", callback_data=f"{prefix}ov"),
        ]
        if done_label:
            bottom_row.append(
                InlineKeyboardButton(text=done_label, callback_data=f"{prefix}done"),
            )
        rows.append(bottom_row)

        return InlineKeyboardMarkup(inline_keyboard=rows)

    def _res_footer(self, res_active: bool, res_selected: dict) -> str:
        """Строка-итог ограничений для экрана ролей (пустая — шаг не пройден)."""
        if not res_active:
            return ""
        cleaned = {
            name: values
            for name, values in (res_selected or {}).items()
            if values
        }
        if not cleaned:
            return "🔒 Ограничения данных: нет (полный доступ)"
        desc_map = self._res_desc_map()
        return "🔒 Ограничения данных: " + self._format_res_pairs(cleaned, desc_map)

    async def _rerender_roles_screen(
        self,
        callback: types.CallbackQuery,
        data: dict,
    ) -> None:
        """Перерисовать экран выбора ролей мастера одобрения (arole_*)."""
        try:
            roles: list[dict] = data.get("roles") or []
            selected: set[int] = set(data.get("selected", {0}))
            page: int = int(data.get("page", 0))
            total_pages: int = int(data.get("total_pages", 1))
            user_data: dict = data.get("user_data") or {}

            footer = self._res_footer(
                bool(data.get("res_active")),
                data.get("res_selected") or {},
            )
            text = self._render_roles_message(
                user_data, roles, selected, page, total_pages,
                footer=footer,
            )
            kb = self._build_roles_keyboard(
                roles, selected, page, total_pages,
                prefix="arole_",
                show_restrictions=bool(data.get("res_available")),
            )
            if callback.message:
                try:
                    await callback.message.edit_text(
                        text, parse_mode="HTML", reply_markup=kb,
                    )
                except Exception as e:
                    if "message is not modified" not in str(e).lower():
                        logger.warning("Не удалось перерисовать экран ролей: %s", e)
        except Exception as e:
            logger.error("Ошибка перерисовки экрана ролей: %s", e)

    # ------------------------------------------------------------------
    # Уведомление админов об одобрении заявки
    # ------------------------------------------------------------------
    def _admin_recipients(self, exclude_user_id: str) -> list[str]:
        """ID всех админов, кроме указанного.

        Получатели: env-админы (ADMIN_USERS) и пользователи users.yaml
        с ролью admin. Одобривший исключается — результат он уже видит
        на карточке заявки.

        Args:
            exclude_user_id: ID админа, выполнившего действие.

        Returns:
            Отсортированный список ID получателей (строки).
        """
        recipients = {str(a) for a in self.user_manager.admins}
        for u in self.user_manager.list_users(exclude_admins=False):
            if "admin" in (u.get("roles") or []):
                recipients.add(str(u.get("id")))
        recipients.discard(str(exclude_user_id))
        return sorted(recipients)

    @staticmethod
    def _approval_notice_text(
        approver_label: str,
        approver_id: str,
        target: dict,
        role_names: list[str],
        restrictions: dict[str, list[str]] | None = None,
    ) -> str:
        """Текст уведомления админам об одобрении заявки (HTML).

        Args:
            approver_label: Отображаемое имя одобрившего админа
                (@username или ФИО).
            approver_id: ID одобрившего админа.
            target: Данные одобренного пользователя
                (id/full_name/username/department).
            role_names: Роли, выданные при одобрении.
            restrictions: Ограничения данных, выданные при одобрении
                ({поле: [значения]}). None — строку не добавлять
                (обратная совместимость); пустой dict — «нет (полный доступ)».

        Returns:
            Текст сообщения для parse_mode="HTML".
        """
        full_name = str(target.get("full_name") or "").strip()
        username = str(target.get("username") or "").strip()
        if full_name:
            target_label = html.escape(full_name)
        elif username:
            target_label = "@" + html.escape(username)
        else:
            target_label = "—"

        roles_html = ", ".join(
            f"<code>{html.escape(r)}</code>" for r in role_names
        ) or "—"

        lines = [
            "🔔 <b>Заявка одобрена</b>",
            "",
            f"Кто одобрил: {html.escape(approver_label)}"
            f" (ID: <code>{html.escape(str(approver_id))}</code>)",
            f"Кого одобрили: {target_label}"
            f" (ID: <code>{html.escape(str(target.get('id', '—')))}</code>)",
        ]
        department = str(target.get("department") or "").strip()
        if department:
            lines.append(f"Отдел: {html.escape(department)}")
        lines.append(f"Выданные роли: {roles_html}")
        if restrictions is not None:
            desc_map = TelegramAdapter._res_desc_map()
            pairs = TelegramAdapter._format_res_pairs(
                restrictions, desc_map, max_values=5,
            )
            lines.append(
                "Ограничения данных: " + (pairs or "нет (полный доступ)")
            )
        return "\n".join(lines)

    async def _notify_admins_of_approval(
        self,
        approver_id: str,
        approver_label: str,
        target_user_id: str,
        role_names: list[str],
        restrictions: dict[str, list[str]] | None = None,
    ) -> None:
        """Уведомляет всех админов, кроме одобрившего, об одобрении заявки.

        Ошибка доставки каждому админу логируется отдельно и не влияет
        ни на результат одобрения, ни на уведомления остальных.

        Args:
            approver_id: ID админа, одобрившего заявку.
            approver_label: Отображаемое имя одобрившего админа.
            target_user_id: ID одобренного пользователя.
            role_names: Роли, выданные при одобрении.
            restrictions: Ограничения данных, выданные при одобрении;
                None — строку об ограничениях в уведомление не добавлять.
        """
        target = await asyncio.to_thread(
            self.user_manager.get_user, target_user_id
        ) or {
            "id": target_user_id,
        }
        text = self._approval_notice_text(
            approver_label, approver_id, target, role_names,
            restrictions=restrictions,
        )
        for admin_id in await asyncio.to_thread(
            self._admin_recipients, approver_id
        ):
            try:
                await self.bot.send_message(
                    chat_id=int(admin_id),
                    text=text,
                    parse_mode="HTML",
                )
            except Exception as e:
                logger.warning(
                    "Не удалось уведомить админа %s об одобрении %s: %s",
                    admin_id, target_user_id, e,
                )

    # ------------------------------------------------------------------
    # Модерация (approve / reject / reset) — доступна всем админам
    # ------------------------------------------------------------------
    async def handle_approval(self, callback: types.CallbackQuery, state: FSMContext) -> None:
        """Обработка кнопок одобрения/отклонения/сброса заявки.

        Доступно всем is_admin (env + YAML role=admin): модерация заявок —
        не то же самое, что админ-панель /users.
        """
        if not callback.data:
            await callback.answer("Некорректная кнопка.", show_alert=True)
            return

        try:
            action, user_id = callback.data.split("_", 1)
        except ValueError:
            await callback.answer("Некорректные данные кнопки.", show_alert=True)
            return

        if not await asyncio.to_thread(
            self.user_manager.is_admin, str(callback.from_user.id)
        ):
            await callback.answer("⛔ Только администраторы могут это делать.", show_alert=True)
            return

        user_data = await asyncio.to_thread(self.user_manager.get_user, user_id)

        if action == "approve":
            if not user_data:
                await callback.answer("Пользователь не найден.", show_alert=True)
                return
            if user_data.get("is_active"):
                await callback.answer("Пользователь уже одобрен.", show_alert=True)
                return

            roles = await asyncio.to_thread(self._load_roles)
            if not roles:
                await callback.answer(
                    "В config/roles.yaml нет ролей. Добавьте роли и попробуйте снова.",
                    show_alert=True,
                )
                return

            selected: set[int] = {0}
            total_pages = max(1, (len(roles) + ROLES_PER_PAGE - 1) // ROLES_PER_PAGE)

            # Кнопка «Ограничения данных» видна, если в конфиге есть поля
            # или у пользователя уже есть выданные ограничения (последние
            # можно посмотреть/снять, даже если конфиг пуст/сломан).
            res_available = (
                not load_restrictions().is_empty
                or bool(self._extract_restrictions(user_data))
            )

            await state.set_state(ApprovalState.choosing_roles)
            await state.update_data(
                target_user_id=user_id,
                roles=roles,
                selected=selected,
                page=0,
                total_pages=total_pages,
                user_data=user_data,
                res_available=res_available,
            )

            text = self._render_roles_message(user_data, roles, selected, 0, total_pages)
            kb = self._build_roles_keyboard(
                roles, selected, 0, total_pages,
                prefix="arole_",
                show_restrictions=res_available,
            )

            if callback.message:
                try:
                    await callback.message.edit_text(text, parse_mode="HTML", reply_markup=kb)
                except Exception as e:
                    logger.debug("edit_text не удался (%s), отправляю новое", e)
                    try:
                        await callback.message.answer(text, parse_mode="HTML", reply_markup=kb)
                    except Exception as e2:
                        logger.error("Не удалось отправить экран выбора ролей: %s", e2)
                        await callback.answer("Ошибка отображения. Попробуйте /start.", show_alert=True)
                        return

            await callback.answer()
            return

        elif action == "reject":
            if not user_data:
                await callback.answer("Пользователь не найден.", show_alert=True)
                return
            if not user_data.get("is_active"):
                await callback.answer("Пользователь уже отклонён.", show_alert=True)
                return
            await self.user_manager.reject_user(user_id)
            if callback.message and callback.message.text:
                try:
                    await callback.message.edit_text(
                        callback.message.text + f"\n\n❌ <b>ОТКЛОНЕНО</b> (админ: @{html.escape(callback.from_user.username or '')})",
                        parse_mode="HTML",
                    )
                except Exception:
                    pass
            kb = InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        InlineKeyboardButton(
                            text="🔄 Сбросить статус (разрешить заново)",
                            callback_data=f"reset_{user_id}",
                        )
                    ]
                ]
            )
            if callback.message:
                try:
                    await callback.message.edit_reply_markup(reply_markup=kb)
                except Exception:
                    pass

        elif action == "reset":
            await self._delete_user(user_id)
            if callback.message and callback.message.text:
                try:
                    await callback.message.edit_text(
                        callback.message.text + "\n\n🔄 <b>СТАТУС СБРОШЕН. Пользователь может подать заявку заново.</b>",
                        parse_mode="HTML",
                    )
                except Exception:
                    pass

        await callback.answer()

    # ------------------------------------------------------------------
    # Выбор ролей при одобрении
    # ------------------------------------------------------------------
    async def handle_role_choice(self, callback: types.CallbackQuery, state: FSMContext) -> None:
        """Обработка кликов по чек-боксам / страницам / кнопкам применения."""
        if not await asyncio.to_thread(
            self.user_manager.is_admin, str(callback.from_user.id)
        ):
            await callback.answer("⛔ Только администраторы.", show_alert=True)
            return

        data = await state.get_data()
        if not data or "roles" not in data or "target_user_id" not in data:
            await callback.answer(
                "Сессия выбора ролей истекла. Откройте заявку заново.",
                show_alert=True,
            )
            await state.clear()
            return

        roles: list[dict] = data["roles"]
        selected: set[int] = set(data.get("selected", {0}))
        page: int = int(data.get("page", 0))
        total_pages: int = int(data.get("total_pages", 1))
        user_data: dict = data.get("user_data", {})
        target_user_id: str | None = data.get("target_user_id")

        cbd = callback.data or ""

        if cbd.startswith("arole_toggle_"):
            try:
                idx = int(cbd[len("arole_toggle_"):])
            except ValueError:
                await callback.answer("Некорректный индекс.", show_alert=True)
                return
            if 0 <= idx < len(roles):
                if idx in selected:
                    selected.discard(idx)
                else:
                    selected.add(idx)
            await state.update_data(selected=selected)
            await callback.answer()

        elif cbd.startswith("arole_page_"):
            try:
                new_page = int(cbd[len("arole_page_"):])
            except ValueError:
                await callback.answer("Некорректная страница.", show_alert=True)
                return
            page = max(0, min(new_page, total_pages - 1))
            await state.update_data(page=page)
            await callback.answer()

        elif cbd == "arole_all":
            start = page * ROLES_PER_PAGE
            end = min(start + ROLES_PER_PAGE, len(roles))
            for i in range(start, end):
                selected.add(i)
            await state.update_data(selected=selected)
            await callback.answer(f"Выбрано: {len(selected)}")

        elif cbd == "arole_none":
            start = page * ROLES_PER_PAGE
            end = min(start + ROLES_PER_PAGE, len(roles))
            for i in range(start, end):
                selected.discard(i)
            await state.update_data(selected=selected)
            await callback.answer(f"Выбрано: {len(selected)}")

        elif cbd == "arole_restrictions":
            # Шаг ограничений данных: экран-обзор полей из конфига.
            fields, res_selected = self._prepare_res_fields(user_data)
            if not fields:
                await callback.answer(
                    "В config/restrictions.yaml нет полей-ограничений.",
                    show_alert=True,
                )
                return
            await state.update_data(
                res_active=True,
                res_fields=fields,
                res_selected=res_selected,
                res_field=-1,
                res_page=0,
            )
            header = self._res_header(user_data, approval=True)
            text = self._render_res_overview(fields, res_selected, header=header)
            kb = self._build_res_overview_keyboard(
                fields, "arole_r_", done_label="💾 Применить",
            )
            if callback.message:
                try:
                    await callback.message.edit_text(
                        text, parse_mode="HTML", reply_markup=kb,
                    )
                except Exception as e:
                    if "message is not modified" not in str(e).lower():
                        logger.warning("Не удалось открыть экран ограничений: %s", e)
            await callback.answer()
            return

        elif cbd.startswith("arole_r_"):
            # Вложенные callback'и экрана ограничений мастера одобрения.
            await self._handle_res_choice(callback, state, prefix="arole_r_")
            return

        elif cbd == "arole_noop":
            await callback.answer()
            return

        elif cbd == "arole_cancel":
            await state.clear()
            if callback.message and callback.message.text:
                try:
                    await callback.message.edit_text(
                        callback.message.text + "\n\n🚫 <b>Одобрение отменено.</b>",
                        parse_mode="HTML",
                        reply_markup=None,
                    )
                except Exception:
                    pass
            await callback.answer("Отменено.")
            return

        elif cbd == "arole_done":
            if not selected:
                await callback.answer(
                    "Выберите хотя бы одну роль или нажмите «Отмена».",
                    show_alert=True,
                )
                return
            if not target_user_id:
                await callback.answer("Ошибка: target_user_id не найден.", show_alert=True)
                await state.clear()
                return

            role_names = [roles[i]["name"] for i in sorted(selected)]

            # Ограничения данных передаём в approve_user только если шаг
            # ограничений был пройден: иначе meta.restrictions не трогаем
            # (и не ломаем совместимость с простыми user_manager-заглушками).
            res_active = bool(data.get("res_active"))
            restrictions: dict[str, list[str]] | None = None
            approve_kwargs: dict = {}
            if res_active:
                restrictions = {
                    name: list(values)
                    for name, values in (data.get("res_selected") or {}).items()
                    if values
                }
                approve_kwargs["restrictions"] = restrictions

            try:
                ok = await self.user_manager.approve_user(
                    target_user_id, roles=role_names, **approve_kwargs,
                )
            except Exception as e:
                logger.exception("Ошибка approve_user для %s", target_user_id)
                await callback.answer(f"Ошибка: {e}", show_alert=True)
                await state.clear()
                return

            await state.clear()

            if not ok:
                await callback.answer(
                    "Не удалось одобрить (пользователь не найден или ошибка записи).",
                    show_alert=True,
                )
                return

            roles_html = ", ".join(f"<code>{html.escape(r)}</code>" for r in role_names)
            admin_name = html.escape(callback.from_user.username or "")

            res_line = ""
            if res_active:
                desc_map = self._res_desc_map()
                pairs = self._format_res_pairs(
                    restrictions or {}, desc_map, max_values=5,
                )
                res_line = (
                    "\n🔒 Ограничения данных: "
                    + (pairs or "нет (полный доступ)")
                )

            if callback.message and callback.message.text:
                try:
                    await callback.message.edit_text(
                        callback.message.text
                        + f"\n\n✅ <b>ОДОБРЕНО</b> с ролями: {roles_html}\n"
                        + f"(админ: @{admin_name})"
                        + res_line,
                        parse_mode="HTML",
                        reply_markup=None,
                    )
                except Exception as e:
                    logger.debug("Не удалось отредактировать сообщение (ок): %s", e)

            try:
                await self.bot.send_message(
                    chat_id=int(target_user_id),
                    text=(
                        "🎉 Ваша заявка одобрена!\n\n"
                        f"Назначенные роли: {', '.join(role_names)}\n\n"
                        "Напишите /start, чтобы начать."
                    ),
                )
            except Exception as e:
                logger.warning("Не удалось уведомить пользователя %s: %s", target_user_id, e)

            # Остальным админам — кто кого одобрил и с какими ролями
            # (одобривший уже видит результат на карточке заявки).
            await self._notify_admins_of_approval(
                approver_id=str(callback.from_user.id),
                approver_label=(
                    "@" + callback.from_user.username
                    if callback.from_user.username
                    else (
                        callback.from_user.full_name
                        or str(callback.from_user.id)
                    )
                ),
                target_user_id=target_user_id,
                role_names=role_names,
                restrictions=restrictions,
            )

            await callback.answer("Одобрено.")
            return

        else:
            await callback.answer()
            return

        # Перерисовка экрана ролей: состояние перечитываем заново —
        # ветки выше обновляли его через state.update_data.
        data = await state.get_data()
        await self._rerender_roles_screen(callback, data)

    # ------------------------------------------------------------------
    # Fallback для устаревших arole_*
    # ------------------------------------------------------------------
    async def handle_role_stale(self, callback: types.CallbackQuery) -> None:
        """Fallback для устаревших callback'ов выбора ролей: сессия истекла."""
        await callback.answer(
            "Сессия выбора ролей истекла. Откройте заявку заново.",
            show_alert=True,
        )

    # ------------------------------------------------------------------
    # /users — админ-панель (ТОЛЬКО env-админы)
    # ------------------------------------------------------------------
    async def handle_users_forbidden(self, message: types.Message) -> None:
        """Fallback для /users от не-env-админов."""
        await message.answer(
            "⛔ Команда /users доступна только администраторам из .env (ADMIN_USERS)."
        )

    async def handle_users_command(self, message: types.Message, state: FSMContext) -> None:
        """Обработка /users [id|@username]. Только env-админы."""
        user_id = str(message.from_user.id)
        # Карта COMMAND_ACCESS (env-admin для /users) — тот же источник
        # истины, что и у фильтра /help в engine.
        if not await asyncio.to_thread(
            command_allowed, self.user_manager, user_id, "/users"
        ):
            await self.handle_users_forbidden(message)
            return

        parts = (message.text or "").split(maxsplit=1)
        if len(parts) > 1:
            query = parts[1].strip()
            user_data = await asyncio.to_thread(
                self.user_manager.find_user, query
            )
            if not user_data:
                await message.answer(f"Пользователь '{html.escape(query)}' не найден.")
                return
            await self._open_user_card(state, user_data, edit=False, message=message)
            return

        await self._show_users_list(state, page=0, edit=False, message=message)

    # ------------------------------------------------------------------
    # Список пользователей
    # ------------------------------------------------------------------
    async def _show_users_list(
        self,
        state: FSMContext,
        page: int,
        edit: bool,
        message: types.Message | None = None,
        callback: types.CallbackQuery | None = None,
    ) -> None:
        """Показать/обновить пагинированный список пользователей (админ-панель)."""
        users, total = await asyncio.to_thread(
            self.user_manager.list_users_paginated, page, USERS_PER_PAGE
        )
        total_pages = max(1, (total + USERS_PER_PAGE - 1) // USERS_PER_PAGE)

        await state.set_state(AdminState.browsing_users)
        await state.update_data(users_page=page)

        text = self._render_users_list(users, total, page, total_pages)
        kb = self._build_users_keyboard(users, page, total_pages)

        if edit and callback and callback.message:
            try:
                await callback.message.edit_text(text, parse_mode="HTML", reply_markup=kb)
            except Exception as e:
                if "message is not modified" not in str(e).lower():
                    logger.warning("edit_text (users list): %s", e)
        elif message is not None:
            await message.answer(text, parse_mode="HTML", reply_markup=kb)

    def _render_users_list(
        self, users: list[dict], total: int, page: int, total_pages: int,
    ) -> str:
        """Собрать HTML-текст списка пользователей с учётом пагинации."""
        lines = [f"📋 <b>Управление пользователями</b> (всего: {total})\n"]
        if not users:
            lines.append("Пользователей пока нет.")
            return "\n".join(lines)

        start_num = page * USERS_PER_PAGE
        for i, u in enumerate(users, 1):
            num = start_num + i
            uname = u.get("username")
            uname_part = f" (@{html.escape(uname)})" if uname else ""
            full_name = html.escape(str(u.get("full_name") or "—"))
            status = "✅" if u.get("is_active") else "⏸"
            roles = u.get("roles") or []
            roles_count = len(roles) if isinstance(roles, list) else 0
            roles_word = "роль" if roles_count == 1 else ("роли" if 1 < roles_count < 5 else "ролей")
            lines.append(f"{num}. {status} {full_name}{uname_part} — {roles_count} {roles_word}")

        if total_pages > 1:
            lines.append(f"\nСтраница {page + 1}/{total_pages}")
        return "\n".join(lines)

    def _build_users_keyboard(
        self, users: list[dict], page: int, total_pages: int,
    ) -> InlineKeyboardMarkup:
        """Построить Inline-клавиатуру списка пользователей (карточки + пагинация)."""
        rows: list[list[InlineKeyboardButton]] = []

        current_row: list[InlineKeyboardButton] = []
        for u in users:
            uid = str(u.get("id", ""))
            if not uid:
                continue
            label_name = str(u.get("full_name") or u.get("username") or uid)
            if len(label_name) > 25:
                label_name = label_name[:22] + "..."
            status = "✅" if u.get("is_active") else "⏸"
            current_row.append(InlineKeyboardButton(
                text=f"{status} {label_name}",
                callback_data=f"adm_user_open_{uid}",
            ))
            if len(current_row) == 2:
                rows.append(current_row)
                current_row = []
        if current_row:
            rows.append(current_row)

        if total_pages > 1:
            nav: list[InlineKeyboardButton] = []
            if page > 0:
                nav.append(InlineKeyboardButton(text="◀", callback_data=f"adm_users_list_{page - 1}"))
            nav.append(InlineKeyboardButton(text=f"{page + 1}/{total_pages}", callback_data="adm_noop"))
            if page < total_pages - 1:
                nav.append(InlineKeyboardButton(text="▶", callback_data=f"adm_users_list_{page + 1}"))
            rows.append(nav)

        return InlineKeyboardMarkup(inline_keyboard=rows)

    # ------------------------------------------------------------------
    # Карточка пользователя
    # ------------------------------------------------------------------
    async def _open_user_card(
        self,
        state: FSMContext,
        user_data: dict,
        edit: bool,
        message: types.Message | None = None,
        callback: types.CallbackQuery | None = None,
    ) -> None:
        """Открыть карточку пользователя: данные и клавиатура действий."""
        uid = str(user_data.get("id", ""))
        if not uid:
            return

        await state.set_state(AdminState.viewing_user)
        await state.update_data(target_user_id=uid)

        text = self._render_user_card(user_data)
        kb = await asyncio.to_thread(self._build_user_card_keyboard, user_data)

        if edit and callback and callback.message:
            try:
                await callback.message.edit_text(text, parse_mode="HTML", reply_markup=kb)
            except Exception as e:
                if "message is not modified" not in str(e).lower():
                    logger.warning("edit_text (user card): %s", e)
        elif message is not None:
            await message.answer(text, parse_mode="HTML", reply_markup=kb)

    def _render_user_card(self, u: dict) -> str:
        """Собрать HTML-текст карточки пользователя."""
        uid = html.escape(str(u.get("id", "—")))
        full_name = html.escape(str(u.get("full_name") or "—"))
        tg_name = u.get("telegram_name")
        tg_part = f" ({html.escape(str(tg_name))})" if tg_name else ""
        username = u.get("username")
        uname_part = f"\n@{html.escape(username)}" if username else ""
        department = html.escape(str(u.get("department") or "—"))
        purpose = html.escape(str(u.get("purpose") or "—")[:300])
        is_active = bool(u.get("is_active"))
        status = "✅ активен" if is_active else "⏸ заблокирован"
        roles = u.get("roles") or []
        roles_str = ", ".join(html.escape(str(r)) for r in roles) if roles else "—"

        restrictions = self._extract_restrictions(u)
        if restrictions:
            desc_map = self._res_desc_map()
            res_str = self._format_res_pairs(restrictions, desc_map, max_values=5)
        else:
            res_str = "нет (полный доступ)"

        return (
            f"👤 <b>{full_name}</b>{tg_part}{uname_part}\n\n"
            f"ID: <code>{uid}</code>\n"
            f"Отдел: {department}\n"
            f"Цель: {purpose}\n"
            f"Статус: {status}\n"
            f"Роли: {roles_str}\n"
            f"🔒 Ограничения: {res_str}"
        )

    def _build_user_card_keyboard(self, u: dict) -> InlineKeyboardMarkup:
        """Построить клавиатуру действий карточки (роли, активность, reset)."""
        uid = str(u.get("id", ""))
        is_active = bool(u.get("is_active"))
        is_env_admin = self.user_manager.is_env_admin(uid)

        rows: list[list[InlineKeyboardButton]] = []

        if not is_env_admin:
            block_label = "⏸ Заблокировать" if is_active else "▶️ Разблокировать"
            rows.append([
                InlineKeyboardButton(text="🎭 Изменить роли", callback_data=f"adm_user_roles_{uid}"),
                InlineKeyboardButton(text=block_label, callback_data=f"adm_user_block_{uid}"),
            ])
            # Кнопка ограничений: конфиг есть ЛИБО у пользователя уже есть
            # выданные ограничения (их можно посмотреть/снять при пустом
            # или битом конфиге — доступ при этом продолжает действовать).
            second_row: list[InlineKeyboardButton] = []
            if (
                self._extract_restrictions(u)
                or not load_restrictions().is_empty
            ):
                second_row.append(
                    InlineKeyboardButton(
                        text="🔒 Ограничения данных",
                        callback_data=f"adm_user_res_{uid}",
                    )
                )
            second_row.append(
                InlineKeyboardButton(text="🗑 Удалить", callback_data=f"adm_user_del_{uid}"),
            )
            rows.append(second_row)
        else:
            rows.append([
                InlineKeyboardButton(text="ℹ️ env-админ (не редактируется)", callback_data="adm_noop"),
            ])

        rows.append([
            InlineKeyboardButton(text="◀ Назад к списку", callback_data="adm_users_list_0"),
        ])

        return InlineKeyboardMarkup(inline_keyboard=rows)

    # ------------------------------------------------------------------
    # Редактор ролей для существующего пользователя
    # ------------------------------------------------------------------
    async def _open_role_editor(
        self,
        state: FSMContext,
        user_data: dict,
        edit: bool,
        callback: types.CallbackQuery,
    ) -> None:
        """Открыть редактор ролей существующего пользователя."""
        uid = str(user_data.get("id", ""))
        roles = await asyncio.to_thread(self._load_roles)
        if not roles:
            await callback.answer(
                "В config/roles.yaml нет ролей.",
                show_alert=True,
            )
            return

        current_user_roles = set(user_data.get("roles") or [])
        selected: set[int] = {
            i for i, r in enumerate(roles) if r["name"] in current_user_roles
        }

        total_pages = max(1, (len(roles) + ROLES_PER_PAGE - 1) // ROLES_PER_PAGE)

        await state.set_state(AdminState.editing_roles)
        await state.update_data(
            target_user_id=uid,
            roles=roles,
            selected=selected,
            page=0,
            total_pages=total_pages,
            user_data=user_data,
        )

        text = self._render_roles_message(
            user_data, roles, selected, 0, total_pages,
            title=f"🎭 <b>Роли для: {html.escape(str(user_data.get('full_name') or uid))}</b>",
            show_purpose=False,
            show_status=True,
        )
        kb = self._build_roles_keyboard(
            roles, selected, 0, total_pages,
            prefix="adm_role_",
            done_label="💾 Сохранить",
            cancel_label="🚫 Отмена",
        )

        if callback.message:
            try:
                await callback.message.edit_text(text, parse_mode="HTML", reply_markup=kb)
            except Exception as e:
                if "message is not modified" not in str(e).lower():
                    logger.warning("edit_text (role editor): %s", e)

    # ------------------------------------------------------------------
    # Общий обработчик adm_* (ТОЛЬКО env-админы)
    # ------------------------------------------------------------------
    async def handle_admin_callback(self, callback: types.CallbackQuery, state: FSMContext) -> None:
        """Обработчик всех adm_* callback'ов. Только env-админы."""
        cbd = callback.data or ""

        # ВАЖНО: только env-админы, а не все is_admin (защита от того, что
        # кто-то отредактирует users.yaml и добавит себе role: admin).
        if not await asyncio.to_thread(
            self.user_manager.is_env_admin, str(callback.from_user.id)
        ):
            await callback.answer(
                "⛔ Админ-панель доступна только администраторам из .env.",
                show_alert=True,
            )
            return

        if cbd == "adm_noop":
            await callback.answer()
            return

        # --- Список: пагинация ---
        if cbd.startswith("adm_users_list_"):
            try:
                page = int(cbd[len("adm_users_list_"):])
            except ValueError:
                await callback.answer("Некорректная страница.", show_alert=True)
                return
            await self._show_users_list(state, page=page, edit=True, callback=callback)
            await callback.answer()
            return

        # --- Открыть карточку ---
        if cbd.startswith("adm_user_open_"):
            uid = cbd[len("adm_user_open_"):]
            user_data = await asyncio.to_thread(self.user_manager.get_user, uid)
            if not user_data:
                await callback.answer("Пользователь не найден.", show_alert=True)
                return
            await self._open_user_card(state, user_data, edit=True, callback=callback)
            await callback.answer()
            return

        # --- Изменить роли ---
        if cbd.startswith("adm_user_roles_"):
            uid = cbd[len("adm_user_roles_"):]
            user_data = await asyncio.to_thread(self.user_manager.get_user, uid)
            if not user_data:
                await callback.answer("Пользователь не найден.", show_alert=True)
                return
            if await asyncio.to_thread(self.user_manager.is_env_admin, uid):
                await callback.answer("env-админ: роли не редактируются.", show_alert=True)
                return
            await self._open_role_editor(state, user_data, edit=True, callback=callback)
            await callback.answer()
            return

        # --- Ограничения данных: открыть редактор ---
        if cbd.startswith("adm_user_res_"):
            uid = cbd[len("adm_user_res_"):]
            user_data = await asyncio.to_thread(self.user_manager.get_user, uid)
            if not user_data:
                await callback.answer("Пользователь не найден.", show_alert=True)
                return
            if await asyncio.to_thread(self.user_manager.is_env_admin, uid):
                await callback.answer(
                    "env-админ: ограничения не редактируются.",
                    show_alert=True,
                )
                return
            await self._open_res_editor(state, user_data, callback)
            await callback.answer()
            return

        # --- Редактор ограничений: вложенные callback'и ---
        if cbd.startswith("adm_res_"):
            await self._handle_res_choice(callback, state, prefix="adm_res_")
            return

        # --- Заблокировать / Разблокировать ---
        if cbd.startswith("adm_user_block_"):
            uid = cbd[len("adm_user_block_"):]
            user_data = await asyncio.to_thread(self.user_manager.get_user, uid)
            if not user_data:
                await callback.answer("Пользователь не найден.", show_alert=True)
                return
            if await asyncio.to_thread(self.user_manager.is_env_admin, uid):
                await callback.answer("env-админ: блокировка запрещена.", show_alert=True)
                return

            ok, new_active = await self.user_manager.toggle_user_active(uid)
            if not ok:
                await callback.answer("Не удалось изменить статус.", show_alert=True)
                return

            try:
                if new_active:
                    await self.bot.send_message(
                        chat_id=int(uid),
                        text="✅ Ваш доступ восстановлен. Можете задавать вопросы.",
                    )
                else:
                    await self.bot.send_message(
                        chat_id=int(uid),
                        text="⏸ Ваш доступ приостановлен администратором.",
                    )
            except Exception as e:
                logger.debug("Не удалось уведомить пользователя %s: %s", uid, e)

            fresh = await asyncio.to_thread(self.user_manager.get_user, uid)
            if fresh:
                await self._open_user_card(state, fresh, edit=True, callback=callback)
            await callback.answer("Готово.")
            return

        # --- Удалить: подтверждено (ПРОВЕРЯЕТСЯ ДО общего префикса
        # "adm_user_del_", под который confirm тоже попадает) ---
        if cbd.startswith("adm_user_del_confirm_"):
            uid = cbd[len("adm_user_del_confirm_"):]
            ok = await self.user_manager.delete_user(uid)
            if not ok:
                await callback.answer("Не удалось удалить.", show_alert=True)
                return
            await self._show_users_list(state, page=0, edit=True, callback=callback)
            await callback.answer("Удалён.")
            return

        # --- Удалить: подтверждение ---
        if cbd.startswith("adm_user_del_"):
            uid = cbd[len("adm_user_del_"):]
            user_data = await asyncio.to_thread(self.user_manager.get_user, uid)
            if not user_data:
                await callback.answer("Пользователь не найден.", show_alert=True)
                return
            if await asyncio.to_thread(self.user_manager.is_env_admin, uid):
                await callback.answer("env-админ: удаление запрещено.", show_alert=True)
                return

            full_name = html.escape(str(user_data.get("full_name") or uid))
            text = (
                f"⚠️ <b>Удалить пользователя?</b>\n\n"
                f"<b>{full_name}</b>\n"
                f"ID: <code>{html.escape(uid)}</code>\n\n"
                f"Запись будет полностью удалена из users.yaml.\n"
                f"Пользователь сможет подать заявку заново."
            )
            kb = InlineKeyboardMarkup(inline_keyboard=[
                [
                    InlineKeyboardButton(text="✅ Да, удалить", callback_data=f"adm_user_del_confirm_{uid}"),
                    InlineKeyboardButton(text="❌ Отмена", callback_data=f"adm_user_open_{uid}"),
                ]
            ])
            if callback.message:
                try:
                    await callback.message.edit_text(text, parse_mode="HTML", reply_markup=kb)
                except Exception as e:
                    if "message is not modified" not in str(e).lower():
                        logger.warning("edit_text (delete confirm): %s", e)
            await callback.answer()
            return

        # --- Редактор ролей: toggle / page / all / none / cancel / done ---
        if cbd.startswith("adm_role_"):
            await self._handle_admin_role_choice(callback, state)
            return

        await callback.answer()

    async def _handle_admin_role_choice(self, callback: types.CallbackQuery, state: FSMContext) -> None:
        """Обработка adm_role_* — аналог handle_role_choice, но для админки."""
        # Дополнительная защита (handle_admin_callback уже проверил)
        if not await asyncio.to_thread(
            self.user_manager.is_env_admin, str(callback.from_user.id)
        ):
            await callback.answer("⛔ Только env-админы.", show_alert=True)
            return

        data = await state.get_data()
        if not data or "roles" not in data or "target_user_id" not in data:
            await callback.answer(
                "Сессия редактирования ролей истекла. Откройте пользователя заново.",
                show_alert=True,
            )
            await state.clear()
            return

        roles: list[dict] = data["roles"]
        selected: set[int] = set(data.get("selected", set()))
        page: int = int(data.get("page", 0))
        total_pages: int = int(data.get("total_pages", 1))
        user_data: dict = data.get("user_data", {})
        target_user_id: str | None = data.get("target_user_id")

        cbd = callback.data or ""

        if cbd.startswith("adm_role_toggle_"):
            try:
                idx = int(cbd[len("adm_role_toggle_"):])
            except ValueError:
                await callback.answer("Некорректный индекс.", show_alert=True)
                return
            if 0 <= idx < len(roles):
                if idx in selected:
                    selected.discard(idx)
                else:
                    selected.add(idx)
            await state.update_data(selected=selected)
            await callback.answer()

        elif cbd.startswith("adm_role_page_"):
            try:
                new_page = int(cbd[len("adm_role_page_"):])
            except ValueError:
                await callback.answer("Некорректная страница.", show_alert=True)
                return
            page = max(0, min(new_page, total_pages - 1))
            await state.update_data(page=page)
            await callback.answer()

        elif cbd == "adm_role_all":
            start = page * ROLES_PER_PAGE
            end = min(start + ROLES_PER_PAGE, len(roles))
            for i in range(start, end):
                selected.add(i)
            await state.update_data(selected=selected)
            await callback.answer(f"Выбрано: {len(selected)}")

        elif cbd == "adm_role_none":
            start = page * ROLES_PER_PAGE
            end = min(start + ROLES_PER_PAGE, len(roles))
            for i in range(start, end):
                selected.discard(i)
            await state.update_data(selected=selected)
            await callback.answer(f"Выбрано: {len(selected)}")

        elif cbd == "adm_role_noop":
            await callback.answer()
            return

        elif cbd == "adm_role_cancel":
            if target_user_id:
                fresh = await asyncio.to_thread(
                    self.user_manager.get_user, target_user_id
                )
                if fresh:
                    await self._open_user_card(state, fresh, edit=True, callback=callback)
                    await callback.answer("Отменено.")
                    return
            await state.clear()
            await callback.answer("Отменено.")
            return

        elif cbd == "adm_role_done":
            if not target_user_id:
                await callback.answer("Ошибка: target_user_id не найден.", show_alert=True)
                await state.clear()
                return

            role_names = [roles[i]["name"] for i in sorted(selected)]
            ok = await self.user_manager.set_user_roles(target_user_id, role_names)
            if not ok:
                await callback.answer("Не удалось сохранить роли.", show_alert=True)
                return

            roles_str = ", ".join(role_names) if role_names else "—"
            try:
                await self.bot.send_message(
                    chat_id=int(target_user_id),
                    text=f"🎭 Ваши роли обновлены: {roles_str}",
                )
            except Exception as e:
                logger.debug("Не удалось уведомить пользователя %s: %s", target_user_id, e)

            fresh = await asyncio.to_thread(
                self.user_manager.get_user, target_user_id
            )
            if fresh:
                await self._open_user_card(state, fresh, edit=True, callback=callback)
            await callback.answer("Роли сохранены.")
            return

        else:
            await callback.answer()
            return

        try:
            text = self._render_roles_message(
                user_data, roles, selected, page, total_pages,
                title=f"🎭 <b>Роли для: {html.escape(str(user_data.get('full_name') or target_user_id or ''))}</b>",
                show_purpose=False,
                show_status=True,
            )
            kb = self._build_roles_keyboard(
                roles, selected, page, total_pages,
                prefix="adm_role_",
                done_label="💾 Сохранить",
                cancel_label="🚫 Отмена",
            )
            if callback.message:
                try:
                    await callback.message.edit_text(text, parse_mode="HTML", reply_markup=kb)
                except Exception as e:
                    if "message is not modified" not in str(e).lower():
                        logger.warning("Не удалось перерисовать редактор ролей: %s", e)
        except Exception as e:
            logger.error("Ошибка перерисовки редактора ролей: %s", e)

    # ------------------------------------------------------------------
    # Редактор ограничений данных (админ-панель /users) + вложенные
    # экраны мастера одобрения (arole_r_*) — общий обработчик _handle_res_choice
    # ------------------------------------------------------------------
    async def _open_res_editor(
        self,
        state: FSMContext,
        user_data: dict,
        callback: types.CallbackQuery,
    ) -> None:
        """Открыть редактор ограничений данных пользователя."""
        uid = str(user_data.get("id", ""))
        fields, selected = self._prepare_res_fields(user_data)
        if not fields:
            await callback.answer(
                "В config/restrictions.yaml нет полей-ограничений.",
                show_alert=True,
            )
            return

        await state.set_state(AdminState.editing_restrictions)
        await state.update_data(
            target_user_id=uid,
            res_fields=fields,
            res_selected=selected,
            res_field=-1,
            res_page=0,
            user_data=user_data,
        )

        header = self._res_header(user_data, approval=False)
        text = self._render_res_overview(fields, selected, header=header)
        kb = self._build_res_overview_keyboard(
            fields, "adm_res_",
            done_label="💾 Сохранить",
            cancel_label="🚫 Отмена",
        )

        if callback.message:
            try:
                await callback.message.edit_text(
                    text, parse_mode="HTML", reply_markup=kb,
                )
            except Exception as e:
                if "message is not modified" not in str(e).lower():
                    logger.warning("edit_text (res editor): %s", e)

    async def _handle_res_choice(
        self,
        callback: types.CallbackQuery,
        state: FSMContext,
        prefix: str,
    ) -> None:
        """Обработка callback'ов экранов ограничений (arole_r_* / adm_res_*).

        Экраны общие для мастера одобрения и админ-панели: обзор полей
        (res_field=-1) и выбор значений поля (res_field>=0). Префикс
        определяет набор callback'ов и поведение кнопок «Применить»/
        «Сохранить»/«Отмена».

        Args:
            callback: CallbackQuery пользователя.
            state: FSM-контекст с res_fields/res_selected/res_field/res_page.
            prefix: Префикс callback'ов экрана ограничений
                ("arole_r_" или "adm_res_"; завершён подчёркиванием).
        """
        data = await state.get_data()
        if not data or "res_fields" not in data or "target_user_id" not in data:
            await callback.answer(
                "Сессия редактирования ограничений истекла. "
                "Откройте заявку/пользователя заново.",
                show_alert=True,
            )
            await state.clear()
            return

        fields: list[dict] = data.get("res_fields") or []
        selected: dict[str, list[str]] = {
            str(name): [str(v) for v in (values or [])]
            for name, values in (data.get("res_selected") or {}).items()
        }
        field_idx: int = int(data.get("res_field", -1))
        page: int = int(data.get("res_page", 0))
        user_data: dict = data.get("user_data") or {}
        target_user_id: str | None = data.get("target_user_id")
        approval = prefix == "arole_r_"
        header = self._res_header(user_data, approval=approval)

        cbd = callback.data or ""

        if cbd.startswith(prefix + "open_"):
            try:
                fi = int(cbd[len(prefix + "open_"):])
            except ValueError:
                await callback.answer("Некорректное поле.", show_alert=True)
                return
            if not (0 <= fi < len(fields)):
                await callback.answer("Поле не найдено.", show_alert=True)
                return
            field_idx, page = fi, 0
            await state.update_data(res_field=fi, res_page=0)

        elif cbd.startswith(prefix + "v_"):
            try:
                fi, vi = (int(x) for x in cbd[len(prefix + "v_"):].split("_"))
            except ValueError:
                await callback.answer("Некорректные данные.", show_alert=True)
                return
            if not (0 <= fi < len(fields)):
                await callback.answer("Поле не найдено.", show_alert=True)
                return
            name = str(fields[fi].get("field") or "")
            values = fields[fi].get("values") or []
            if 0 <= vi < len(values):
                current = list(selected.get(name) or [])
                value = str(values[vi])
                if value in current:
                    current.remove(value)
                else:
                    current.append(value)
                selected[name] = current
                await state.update_data(res_selected=selected)
            field_idx, page = fi, int(data.get("res_page", 0))

        elif cbd.startswith(prefix + "p_"):
            try:
                fi, pg = (int(x) for x in cbd[len(prefix + "p_"):].split("_"))
            except ValueError:
                await callback.answer("Некорректная страница.", show_alert=True)
                return
            if not (0 <= fi < len(fields)):
                await callback.answer("Поле не найдено.", show_alert=True)
                return
            values = fields[fi].get("values") or []
            total_pages = max(
                1, (len(values) + RES_VALUES_PER_PAGE - 1) // RES_VALUES_PER_PAGE
            )
            field_idx, page = fi, max(0, min(pg, total_pages - 1))
            await state.update_data(res_field=fi, res_page=page)

        elif cbd.startswith(prefix + "all_") or cbd.startswith(prefix + "none_"):
            add = cbd.startswith(prefix + "all_")
            marker = prefix + ("all_" if add else "none_")
            try:
                fi = int(cbd[len(marker):])
            except ValueError:
                await callback.answer("Некорректное поле.", show_alert=True)
                return
            if not (0 <= fi < len(fields)):
                await callback.answer("Поле не найдено.", show_alert=True)
                return
            values = [str(v) for v in (fields[fi].get("values") or [])]
            total_pages = max(
                1, (len(values) + RES_VALUES_PER_PAGE - 1) // RES_VALUES_PER_PAGE
            )
            pg = max(0, min(int(data.get("res_page", 0)), total_pages - 1))
            start = pg * RES_VALUES_PER_PAGE
            end = min(start + RES_VALUES_PER_PAGE, len(values))
            name = str(fields[fi].get("field") or "")
            page_set = set(values[start:end])
            current = [v for v in (selected.get(name) or []) if v not in page_set]
            if add:
                current.extend(v for v in values[start:end] if v not in current)
            selected[name] = current
            await state.update_data(res_selected=selected)
            field_idx, page = fi, pg

        elif cbd == prefix + "ov":
            field_idx, page = -1, 0
            await state.update_data(res_field=-1, res_page=0)

        elif cbd == prefix + "clear":
            selected = {}
            field_idx, page = -1, 0
            await state.update_data(res_selected={}, res_field=-1, res_page=0)

        elif cbd == prefix + "done":
            await self._finish_res_edit(
                callback, state, data, prefix, selected, target_user_id,
            )
            return

        elif cbd == prefix + "cancel":
            if approval:
                # В мастере одобрения отдельной отмены у экрана ограничений
                # нет: «Отмена» (если пришла) равна «Применить» — возврат
                # к экрану ролей, выбранные значения сохранены в состоянии.
                await self._finish_res_edit(
                    callback, state, data, prefix, selected, target_user_id,
                )
                return
            if target_user_id:
                fresh = await asyncio.to_thread(
                    self.user_manager.get_user, target_user_id
                )
                if fresh:
                    await self._open_user_card(
                        state, fresh, edit=True, callback=callback,
                    )
                    await callback.answer("Отменено.")
                    return
            await state.clear()
            await callback.answer("Отменено.")
            return

        else:
            await callback.answer()
            return

        # Перерисовка экрана ограничений (обзор или значения поля).
        try:
            if field_idx >= 0:
                values = fields[field_idx].get("values") or []
                total_pages = max(
                    1,
                    (len(values) + RES_VALUES_PER_PAGE - 1) // RES_VALUES_PER_PAGE,
                )
                page = max(0, min(page, total_pages - 1))
                text = self._render_res_values(
                    fields, selected, field_idx, page, header=header,
                )
                kb = self._build_res_values_keyboard(
                    fields, selected, field_idx, page, total_pages, prefix,
                    done_label=(
                        "💾 Применить" if approval else "💾 Сохранить"
                    ),
                )
            else:
                text = self._render_res_overview(
                    fields, selected, header=header,
                )
                if approval:
                    kb = self._build_res_overview_keyboard(
                        fields, prefix, done_label="💾 Применить",
                    )
                else:
                    kb = self._build_res_overview_keyboard(
                        fields, prefix,
                        done_label="💾 Сохранить",
                        cancel_label="🚫 Отмена",
                    )
            if callback.message:
                try:
                    await callback.message.edit_text(
                        text, parse_mode="HTML", reply_markup=kb,
                    )
                except Exception as e:
                    if "message is not modified" not in str(e).lower():
                        logger.warning("Не удалось перерисовать экран ограничений: %s", e)
        except Exception as e:
            logger.error("Ошибка перерисовки экрана ограничений: %s", e)

    async def _finish_res_edit(
        self,
        callback: types.CallbackQuery,
        state: FSMContext,
        data: dict,
        prefix: str,
        selected: dict[str, list[str]],
        target_user_id: str | None,
    ) -> None:
        """Завершение экрана ограничений: «Применить»/«Сохранить»/отмена.

        Мастер одобрения (prefix="arole_r_"): возврат к экрану ролей —
        ограничения уже лежат в состоянии и уйдут в approve_user при
        «Применить». Админ-панель (prefix="adm_res_"): сохранение
        meta.restrictions и возврат к карточке пользователя.

        Args:
            callback: CallbackQuery пользователя.
            state: FSM-контекст.
            data: Свежие данные состояния (снимок в начале _handle_res_choice).
            prefix: Префикс callback'ов экрана.
            selected: Текущий выбор ограничений {поле: [значения]}.
            target_user_id: ID редактируемого/одобряемого пользователя.
        """
        if prefix == "arole_r_":
            await state.update_data(res_field=-1, res_page=0)
            await self._rerender_roles_screen(callback, data)
            await callback.answer("Ограничения сохранены.")
            return

        if not target_user_id:
            await callback.answer("Ошибка: target_user_id не найден.", show_alert=True)
            await state.clear()
            return

        restrictions = {
            name: list(values)
            for name, values in selected.items()
            if values
        }
        ok = await self.user_manager.set_user_restrictions(
            target_user_id, restrictions,
        )
        if not ok:
            await callback.answer("Не удалось сохранить ограничения.", show_alert=True)
            return

        try:
            await self.bot.send_message(
                chat_id=int(target_user_id),
                text="🔒 Ваши ограничения доступа к данным обновлены.",
            )
        except Exception as e:
            logger.debug("Не удалось уведомить пользователя %s: %s", target_user_id, e)

        fresh = await asyncio.to_thread(
            self.user_manager.get_user, target_user_id
        )
        if fresh:
            await self._open_user_card(state, fresh, edit=True, callback=callback)
        await callback.answer("Ограничения сохранены.")

    # ------------------------------------------------------------------
    # Удаление (reset из модерации)
    # ------------------------------------------------------------------
    async def _delete_user(self, user_id: str) -> None:
        """Удалить пользователя из users.yaml (команда reset из модерации)."""
        try:
            ok = await self.user_manager.delete_user(user_id)
            if ok:
                logger.info("Пользователь %s удалён из users.yaml (reset)", user_id)
            else:
                logger.warning("Не удалось удалить пользователя %s", user_id)
        except Exception as e:
            logger.error("Ошибка удаления пользователя %s: %s", user_id, e)

    # ------------------------------------------------------------------
    # Долгосрочная память: Inline-кнопки и FSM-ввод
    # ------------------------------------------------------------------
    @staticmethod
    def _to_markup(markup) -> InlineKeyboardMarkup | None:
        """Приводит reply_markup из ядра к InlineKeyboardMarkup.

        Ядро не зависит от aiogram и отдаёт dict ({"inline_keyboard": [...]}).
        Некорректная разметка не должна ломать отправку ответа.
        """
        if markup is None:
            return None
        if isinstance(markup, InlineKeyboardMarkup):
            return markup
        try:
            return InlineKeyboardMarkup.model_validate(markup)
        except Exception as e:
            logger.warning("Некорректная разметка клавиатуры (%s): %r", e, markup)
            return None

    async def _send_memory_screen(self, message: types.Message, user_id: str) -> None:
        """Отправляет /memory-экран (текст + кнопки) новым сообщением."""
        response = await self.engine.render_memory(user_id)
        await self._answer_html(
            message, response.text, reply_markup=response.reply_markup,
        )

    async def _render_memory_message(self, callback: types.CallbackQuery,
                                      user_id: str) -> None:
        """Перерисовывает существующее сообщение с памятью."""
        response = await self.engine.render_memory(user_id)
        if not callback.message:
            return
        markup = self._to_markup(response.reply_markup)
        try:
            await callback.message.edit_text(
                response.text, parse_mode="HTML", reply_markup=markup,
            )
        except Exception as e:
            if "message is not modified" in str(e).lower():
                return
            logger.debug("edit_text (memory) не удался (%s), отправляю новое", e)
            try:
                await callback.message.answer(
                    response.text, parse_mode="HTML", reply_markup=markup,
                )
            except Exception as e2:
                logger.error("Не удалось отправить экран памяти: %s", e2)

    async def handle_memory_callback(self, callback: types.CallbackQuery,
                                      state: FSMContext) -> None:
        """Обработка кнопок управления долгосрочной памятью (mem_*).

        user_id всегда берётся из callback.from_user.id: callback_data
        (mem_edit_<hash> / mem_del_<hash>) описывает только целевой факт,
        но никогда — пользователя. Если Telegram не передал контекст
        пользователя (редкий, но возможный случай), запрос отклоняется.
        """
        if not callback.from_user:
            await callback.answer(
                "Ошибка: не удалось определить пользователя.",
                show_alert=True,
            )
            return
        user_id = str(callback.from_user.id)
        cbd = callback.data or ""

        if cbd == "mem_add":
            await state.set_state(MemoryState.adding)
            await callback.answer()
            if callback.message:
                await callback.message.answer(
                    "✏️ Напишите текст факта, который нужно запомнить.\n"
                    "Любая команда (например /memory) отменит ввод."
                )
            return

        if cbd == "mem_clear":
            await self.engine.memory_clear(user_id)
            await state.clear()
            await self._render_memory_message(callback, user_id)
            await callback.answer("Память очищена.")
            return

        if cbd.startswith("mem_edit_"):
            fact_hash = cbd[len("mem_edit_"):]
            found = await self.engine.memory_find_by_hash(user_id, fact_hash)
            if found is None:
                await callback.answer(
                    "Факт уже удалён или изменён.", show_alert=True,
                )
                return
            _idx, fact = found
            # Сохраняем САМ ТЕКСТ факта (и его хэш), а не индекс: к моменту
            # ввода нового текста список мог измениться.
            await state.set_state(MemoryState.editing)
            await state.update_data(
                memory_edit_hash=fact_hash,
                memory_edit_fact=fact,
            )
            await callback.answer()
            if callback.message:
                await callback.message.answer(
                    "✏️ Введите новый текст факта:\n\n" + fact
                )
            return

        if cbd.startswith("mem_del_"):
            fact_hash = cbd[len("mem_del_"):]
            ok = await self.engine.memory_delete_by_hash(user_id, fact_hash)
            if not ok:
                await callback.answer(
                    "Факт уже удалён или изменён.", show_alert=True,
                )
                return
            await self._render_memory_message(callback, user_id)
            await callback.answer("Удалено.")
            return

        await callback.answer()

    async def process_memory_add(self, message: types.Message, state: FSMContext) -> None:
        """FSM: пользователь вводит новый факт для памяти."""
        text = (message.text or "").strip()

        # Команда вместо текста — отменяем ввод и отдаём её обычному роутеру.
        if text.startswith("/"):
            await state.clear()
            await self.handle_message(message, state)
            return

        if not text:
            await message.answer("⚠️ Текст факта не может быть пустым.")
            return

        user_id = str(message.from_user.id)
        await self.engine.memory_add(user_id, text)
        await state.clear()
        await message.answer("🧠 Запомнил.")
        await self._send_memory_screen(message, user_id)

    async def process_memory_edit(self, message: types.Message, state: FSMContext) -> None:
        """FSM: пользователь вводит новый текст существующего факта."""
        text = (message.text or "").strip()

        if text.startswith("/"):
            await state.clear()
            await self.handle_message(message, state)
            return

        data = await state.get_data()
        fact_hash = data.get("memory_edit_hash")
        if not isinstance(fact_hash, str) or not fact_hash:
            await state.clear()
            await message.answer(
                "Сессия редактирования истекла. Откройте /memory заново."
            )
            return

        if not text:
            await message.answer("⚠️ Текст факта не может быть пустым.")
            return

        user_id = str(message.from_user.id)
        ok = await self.engine.memory_update_by_hash(user_id, fact_hash, text)
        await state.clear()
        if not ok:
            await message.answer(
                "Факт уже удалён или изменён. Откройте /memory заново."
            )
            return
        await message.answer("✏️ Факт обновлён.")
        await self._send_memory_screen(message, user_id)

    # ------------------------------------------------------------------
    # Оценка ответов (кнопки 👍/👎 под итоговым анализом)
    # ------------------------------------------------------------------
    async def handle_feedback_callback(self, callback: types.CallbackQuery,
                                        state: FSMContext) -> None:
        """Обработка кнопок оценки ответа (rate_*/rated_*/fb_comment_*).

        Форматы callback_data (turn_uid — 18-значный bigint из uid_gen):
        - ``rate_{user_id}_{turn_uid}_{up|down}`` — оценка хода (хранится
          от имени нажавшего, callback.from_user.id; встроенный user_id —
          быстрый фильтр «автор вопроса» для групповых чатов, финальная
          проверка владельца — в engine.rate_turn по мете хода);
        - ``rated_{user_id}_{turn_uid}`` — кнопка «✅ Оценено» (no-op,
          чтобы нажатие не висело без ответа Telegram);
        - ``fb_comment_{user_id}_{turn_uid}`` — «💬 Комментарий»: переход
          в FSM-ввод комментария.

        После успешной оценки клавиатура сообщения заменяется на
        «✅ Оценено» + «💬 Комментарий» (edit_reply_markup).
        """
        if not callback.from_user:
            await callback.answer(
                "Ошибка: не удалось определить пользователя.",
                show_alert=True,
            )
            return
        user_id = str(callback.from_user.id)
        parts = (callback.data or "").split("_")

        # «✅ Оценено» — заглушка: только гасим spinner кнопки.
        if parts and parts[0] == "rated":
            await callback.answer()
            return

        if len(parts) == 4 and parts[0] == "fb" and parts[1] == "comment":
            if parts[2] != user_id:
                await callback.answer(
                    "Комментарий доступен автору оценки.", show_alert=True,
                )
                return
            if not parts[3].isdigit():
                logger.warning(
                    "Некорректный callback комментария: %r", callback.data,
                )
                await callback.answer()
                return
            await state.set_state(FeedbackState.commenting)
            await state.update_data(feedback_turn_uid=int(parts[3]))
            await callback.answer()
            if callback.message:
                await callback.message.answer(
                    "💬 Напишите комментарий к оценке — что устроило или "
                    "не устроило в ответе.\n"
                    "Отмена: /stop или любая команда.",
                )
            return

        if len(parts) == 4 and parts[0] == "rate":
            embedded_user, turn_uid_raw, rating = parts[1], parts[2], parts[3]
            if embedded_user != user_id:
                await callback.answer(
                    "Оценить ответ может только автор вопроса.",
                    show_alert=True,
                )
                return
            if not turn_uid_raw.isdigit():
                logger.warning(
                    "Некорректный callback оценки: %r", callback.data,
                )
                await callback.answer()
                return
            turn_uid = int(turn_uid_raw)
            chat_id = (
                str(callback.message.chat.id) if callback.message else user_id
            )
            ok, reply = await self.engine.rate_turn(
                user_id, chat_id, turn_uid, rating,
            )
            if ok and callback.message:
                markup = self._to_markup(_feedback_done_markup(
                    turn_uid, user_id,
                ))
                try:
                    await callback.message.edit_reply_markup(reply_markup=markup)
                except TelegramBadRequest as e:
                    # Клавиатура уже изменена/сообщение удалено — оценка
                    # сохранена, косметика не критична.
                    logger.warning(
                        "Не удалось обновить клавиатуру оценки: %s", e,
                    )
            await callback.answer(
                reply, show_alert=not ok,
            )
            return

        await callback.answer()

    async def process_feedback_comment(self, message: types.Message,
                                        state: FSMContext) -> None:
        """FSM: пользователь вводит комментарий к своей оценке ответа."""
        text = (message.text or "").strip()

        # Команда вместо комментария — отменяем ввод и отдаём её роутеру.
        if text.startswith("/"):
            await state.clear()
            await self.handle_message(message, state)
            return

        if not text:
            await message.answer(
                "⚠️ Комментарий не может быть пустым. "
                "Отправьте /stop для отмены ввода.",
            )
            return

        data = await state.get_data()
        turn_uid = data.get("feedback_turn_uid")
        if not isinstance(turn_uid, int) or turn_uid <= 0:
            await state.clear()
            await message.answer(
                "Сессия ввода комментария истекла — поставьте оценку заново.",
            )
            return

        user_id = str(message.from_user.id)
        ok, reply = await self.engine.save_feedback_comment(
            user_id, turn_uid, text,
        )
        await state.clear()
        await message.answer(("💬 " if ok else "⚠️ ") + reply)

    # ------------------------------------------------------------------
    # Не-текстовые сообщения
    # ------------------------------------------------------------------
    async def handle_non_text(self, message: types.Message) -> None:
        """Ответ на не-текстовое сообщение (кроме фото): бот понимает только текст."""
        await message.answer("⚠️ Я понимаю только текстовые сообщения. Напишите вопрос словами.")

    # ------------------------------------------------------------------
    # Изображения
    # ------------------------------------------------------------------
    async def handle_photo(self, message: types.Message, state: FSMContext) -> None:
        """Обработка фотографии: скачивает её и передаёт в ядро вместе с подписью."""
        user_id = str(message.from_user.id)
        caption = (message.caption or "").strip()

        is_admin = await asyncio.to_thread(self.user_manager.is_admin, user_id)
        is_active = False
        if not is_admin:
            is_active = await asyncio.to_thread(
                self.user_manager.is_user_active, user_id
            )
        if not is_admin and not is_active:
            await self.handle_start_or_unknown(message, state)
            return

        # Команду в подписи к фото не поддерживаем: /db, /sql и т.п.
        # ожидают текст, а не изображение.
        if caption.startswith("/"):
            await message.answer(
                "⚠️ Команды отправляйте отдельным сообщением, без изображения."
            )
            return

        if not message.photo:
            await message.answer("⚠️ Не удалось получить изображение.")
            return

        # message.photo отсортирован по возрастанию размера — берём лучшее.
        photo = message.photo[-1]
        if photo.file_size and photo.file_size > self.max_image_bytes:
            await message.answer(
                "⚠️ Изображение слишком большое "
                f"(максимум {self.max_image_bytes // (1024 * 1024)} МБ)."
            )
            return

        try:
            file = await self.bot.get_file(photo.file_id)
            buffer = await self.bot.download_file(file.file_path)
            image_base64 = base64.b64encode(buffer.read()).decode("ascii")
        except Exception as e:
            logger.error("Не удалось скачать изображение из Telegram: %s", e)
            await message.answer(
                "⚠️ Не удалось загрузить изображение. Попробуйте ещё раз."
            )
            return

        async def send_status(status_text: str) -> None:
            """Промежуточный статус CoT с троттлингом STATUS_MIN_INTERVAL_SEC."""
            now = time.monotonic()
            last = self._last_status_sent_at.get(user_id, 0.0)
            if now - last < self._status_min_interval_sec:
                return
            self._last_status_sent_at[user_id] = now

            safe_status = sanitize_telegram_html(status_text)
            try:
                await message.answer(safe_status, parse_mode="HTML")
            except Exception as e:
                logger.warning(
                    "Failed to send status with HTML (%s), retrying as plain text",
                    e,
                )
                try:
                    await message.answer(status_text, parse_mode=None)
                except Exception as e2:
                    logger.warning("Failed to send status: %s", e2)

        await self._ensure_bot_identity()
        msg = ChatMessage(
            user_id=user_id,
            chat_id=str(message.chat.id),
            text=caption or "Проанализируй это изображение.",
            platform="telegram",
            bot_id=self.bot_username,
            image_base64=image_base64,
            status_callback=send_status,
        )

        session_state = self.engine.sessions.get(user_id)

        async def run_and_reply() -> None:
            """Фоновая задача: обработка сообщения движком и отправка результата."""
            try:
                result: ChatResponse = await self.engine.process_message(msg)
                await self._send_long_message(
                    message, result.text, reply_markup=result.reply_markup,
                )
            except asyncio.CancelledError:
                try:
                    await message.answer("⛔ Выполнение прервано командой /stop.")
                except Exception:
                    pass
                raise
            except Exception as e:
                logger.exception("Error in photo task: %s", e)
                try:
                    await message.answer(
                        "⚠️ Произошла ошибка при обработке изображения."
                    )
                except Exception:
                    pass
            finally:
                self._last_status_sent_at.pop(user_id, None)
                if session_state.current_task is asyncio.current_task():
                    session_state.current_task = None

        if session_state.current_task and not session_state.current_task.done():
            await message.answer(
                "⏳ Пожалуйста, дождитесь ответа или отправьте /stop для отмены."
            )
            return

        task = asyncio.create_task(run_and_reply())
        session_state.current_task = task

    # ------------------------------------------------------------------
    # Обработка входящего текста
    # ------------------------------------------------------------------
    async def handle_message(self, message: types.Message, state: FSMContext) -> None:
        """Обработка входящего текстового сообщения."""
        user_id = str(message.from_user.id)
        text = (message.text or "").strip()

        command_word = text.split()[0].lower() if text else ""
        is_service = command_word in SERVICE_COMMANDS

        if not is_service:
            is_admin = await asyncio.to_thread(self.user_manager.is_admin, user_id)
            is_active = False
            if not is_admin:
                is_active = await asyncio.to_thread(
                    self.user_manager.is_user_active, user_id
                )
            if not is_admin and not is_active:
                await self.handle_start_or_unknown(message, state)
                return

        async def send_status(status_text: str):
            """Промежуточный статус CoT с троттлингом STATUS_MIN_INTERVAL_SEC."""
            now = time.monotonic()
            last = self._last_status_sent_at.get(user_id, 0.0)
            if now - last < self._status_min_interval_sec:
                return
            self._last_status_sent_at[user_id] = now

            # status_text формирует LLM (по промпту — <b>/<code>). Полный
            # html.escape превратил бы теги в &lt;b&gt;, поэтому применяем
            # санитайзер: безопасные теги остаются, опасные экранируются.
            safe_status = sanitize_telegram_html(status_text)
            try:
                await message.answer(safe_status, parse_mode="HTML")
            except Exception as e:
                # Fallback: некорректная разметка (незакрытый тег, одиночный
                # '<') — шлём без parse_mode, чтобы бот не упал.
                logger.warning(
                    "Failed to send status with HTML (%s), retrying as plain text",
                    e,
                )
                try:
                    await message.answer(status_text, parse_mode=None)
                except Exception as e2:
                    logger.warning("Failed to send status: %s", e2)

        await self._ensure_bot_identity()
        msg = ChatMessage(
            user_id=user_id,
            chat_id=str(message.chat.id),
            text=text,
            platform="telegram",
            bot_id=self.bot_username,
            status_callback=send_status,
        )

        session_state = self.engine.sessions.get(user_id)

        async def run_and_reply():
            """Фоновая задача: обработка фото движком и отправка результата."""
            try:
                result: ChatResponse = await self.engine.process_message(msg)
                await self._send_long_message(
                    message, result.text, reply_markup=result.reply_markup,
                )
            except asyncio.CancelledError:
                try:
                    await message.answer("⛔ Выполнение прервано командой /stop.")
                except Exception:
                    pass
                raise
            except Exception as e:
                logger.exception("Error in background task: %s", e)
                try:
                    await message.answer("⚠️ Произошла ошибка при выполнении запроса.")
                except Exception:
                    pass
            finally:
                self._last_status_sent_at.pop(user_id, None)
                if session_state.current_task is asyncio.current_task():
                    session_state.current_task = None

        if session_state.current_task and not session_state.current_task.done():
            await message.answer("⏳ Пожалуйста, дождитесь ответа или отправьте /stop для отмены.")
            return

        task = asyncio.create_task(run_and_reply())
        session_state.current_task = task

    # ------------------------------------------------------------------
    # Отправка длинных сообщений
    # ------------------------------------------------------------------
    async def _answer_html(self, message: types.Message, text: str,
                            reply_markup=None) -> None:
        """Отправляет текст с parse_mode="HTML" и (опционально) клавиатурой.

        Текст ответа LLM прогоняется через sanitize_telegram_html(): опасные
        теги экранируются, безопасные (<b>, <i>, <code>, <pre>…) остаются.
        Если Telegram отверг разметку (например, тег разорван нарезкой
        длинного сообщения), повторяем отправку без parse_mode — пользователь
        должен получить ответ в любом случае.
        """
        markup = self._to_markup(reply_markup)
        safe_text = sanitize_telegram_html(text)
        try:
            await message.answer(safe_text, parse_mode="HTML", reply_markup=markup)
        except TelegramBadRequest as e:
            logger.warning("HTML-разметка отклонена Telegram (%s), шлю как текст", e)
            await message.answer(text, parse_mode=None, reply_markup=markup)

    async def _send_long_message(self, message: types.Message, text: str,
                                  reply_markup=None) -> None:
        """Отправить длинный текст частями; reply_markup — только на последней."""
        parts = _split_long_text(text, MAX_MESSAGE_LENGTH)

        for i, part in enumerate(parts):
            is_last = i == len(parts) - 1
            await self._answer_html(
                message, part,
                reply_markup=reply_markup if is_last else None,
            )
            if not is_last:
                await asyncio.sleep(0.3)

    # ------------------------------------------------------------------
    # Публичные методы (интерфейс BaseChatInterface)
    # ------------------------------------------------------------------
    async def send_message(self, chat_id: str, text: str) -> None:
        """Отправка текста в чат (BaseChatInterface); при отказе HTML — повтор без parse_mode."""
        safe_text = sanitize_telegram_html(text)
        try:
            await self.bot.send_message(
                chat_id=int(chat_id), text=safe_text, parse_mode="HTML",
            )
        except TelegramBadRequest as e:
            logger.warning("HTML-разметка отклонена Telegram (%s), шлю как текст", e)
            await self.bot.send_message(
                chat_id=int(chat_id), text=text, parse_mode=None,
            )

    async def send_image(self, chat_id: str, image_path: str) -> None:
        """Отправка изображения по пути в чат (BaseChatInterface)."""
        await self.bot.send_photo(
            chat_id=int(chat_id),
            photo=FSInputFile(image_path),
        )

    async def close(self) -> None:
        """Закрытие Telegram-сессии (graceful shutdown)."""
        await self.bot.session.close()