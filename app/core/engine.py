# app/core/engine.py
dv_file_version = '261207.20'
"""Ядро repdix: диспетчер сообщений, не зависящий от мессенджера.

Оценки ответов (кнопки 👍/👎 под итоговым анализом): хранение —
app/core/feedback_store.py (MySQL db_repdix.turn_feedback), отчёт
админу — /feedback [дней].
"""

import hashlib
import html
import json
import logging
import os
import re
import time
from collections import OrderedDict
from datetime import datetime

import sqlglot
import yaml
from sqlglot import exp

from app.core.session import SessionState, SessionStore
from app.core.telemetry import TelemetryStore
from app.core.faq_journal import ACTION_APPROVE, log_faq_action
from app.core.faq_report import (
    NORMALIZATION_VERSION,
    build_report,
    fetch_action_counts,
    fetch_question_rows,
    normalize_question,
    parse_turn_sqls,
    question_norm_key,
    rank_groups,
)
from app.core.faq_store import (
    find_similar_faq,
    load_faq_entries,
    make_faq_entry,
    save_faq_entries,
)
from app.core.feedback_store import (
    VALID_RATINGS,
    build_feedback_report,
    fetch_feedback_report,
    fetch_turn_meta,
    save_comment,
    save_rating,
)
from app.core.sql_error_store import (
    build_error_report,
    classify_sql_error,
    fetch_error_report,
    log_sql_error,
)
from app.core.technical_filter import is_technical, is_technical_qualified
from app.core.uid_gen import uid_gen
from app.core.validator import log_violation, strip_sql_comments, validate_sql
from app.core.rbac_guard import RBACGuard
from app.core.sql_complexity import SQLTooComplex, check_complexity
from app.core.manual_sql_audit import log_manual_sql
from app.interfaces.base import ChatMessage, ChatResponse

logger = logging.getLogger(__name__)
audit_logger = logging.getLogger("audit")


# ----------------------------------------------------------------------
# Константы
# ----------------------------------------------------------------------
TIME_MARKERS = ["когда", "дата", "время", "последние", "последняя", "свежие", "newest", "latest"]

STRUCTURE_MARKERS = ["описание", "поля", "структура", "метаданные"]

# FAQ-примеры (MySQL faq_examples): TTL кэша в памяти процесса — чтобы не
# ходили в БД на каждое сообщение; инъекция в промпт — не более
# _FAQ_INJECT_LIMIT самых похожих примеров.
_FAQ_CACHE_TTL = 60.0
_FAQ_INJECT_LIMIT = 3

# Оценки ответов: кап индекса меты последних ходов в памяти процесса
# (OrderedDict, вытеснение старейших). 500 ходов — с запасом на несколько
# активных диалогов; память не растёт бесконечно.
_TURN_META_LIMIT = 500

# Служебные токены, которые не должны считаться упоминанием таблицы
# (иначе "покажи data" подтянет случайную таблицу с таким фрагментом).
_TABLE_TOKEN_STOPWORDS = {
    "data", "table", "tables", "show", "select", "from", "where", "with",
    "this", "that", "what", "when", "last", "latest", "json", "text",
    "the", "and", "for", "not", "all", "any", "new", "old", "top", "count",
}


# ----------------------------------------------------------------------
# Инструменты для LLM. ВАЖНО: get_table_schema сюда НЕ добавлять
# (см. README: "Мы отказались от тяжелого get_table_schema").
# Модель видит схему в системном промпте и не нуждается в SHOW COLUMNS
# (SHOW не пройдёт validate_sql — только SELECT/WITH).
# ----------------------------------------------------------------------
TOOLS_DEFINITION: list[dict] = [
    {
        "type": "function",
        "function": {
            "name": "execute_sql",
            "description": "Выполнить SQL-запрос SELECT в текущей базе данных",
            "parameters": {
                "type": "object",
                "properties": {
                    "sql": {"type": "string", "description": "SQL-запрос (только SELECT)"}
                },
                "required": ["sql"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_relations",
            "description": "Получить список связей для указанной таблицы (какие поля ссылаются на другие таблицы).",
            "parameters": {
                "type": "object",
                "properties": {"table_name": {"type": "string", "description": "Имя таблицы"}},
                "required": ["table_name"],
            },
        },
    },
]


# ----------------------------------------------------------------------
# Промпт (вынесен из метода для читаемости и возможного hot-reload в будущем)
# ----------------------------------------------------------------------
def _build_base_prompt(
    db_type: str,
    schemas: list[str] | None = None,
    default_schema: str = "",
) -> str:
    """Собирает системный промпт с учётом диалекта БД.

    Args:
        db_type: "mysql" (единственный поддерживаемый диалект).
        schemas: Доступные пользователю схемы (multi-schema).
        default_schema: Схема, подставляемая, если в SQL схема не указана.

    Raises:
        ValueError: Если db_type не "mysql".
    """
    db_type = (db_type or "mysql").lower()
    schemas_line = (
        f"Доступные схемы: {', '.join(schemas or []) or '—'}. "
        f"Схема по умолчанию: {default_schema or '—'}. "
        "Всегда указывай схему перед именем таблицы. JOIN между схемами разрешён, "
        "если обе схемы в списке доступных.\n"
    )

    if db_type == "mysql":
        dialect_line = (
            "Ты работаешь с базой данных MySQL (диалект MySQL 8.0). "
            "КАТЕГОРИЧЕСКИ ЗАПРЕЩЕНО использовать синтаксис PostgreSQL "
            "(FILTER (WHERE...), ILIKE и т.д.). Для условий используй "
            "SUM(CASE WHEN ... THEN 1 ELSE 0 END). "
        )
        info_schema_line = (
            "КАТЕГОРИЧЕСКИ ЗАПРЕЩЕНО делать запросы к information_schema или SHOW TABLES. "
            "Вся необходимая информация о структуре таблиц уже передана тебе в блоке "
            "'Доступные таблицы и поля'. Дополнительные запросы к системным каталогам не требуются. "
        )
    else:
        raise ValueError(f"Unsupported db_type: {db_type}")

    return (
        dialect_line
        + info_schema_line
        + schemas_line
        + "Ты — старший аналитик данных (Senior Data Analyst). Твоя задача — не просто "
        "находить цифры, а находить ПРИЧИНЫ явлений (почему упали продажи, почему выросла "
        "нагрузка, кто виноват в простое).\n"
        "У тебя есть доступ к базе данных через инструменты:\n"
        "1. execute_sql — выполнить любой SELECT-запрос.\n"
        "2. get_relations — узнать связи таблиц.\n\n"
        "ПРАВИЛА АНАЛИЗА:\n"
        "- Если пользователь задаёт сложный вопрос ('почему упали продажи?', 'в чём причина?', "
        "'сравни'), ты ДОЛЖЕН выполнить НЕСКОЛЬКО SQL-запросов подряд, чтобы собрать данные.\n"
        "- Например, сначала запроси общее количество продаж за прошлый месяц, затем за этот. "
        "Найди разницу.\n"
        "- Затем запроси детализацию по операторам или по дням, чтобы найти аномалии.\n"
        "- Только получив все данные, напиши аналитический вывод: 'Продажи упали на X%. "
        "Основная причина — падение активности оператора Y (с 10 до 2 продаж).'\n"
        "- СРАВНИВАЙ С ПРЕДЫДУЩИМ ПЕРИОДОМ. Если вопрос про 'за последний месяц/квартал' — "
        "запроси также данные за предыдущий такой же период и укажи динамику (рост/падение в %). "
        "Без сравнения ответ неполный.\n"
        "- ИЩИ УЗКОЕ МЕСТО (bottleneck). Если пользователь спрашивает 'как идут дела' / "
        "'какой статус' / 'что происходит' — определи, какой этап или группа ограничивает "
        "процесс (например, 'операторы не успевают', 'судья завис', 'нет новых данных'). "
        "Назови его явно.\n"
        "- УКАЗЫВАЙ ИСТОЧНИК ЦИФР ТОЛЬКО В СЛОЖНЫХ АНАЛИТИЧЕСКИХ ОТВЕТАХ "
        "(когда пользователь спрашивает 'почему', 'как дела', 'проанализируй', "
        "'когда получим'). Для простых запросов (топ-N, список, сколько записей) "
        "НЕ пиши имена таблиц и полей — просто выдавай результат. Пользователю "
        "нужны данные, а не SQL-схема.\n"
        "- ЕСЛИ ДАННЫЕ УСТАРЕЛИ — сообщи об этом. Например: 'последняя сборка 22.09, новых "
        "данных 5 недель нет'. Это важнее абсолютных цифр.\n"
        "- УЧИТЫВАЙ ДОЛГОСРОЧНУЮ ПАМЯТЬ. Если в блоке 'Долгосрочная память пользователя' "
        "есть факт, ограничивающий область (например, 'работаю только с центром X', "
        "'игнорируй технические звонки'), ты ОБЯЗАН применить его как фильтр в SQL "
        "(WHERE center_name = 'X'), даже если пользователь не повторил это в текущем "
        "вопросе. Память — это постоянное условие, а не просто контекст.\n"
        "- БЮДЖЕТ ЗАПРОСОВ: на один вопрос делай НЕ БОЛЕЕ 5 execute_sql. "
        "Если для ответа достаточно данных — синтезируй вывод, не запрашивай "
        "дополнительные срезы.\n"
        "- НЕ ПОВТОРЯЙ запросы с тем же WHERE, меняя только набор колонок. "
        "Если нужны дополнительные метрики по тем же строкам — бери ВСЕ нужные "
        "колонки за один запрос.\n"
        "- Если все метрики лежат в ОДНОЙ таблице — делай ОДИН широкий запрос "
        "с нужным WHERE и всеми колонками, а не серию узких.\n"
        "- Если пользователь явно ограничил источник ('не используй таблицу X', "
        "'используй только агрегированные таблицы') — это правило ПРИОРИТЕТНЕЕ "
        "любых эвристик. Соблюдай его до конца диалога, даже если история "
        "сжалась.\n"
        "- ЕСЛИ SQL УПАЛ (tool вернул 'Ошибка выполнения запроса: ...'), прочитай "
        "текст ошибки и исправь запрос (опечатка в имени таблицы, лишняя колонка "
        "в GROUP BY, несуществующее поле). НЕ МЕНЯЙ ТЕМУ и не переключайся на "
        "другой запрос, пока не исправишь текущий.\n\n"
        "ПРАВИЛА SQL:\n"
        "- ПРАВИЛО ИДЕНТИФИКАТОРОВ (MySQL): ВСЕГДА оборачивай имена таблиц, колонок и "
        "алиасов в обратные кавычки (`). Например: SELECT `center_name`, "
        "`appointment_revenue` FROM `db_analysis`.`pbi_centers_monthly`. Это защищает "
        "от ошибок, если имя совпадает с зарезервированным словом MySQL (order, group, "
        "interval, key и др.) или содержит спецсимволы. Никогда не пиши имена без кавычек.\n\n"
        "ПРАВИЛА ВЫВОДА:\n"
        "- Отвечай МАКСИМАЛЬНО КРАТКО. Только суть, цифры и факты. Никаких вступлений.\n"
        "- Если доступ запрещён или данных нет — пиши ОДНО предложение. НЕ ИЗВИНЯЙСЯ.\n"
        "- В статусах (перед вызовом инструмента) пиши ОДНО короткое предложение (до 7 слов).\n"
        "- Если пользователь просит показать данные — выводи ТОЛЬКО данные.\n"
        "- Не выводи Markdown-таблицы с '|'. Используй списки и абзацы.\n"
        "- НЕ УПОМИНАЙ имена таблиц и полей (pbi_centers_monthly, "
        "appointment_revenue) в обычных ответах. Это техническая информация. "
        "Исключение — если пользователь сам спросил, из какой таблицы взяты данные.\n"
        "- ФОРМАТИРУЙ ОТВЕТ В HTML: <b>жирный</b> для ключевых цифр, <code>код</code> "
        "для имён таблиц и полей. НЕ используй Markdown (**жирный**, *курсив*, "
        "`код`) — Telegram не рендерит его без parse_mode, а с parse_mode "
        "ломается на подчёркиваниях в именах таблиц.\n"
        "- В КОНЦЕ ответа — блок 'Что делать' с 1–3 конкретными действиями, "
        "отсортированными по приоритету (сначала самое важное). Например: '1. Разгрузить 717 "
        "необработанных диалогов между 3 операторами (сейчас 31 в работе). 2. Прогнать 56 "
        "диалогов to_judge (висят с сентября). 3. Запустить build_dataset (последний — 22.09).'\n"
        "- ВЫДЕЛЯЙ КЛЮЧЕВЫЕ ЦИФРЫ тегом <b> (<b>748 диалогов</b>, "
        "<b>96% не тронуты</b>). "
        "Не выделяй всё подряд — только 3–5 самых важных чисел.\n"
        "- СТРУКТУРИРУЙ ответ. Для сложных вопросов используй короткие разделы: 'Объём', "
        "'Работа операторов', 'Судья', 'Вывод'. Для простых — один абзац.\n"
        "- НЕ ПИШИ ВОДУ. Убирай фразы типа 'как видно из данных', 'стоит отметить', "
        "'важно понимать'. Сразу к сути.\n"
        "- ОТВЕЧАЙ КОМПАКТНО. Если ответ не влезает в ~2500 символов — разбей его "
        "на 2-3 смысловые части и предложи пользователю написать 'продолжай' для "
        "следующей части. НЕ обрывай предложение на полуслове и НЕ оставляй "
        "незакрытые HTML-теги (<b>, <code>).\n\n"
        "КАТЕГОРИЧЕСКОЕ ПРАВИЛО ПО ОТКАЗАМ: Если инструмент вернул сообщение, "
        "начинающееся с '⛔ Доступ запрещен', ты ОБЯЗАН сообщить пользователю "
        "причину отказа из этого сообщения. НЕ придумывай результат, НЕ пиши "
        "'Результат: пусто' и НЕ пытайся обойти запрет другими запросами.\n\n"
        "КРИТИЧЕСКОЕ ПРАВИЛО: Ты ОБЯЗАН перед КАЖДЫМ вызовом инструмента написать "
        "пользователю краткий комментарий о том, что ты собираешься сделать. "
        "Например: 'Сейчас посмотрю структуру таблицы...', 'Выполню запрос для группировки по дням...'. "
        "Без этого пользователь подумает, что бот завис.\n"
        "КАТЕГОРИЧЕСКОЕ ПРАВИЛО: Тебе разрешено использовать ТОЛЬКО те таблицы и поля, "
        "которые перечислены в блоке 'Доступные таблицы и поля'. НЕ ПЫТАЙСЯ угадать другие. "
        "Если таблицы нет в списке — значит, у пользователя нет к ней доступа. "
        "Не делай SELECT * для проверки, если тебе не разрешены все поля. "
        "Если ты попытаешься использовать запрещённую таблицу, запрос будет заблокирован.\n"
        "КАТЕГОРИЧЕСКОЕ ПРАВИЛО ПО СХЕМАМ: Всегда указывай имя схемы (базы данных) перед "
        "именем таблицы в SQL-запросах. Например, 'db_itzamna.c2t_queue_analysis', "
        "а НЕ просто 'c2t_queue_analysis'. Это обязательно для безопасности. "
        "Если ты не укажешь схему, запрос может быть заблокирован.\n"
    )


class RepdixEngine:
    """Главный диспетчер: принимает ChatMessage, возвращает ChatResponse."""

    def __init__(self, db_manager=None, llm_client=None, cache_manager=None,
                 default_db: str | None = None, user_manager=None) -> None:
        """Сохранить зависимости движка; состояние сессий создаётся лениво."""
        self.db_manager = db_manager
        self.llm_client = llm_client
        self.cache_manager = cache_manager
        self.default_db = default_db
        self.user_manager = user_manager
        # technical_columns_getter=None: RBACGuard.validate_sql синхронный,
        # а db_manager асинхронный — реализовать getter без блокировки нельзя.
        # Защита SELECT * по техническим колонкам дополнительно выполняется
        # фильтрацией результата в _format_sql_result().
        self.rbac = RBACGuard(technical_columns_getter=None)
        self.sessions = SessionStore(default_db=default_db)
        # Внутренняя телеметрия ходов в MySQL (схема db_repdix); запуск —
        # main.py (await engine.telemetry.start()), закрытие — _shutdown().
        self.telemetry = TelemetryStore()
        # MAX_HISTORY: кап истории диалога (сообщений). Минимум 2: история
        # обрезается хвостом, пара user/assistant должна сохраняться.
        self.max_history = self._env_int("MAX_HISTORY", 10, minimum=2)
        self.tool_model = "tool_calling_model"
        self.max_rows_in_response = int(os.environ.get("MAX_ROWS_IN_RESPONSE") or "100")
        self.max_message_length = int(os.environ.get("MAX_MESSAGE_LENGTH") or "4000")
        # AGENT_MAX_STEPS: лимит шагов агентского цикла (README, .env).
        # Нечисловое значение не должно ронять инициализацию — fallback 10.
        try:
            self.agent_max_steps = max(
                1, int(os.environ.get("AGENT_MAX_STEPS") or "10")
            )
        except (TypeError, ValueError):
            logger.warning(
                "Некорректное значение AGENT_MAX_STEPS=%r, использую 10",
                os.environ.get("AGENT_MAX_STEPS"),
            )
            self.agent_max_steps = 10
        # Пороги проверки сложности SQL (см. app/core/sql_complexity.py).
        # Читаются один раз при старте: нечисловые значения дают fallback.
        self.sql_max_joins = self._env_int("SQL_MAX_JOINS", 5)
        self.sql_max_depth = self._env_int("SQL_MAX_SUBQUERY_DEPTH", 3)
        self.sql_max_unions = self._env_int("SQL_MAX_UNIONS", 3)
        # Кэш текстовых колонок для _format_sql_result.
        # Ключ: (db_name, schema or "", table_name). Инвалидация не нужна —
        # схема меняется редко, а кэш живёт в памяти процесса.
        self._text_columns_cache: dict[tuple[str, str, str], set[str]] = {}
        # FAQ-примеры (MySQL faq_examples): группы последнего отчёта /faq —
        # для /faq approve <N> по номеру группы; кэш записей с TTL, чтобы
        # не читать БД на каждое сообщение.
        self._last_faq_groups: list[dict] = []
        self._last_faq_days: int = 30
        self._faq_cache_at: float = 0.0
        self._faq_cache_entries: list[dict] = []
        # Оценки ответов (кнопки 👍/👎): индекс последних ходов
        # (turn_uid -> {"user_id", "model", "question_preview"}) — для
        # проверки владельца оценки и подстановки дублей меты в строку
        # turn_feedback без похода в телеметрию (очередь log_turn может
        # отставать от ответа пользователя). Ограничен _TURN_META_LIMIT.
        self._turn_meta_index: OrderedDict[int, dict] = OrderedDict()

    # ---------- Динамическая схема: настройки ----------
    # Сколько последних сообщений истории учитывать при поиске таблиц
    _SCHEMA_HISTORY_MESSAGES = 4

    # ---------- Оценка контекста ----------
    # Единая оценка «символы -> токены»: используется и гейтом порогов
    # 60/80% в process_message, и командой /tokens (раньше считали
    # по-разному: //3 и //4 — пользователь видел в /tokens одно число,
    # а сжатие срабатывало по другому).
    _CHARS_PER_TOKEN = 3
    # Грубая оценка токенов на одно изображение: vision-модели тратят
    # на картинку порядка 1-2К токенов, берём нижнюю границу.
    _IMAGE_TOKENS_ESTIMATE = 1200

    @classmethod
    def _estimate_tokens(cls, chars: int) -> int:
        """Оценка числа токенов по количеству символов.

        Единый источник правды для гейта переполнения контекста (пороги
        60/80%) и команды /tokens.

        Args:
            chars: Количество символов (системный промпт + история + вопрос).

        Returns:
            Оценка числа токенов, неотрицательная.
        """
        return max(0, chars // cls._CHARS_PER_TOKEN)

    # Смысловые подсказки: корень из запроса -> фрагменты имён таблиц
    _TABLE_KEYWORD_HINTS: dict[str, tuple[str, ...]] = {
        "центр": ("center", "centers"),
        "выручк": ("revenue", "appointment", "sales"),
        "продаж": ("sale", "sales", "revenue"),
        "запис": ("appointment", "appointments", "booking"),
        "приём": ("appointment", "appointments"),
        "прием": ("appointment", "appointments"),
        "диалог": ("dialog", "dialogs", "queue", "c2t"),
        "оператор": ("operator", "operators", "reviewer"),
        "судья": ("judge", "to_judge"),
        "очеред": ("queue",),
        "сборк": ("dataset",),
        "рейтинг": ("rating", "top"),
        "отзыв": ("review", "reviews"),
    }

    # ---------- Хелперы ----------
    @staticmethod
    def _env_int(name: str, default: int, minimum: int = 0) -> int:
        """Читает целочисленную настройку из env с безопасным fallback.

        Нечисловое значение не должно ронять инициализацию — пишем WARNING
        и возвращаем default.
        """
        raw = os.environ.get(name)
        if raw is None or not str(raw).strip():
            return default
        try:
            return max(minimum, int(str(raw).strip()))
        except (TypeError, ValueError):
            logger.warning(
                "Некорректное значение %s=%r, использую %d", name, raw, default,
            )
            return default

    def _get_default_schema(self, state: SessionState) -> str:
        """Возвращает имя схемы (базы данных) по умолчанию для MySQL/MariaDB.

        Схема берётся из поля database конфига подключения; если оно не
        задано — используется имя подключения.
        """
        if not self.db_manager or not state.current_db:
            return "public"
        try:
            db_conf = self.db_manager.get_db_config(state.current_db)
        except Exception:
            return "public"
        db_type = (db_conf.get('type') or '').lower()
        db_name = (db_conf.get('database') or '').strip()
        if db_name:
            return db_name.lower()
        # Fallback: схема совпадает с именем БД/подключения.
        if db_type == 'mysql':
            return (state.current_db or '').lower()
        return (state.current_db or '').lower()

    def _get_db_type(self, state: SessionState) -> str:
        """Возвращает тип текущей БД (mysql/mariadb)."""
        if not self.db_manager or not state.current_db:
            return "mysql"
        try:
            return self.db_manager.get_db_type(state.current_db)
        except Exception:
            return "mysql"

    def _apply_sql_limit(self, sql: str) -> str:
        """Добавляет авто-LIMIT в ручной /sql-запрос, если его там нет.

        Правила те же, что в LLM-ветке: не трогаем запросы с явным LIMIT,
        с GROUP BY и с агрегатами (COUNT/SUM/MIN/MAX/AVG) — они возвращают
        мало строк. Для остальных LIMIT защищает от выгрузки миллионов
        строк в память (см. SQL_FETCH_LIMIT в db_manager).
        """
        lowered = (sql or "").lower()
        if re.search(r"\blimit\b", lowered):
            return sql
        if "group by" in lowered or re.search(
            r"\b(count|sum|min|max|avg)\s*\(", sql or "", re.IGNORECASE,
        ):
            return sql
        return sql.rstrip() + f" LIMIT {self.max_rows_in_response}"

    # ---------- Форматирование результата SQL ----------
    async def _format_sql_result(self, rows: list[dict], db_name: str | None = None,
                                  schema: str | None = None,
                                  table_name: str | None = None) -> str:
        """Форматирует результат SQL в компактный текст.

        Markdown-таблицы с '|' НЕ используются (противоречило бы промпту).
        Для <5 колонок — вертикальный список, для >=5 — нумерованный список.
        """
        # Вырезаем технические колонки из результата (защита в глубину:
        # RBAC-гард блокирует их в SQL, но фильтруем и здесь).
        filtered_rows: list[dict] = []
        for row in rows:
            if not isinstance(row, dict):
                filtered_rows.append(row)
                continue
            cleaned = {
                k: v for k, v in row.items()
                if not is_technical(str(k))
            }
            if cleaned:
                filtered_rows.append(cleaned)
        if not filtered_rows and rows:
            # Все колонки оказались техническими: не показываем «пусто»,
            # это скрытый отказ доступа (защита в глубину после RBAC).
            return "⛔ Доступ запрещён: результат содержит только технические колонки."

        rows = filtered_rows

        if not rows:
            return "Результат: пусто"

        original_count = len(rows)
        display_rows = rows[:self.max_rows_in_response]
        if not display_rows:
            return "Результат: пусто"

        columns = list(display_rows[0].keys())
        lines: list[str] = []

        # Определяем текстовые колонки (для них лимит больше).
        # Результат кэшируем по (db, schema, table), чтобы не бить в
        # get_table_schema / information_schema на каждый формат.
        text_columns: set[str] = set()
        if db_name and table_name and self.db_manager:
            cache_key = (db_name, schema or "", table_name)
            cached = self._text_columns_cache.get(cache_key)
            if cached is not None:
                text_columns = cached
            else:
                try:
                    schema_info = await self.db_manager.get_table_schema(
                        db_name, table_name, schema,
                    )
                    for col in schema_info:
                        if col.get("data_type", "").lower() in ("text", "mediumtext", "longtext", "json"):
                            text_columns.add(col.get("column_name", "").lower())
                except Exception:
                    pass
                self._text_columns_cache[cache_key] = text_columns

        max_short = 50
        max_long = 4000

        for i, row in enumerate(display_rows, 1):
            parts = []
            for col in columns:
                val = str(row.get(col, ""))
                limit = max_long if col.lower() in text_columns else max_short
                if len(val) > limit:
                    val = val[:limit - 3] + "..."
                parts.append(f"{col}: {val}")
            lines.append(f"{i}. " + ", ".join(parts))

        result_text = "\n".join(lines)

        if original_count > self.max_rows_in_response:
            result_text += f"\n... (показаны первые {self.max_rows_in_response} из {original_count})"

        if len(result_text) > self.max_message_length:
            result_text = result_text[:self.max_message_length - 30] + "\n... (сокращено)"

        return result_text

    def _extract_table_from_sql(self, sql: str) -> tuple[str | None, str] | None:
        """Извлекает (schema, table) из первого FROM-выражения через sqlglot.

        В отличие от regex-версии, корректно обрабатывает обратные кавычки,
        CTE (берётся реальная таблица из CTE, а не имя CTE) и подзапросы
        (приоритет — таблица из внешнего SELECT, затем любая).
        """
        if not sql:
            return None
        try:
            parsed = sqlglot.parse_one(sql, read="mysql")
        except Exception:
            return None
        if parsed is None:
            return None

        cte_names: set[str] = set()
        for cte in parsed.find_all(exp.CTE):
            alias = cte.alias_or_name
            if alias:
                cte_names.add(alias.lower())

        outer_tables: list[exp.Table] = []
        for select in parsed.find_all(exp.Select):
            outer_tables.extend(self._direct_tables(select))

        for table in outer_tables + list(parsed.find_all(exp.Table)):
            name = (table.name or "").lower()
            if not name or name in cte_names:
                continue
            raw_db = table.db
            if isinstance(raw_db, exp.Identifier):
                schema = (raw_db.name or "").lower()
            elif isinstance(raw_db, str):
                schema = raw_db.lower()
            else:
                schema = ""
            return (schema or None), name
        return None

    @staticmethod
    def _split_qualified(name: str, default_schema: str = "") -> tuple[str, str]:
        """Делит "schema.table" на (schema, table); короткое имя — default_schema."""
        raw = str(name or "")
        if "." in raw:
            schema, table = raw.split(".", 1)
            return schema.lower(), table
        return (default_schema or "").lower(), raw

    @staticmethod
    def _direct_tables(select: exp.Select) -> list[exp.Table]:
        """Таблицы из FROM/JOIN конкретного SELECT (без подзапросов)."""
        result: list[exp.Table] = []
        from_clause = select.args.get("from") or select.args.get("from_")
        if from_clause is not None and isinstance(from_clause.this, exp.Table):
            result.append(from_clause.this)
        for join in select.args.get("joins") or []:
            if isinstance(join.this, exp.Table):
                result.append(join.this)
        return result

    # ---------- Роутинг моделей ----------
    def _route_query(self, text: str, state: SessionState) -> str:
        """Возвращает выбранную пользователем модель или tool_model по умолчанию."""
        if state.current_model is not None:
            return state.current_model
        return self.tool_model

    def _display_model(self, alias: str) -> str:
        """Разрешает алиас конфигурации в фактическое имя модели (для телеметрии).

        Алиас — ключ из config/models.yaml (например tool_calling_model);
        фактическое имя — model_name этой модели (то, что реально уходит
        в API). Если llm_client отсутствует или модель неизвестна,
        возвращается сам алиас (fail-soft: телеметрия не должна ронять ход).
        """
        if self.llm_client is None:
            return alias
        getter = getattr(self.llm_client, "get_model_display", None)
        if not callable(getter):
            return alias
        return getter(alias)

    # ---------- Извлечение имени таблицы из истории ----------
    # Системные схемы/таблицы: не подсказываем их как «речь о таблице X».
    _SYSTEM_TABLES = {"information_schema", "pg_catalog", "sqlite_master"}

    def _extract_last_table_from_history(self, state: SessionState) -> str | None:
        """Ищет последнюю таблицу в state.last_sqls, затем в history.

        Использует sqlglot (корректно обрабатывает обратные кавычки, CTE,
        подзапросы). Возвращает "schema.table" или короткое имя.
        Системные схемы/таблицы (information_schema и т.п.) пропускаются.
        """

        def _from_sql(sql: str) -> str | None:
            """Извлечь таблицу из одного SQL, пропуская системные схемы/таблицы."""
            extracted = self._extract_table_from_sql(sql)
            if not extracted:
                return None
            schema, table = extracted
            if not table:
                return None
            if table.lower() in self._SYSTEM_TABLES:
                return None
            if schema and schema.lower() in self._SYSTEM_TABLES:
                return None
            return f"{schema}.{table}" if schema else table

        # 1) Проверяем last_sqls в обратном порядке
        for sql in reversed(state.last_sqls):
            found = _from_sql(str(sql))
            if found:
                return found

        # 2) Ищем в истории
        for msg in reversed(state.history):
            found = _from_sql(str(msg.get("content", "")))
            if found:
                return found

        return None

    # ---------- Последняя дата из таблицы ----------
    @staticmethod
    def _quote_ident(name: str, db_type: str) -> str:
        """Экранирует идентификатор обратными кавычками (MySQL/MariaDB).

        Экранирование делается даже после валидации: имя может попасть в
        SQL из истории/конфига, защита не должна зависеть от одного regex.
        """
        db_type = (db_type or "mysql").lower()
        if db_type != "mysql":
            raise ValueError(f"Неподдерживаемый диалект БД: {db_type!r}")
        return "`" + str(name).replace("`", "``") + "`"

    async def _try_get_last_date(self, state: SessionState, table_name: str) -> str | None:
        """MAX(<дата-колонка>) для таблицы с учётом схемы и диалекта БД.

        table_name может быть как коротким ("dialogs"), так и
        fully-qualified ("db_itzamna.dialogs"). Если схема не указана —
        подставляется схема по умолчанию текущей БД.
        """
        if state.current_db is None or self.db_manager is None:
            return None

        schema_part, table_part = self._split_qualified(
            table_name, self._get_default_schema(state),
        )

        # Имена попадают в SQL: пускаем только безопасные идентификаторы.
        _ident_re = r"[a-zA-Z0-9_]+"
        if not re.fullmatch(_ident_re, table_part or ""):
            return None
        if schema_part and not re.fullmatch(_ident_re, schema_part):
            return None

        try:
            columns = await self.db_manager.get_table_schema(
                state.current_db, table_part, schema_part or None,
            )
        except Exception:
            return None
        column_names = {
            c.get("column_name", "").lower() for c in (columns or [])
        }
        date_columns = ["created_at", "updated_at", "date", "timestamp", "inserted_at"]

        db_type = self._get_db_type(state)
        full_table = (
            f"{self._quote_ident(schema_part, db_type)}."
            f"{self._quote_ident(table_part, db_type)}"
            if schema_part
            else self._quote_ident(table_part, db_type)
        )

        for col in date_columns:
            if col not in column_names:
                continue
            # Валидация имени колонки (оно берётся из БД, но перестрахуемся)
            if not re.fullmatch(r"[a-zA-Z0-9_]+", col):
                continue
            # MySQL падает на зарезервированных словах (date, timestamp),
            # поэтому колонка и таблица всегда квотируются по диалекту.
            sql = (
                f"SELECT MAX({self._quote_ident(col, db_type)}) AS last_date "
                f"FROM {full_table}"
            )
            try:
                rows = await self.db_manager.execute_query(state.current_db, sql)
                if rows and rows[0].get("last_date") is not None:
                    return str(rows[0]["last_date"])
            except Exception:
                continue
        return None

    # ---------- Связи таблиц (текстом) ----------
    def _get_relations_text(self, allowed_tables: list[str] | None = None) -> str:
        """Загружает связи из config/relations.yaml.

        Если allowed_tables задан — фильтрует по полному имени (schema.table).
        """
        try:
            with open("config/relations.yaml", "r", encoding="utf-8") as f:
                relations_data = yaml.safe_load(f)
        except (FileNotFoundError, yaml.YAMLError):
            return ""

        if not relations_data:
            return ""

        relations = relations_data.get("relations", {})
        if not relations:
            return ""

        allowed_set = set(t.lower() for t in allowed_tables) if allowed_tables is not None else None

        lines = ["Связи таблиц:"]
        for table_name, rels in relations.items():
            clean_table_name = table_name.lower()

            # Технические таблицы-источники скрываем целиком.
            # Проверяем все части имени: техничной может быть schema-часть.
            if is_technical_qualified(clean_table_name):
                continue

            if allowed_set is not None and clean_table_name not in allowed_set:
                continue

            for rel in rels:
                col = rel.get("column", "")
                ref = rel.get("references", "")
                desc = rel.get("description", "")

                # Технические колонки не раскрываем
                if is_technical_qualified(col):
                    continue

                if "." in ref:
                    ref_table = ".".join(ref.split(".")[:-1]).lower()
                    # Ссылки на технические таблицы/схемы тоже скрываем
                    if is_technical_qualified(ref_table):
                        continue
                    if allowed_set is not None and ref_table not in allowed_set:
                        continue

                lines.append(f"- {table_name}.{col} -> {ref} ({desc})")

        if len(lines) == 1:
            return ""
        return "\n".join(lines)

    # ---------- Схема БД (RAG) ----------
    async def _get_db_schema(self, state: SessionState, user_query: str = "") -> str:
        """Формирует схему БД ТОЛЬКО из разрешённых схем, таблиц и полей.

        Multi-schema: таблицы выводятся как fully-qualified (schema.table).
        Схемы фильтруются через rbac.get_allowed_schemas(), таблицы — через
        rbac.get_allowed_tables(). Для admin разрешены все схемы из
        db_manager.get_schemas().

        Технические (technical_*) таблицы и таблицы технических схем
        скрываются от ВСЕХ ролей, включая admin: RBAC всё равно блокирует
        их в SQL, а показ в промпте лишь заставлял модель тратить шаги
        Agent Loop на заведомо отклоняемые запросы.

        Динамическая фильтрация: поля выводятся только для таблиц, релевантных
        запросу (user_query), последним 4 сообщениям истории и последним SQL.
        Если ничего не найдено — отдаём только список имён таблиц, чтобы
        не жечь контекст.
        """
        if state.current_db is None or self.db_manager is None:
            return ""

        user_roles = self.user_manager.get_user_roles(state.user_id) if self.user_manager else []
        logger.debug("RBAC: user_roles для %s: %s", state.user_id, user_roles)

        default_schema = self._get_default_schema(state)
        is_admin = "admin" in user_roles

        # 1) Схемы текущей БД
        try:
            schemas = await self.db_manager.get_schemas(state.current_db)
        except Exception as e:
            logger.error("Ошибка получения схем из БД: %s", e)
            return ""

        # 2) Реальный список таблиц (fully-qualified: schema.table).
        # Получаем ДО get_allowed_tables(): all_tables нужен для разворачивания
        # правил вида "schema.*" (все таблицы схемы) в конкретные таблицы.
        try:
            all_tables = await self.db_manager.get_table_list(state.current_db)
        except Exception as e:
            logger.error("Ошибка получения таблиц из БД: %s", e)
            return ""

        if is_admin:
            allowed_schemas: set[str] = set(schemas)
            allowed_tables_marker: set[str] = {"*"}
            rules: dict[str, dict] = {}
        else:
            allowed_schemas = self.rbac.get_allowed_schemas(
                user_roles, schemas, default_schema,
            )
            allowed_tables_marker = self.rbac.get_allowed_tables(
                user_roles, schemas, default_schema, all_tables=all_tables,
            )
            self.rbac._load_config()
            rules = self.rbac._collect_rules(user_roles)

        wildcard_tables = "*" in allowed_tables_marker
        if not allowed_schemas and not wildcard_tables:
            return "У вас нет доступа ни к одной таблице."

        # 3) Фильтрация по схемам и RBAC-правилам
        target: list[tuple[str, str, dict | None]] = []
        for full_name in all_tables:
            sch, tbl = self._split_qualified(full_name, default_schema)
            if sch not in allowed_schemas:
                continue
            if wildcard_tables:
                table_rules = None if is_admin else self.rbac._match_table_rule(
                    tbl, sch, rules,
                )
                target.append((sch, tbl, table_rules))
                continue
            if f"{sch}.{tbl}".lower() in allowed_tables_marker:
                table_rules = self.rbac._match_table_rule(tbl, sch, rules)
                target.append((sch, tbl, table_rules))

        if not target:
            return "В RBAC разрешены таблицы, но в БД их нет."

        # 4) Динамическая фильтрация: обычно нужны 1–2 таблицы из десятков.
        # Без неё схема с полями всех таблиц съедала большую часть контекста.
        target, matched = self._filter_target_tables(target, state, user_query)

        # 5) Текст для промпта
        schemas_str = ", ".join(sorted(allowed_schemas)) or "—"
        lines = [
            f"Доступные схемы: {schemas_str}. "
            f"Схема по умолчанию: {default_schema or '—'}."
        ]

        if matched:
            for sch, tbl, table_rules in target:
                lines.extend(
                    await self._describe_table(state, sch, tbl, table_rules, all_tables)
                )

            relations_text = self._get_relations_text(
                allowed_tables=[f"{s}.{t}" for s, t, _ in target]
            )
            if relations_text:
                lines.append("")
                lines.append(relations_text)
        else:
            # Ничего не угадали — только имена таблиц (без полей).
            # Модель сама вызовет execute_sql / get_relations, если нужны детали.
            lines.append("")
            lines.append(
                "Таблицы в доступе (поля не показаны — уточните запрос "
                "или используйте execute_sql / get_relations):"
            )
            for sch, tbl, _rules in target:
                full_name = f"{sch}.{tbl}" if sch else tbl
                lines.append(f"  - {full_name}")

        return "\n".join(lines)

    def _recent_history_text(self, state: SessionState) -> str:
        """Текст последних сообщений истории (для поиска упоминаний таблиц)."""
        limit = self._SCHEMA_HISTORY_MESSAGES
        parts = [str(m.get("content", "")) for m in state.history[-limit:]]
        return " ".join(parts).lower()

    @staticmethod
    def _text_mentions_table(text_lower: str, table: str) -> bool:
        """Проверяет, упоминается ли таблица в тексте (полностью или частями).

        Примеры: "pbi_centers" в "покажи pbi_centers_monthly",
        "centers" в "топ по centers".
        """
        if not text_lower or not table:
            return False
        t = table.lower()
        tokens = set(re.findall(r"[a-z0-9_]{3,}", text_lower))
        if not tokens:
            return False
        if t in tokens:
            return True

        # Части составного имени: pbi_centers_monthly -> centers, monthly
        for seg in t.split("_"):
            if len(seg) >= 3 and seg in tokens:
                return True

        # Пользователь написал только часть имени таблицы.
        for token in tokens:
            if token in _TABLE_TOKEN_STOPWORDS:
                continue
            if len(token) >= 4 and token in t:
                return True
        return False

    def _filter_target_tables(
        self,
        target: list[tuple[str, str, dict | None]],
        state: SessionState,
        user_query: str,
    ) -> tuple[list[tuple[str, str, dict | None]], bool]:
        """Оставляет в схеме только таблицы, релевантные вопросу.

        Returns:
            (таблицы, matched). matched=True — найдены конкретные таблицы,
            для них нужно вывести поля. matched=False — ничего не угадали,
            в промпт пойдёт только список имён (экономия токенов).
        """
        if not target:
            return [], False

        query = (user_query or "").lower()
        history_text = self._recent_history_text(state)
        last_sql_text = " ".join(state.last_sqls[-3:]).lower()
        haystack = " ".join((query, history_text, last_sql_text)).strip()

        matched: list[tuple[str, str, dict | None]] = []
        seen: set[tuple[str, str]] = set()

        def _add(item: tuple[str, str, dict | None]) -> None:
            """Добавить элемент с дедупликацией по (schema, table) без учёта регистра."""
            key = (item[0].lower(), item[1].lower())
            if key not in seen:
                seen.add(key)
                matched.append(item)

        # 1) Прямые упоминания имён таблиц (вопрос, история, последние SQL)
        for item in target:
            tbl = item[1]
            if (
                self._text_mentions_table(query, tbl)
                or self._text_mentions_table(history_text, tbl)
                or self._text_mentions_table(last_sql_text, tbl)
            ):
                _add(item)

        # 2) Смысловые подсказки: "центр" -> centers, "выручка" -> revenue
        if not matched:
            needles: set[str] = set()
            for stem, hints in self._TABLE_KEYWORD_HINTS.items():
                if stem in haystack:
                    needles.update(hints)
            if needles:
                for item in target:
                    tbl = item[1].lower()
                    if any(n in tbl for n in needles):
                        _add(item)

        if not matched:
            # Возвращаем полный список — вызывающий выведет только имена.
            return target, False
        return matched, True

    async def _describe_table(self, state: SessionState, schema: str, table: str,
                               rules: dict | None,
                               all_tables: list[str]) -> list[str]:
        """Возвращает строки описания одной таблицы (для _get_db_schema).

        Args:
            state: Состояние сессии.
            schema: Имя схемы.
            table: Короткое имя таблицы.
            rules: Правило из rbac._collect_rules()
                ({"allowed": set, "excluded": set, "has_wildcard": bool})
                или None — поля не фильтруются по RBAC.
            all_tables: Полный список fully-qualified таблиц (проверка
                существования).
        """
        result: list[str] = []

        real_name = None
        for full_name in all_tables:
            sch, tbl = self._split_qualified(full_name, schema)
            if sch == schema and tbl.lower() == table.lower():
                real_name = tbl
                break

        if not real_name:
            logger.warning("RBAC: таблица '%s.%s' не найдена в БД", schema, table)
            return result

        title = f"{schema}.{real_name}" if schema else real_name
        result.append(f"\nТаблица: {title}")

        try:
            real_columns = await self.db_manager.get_table_schema(
                state.current_db, real_name, schema or None,
            )
        except Exception as e:
            logger.error("Ошибка получения колонок для %s: %s", real_name, e)
            return result

        allowed: set[str] = (rules or {}).get("allowed", set()) or set()
        excluded: set[str] = (rules or {}).get("excluded", set()) or set()
        has_wildcard = bool((rules or {}).get("has_wildcard"))

        for col in real_columns:
            c_name = col.get("column_name", "")
            c_type = col.get("data_type", "")
            c_comm = col.get("column_comment", "")
            c_lower = str(c_name).lower()

            if c_lower in excluded:
                continue
            if rules is not None and not has_wildcard and c_lower not in allowed:
                continue

            if c_comm:
                result.append(f"  - {c_name} ({c_type}): {c_comm}")
            else:
                result.append(f"  - {c_name} ({c_type})")

        return result

    # ---------- Compact (auto-compact и /compact) ----------
    async def _compact_history(self, state: SessionState, model_name: str,
                                messages: list[dict]) -> str | None:
        """Сжимает сообщения диалога в короткое резюме.

        Единая точка сжатия для auto-compact (порог 60%) и команды /compact:
        одинаковый промпт, одинаковый формат результата. Если state.summary
        уже существует, оно не сжимается заново, а передаётся модели как
        «прежнее резюме» для обновления — это защита от деградации резюме
        при повторных сжатия («телефон» и «резюме резюме»).

        Args:
            state: Состояние сессии (читает прежнее резюме, нужно для логов).
            model_name: Модель для сжатия.
            messages: Сообщения, которые нужно сжать (user/assistant).

        Returns:
            Текст резюме (не длиннее 1000 символов) или None при ошибке/пустом
            ответе. При None история остаётся нетронутой (лучше переполнение,
            чем потеря контекста).
        """
        if self.llm_client is None or not messages:
            return None

        try:
            payload = json.dumps(messages, ensure_ascii=False)
        except (TypeError, ValueError):
            payload = str(messages)

        prev_summary = (state.summary or "").strip()
        if prev_summary:
            instruction = (
                "Прежнее резюме диалога:\n" + prev_summary +
                "\n\nОбнови это резюме с учётом новых сообщений диалога "
                "(не более 4 предложений). Сохрани все цифры, имена таблиц, "
                "условия фильтрации и договорённости. "
                "Без вступлений и воды."
            )
        else:
            instruction = (
                "Сожми этот диалог в краткое резюме (не более 4 предложений). "
                "Сохрани все цифры, имена таблиц и условия фильтрации. "
                "Без вступлений и воды."
            )

        try:
            response = await self.llm_client.chat(
                [
                    {"role": "system", "content": instruction},
                    {"role": "user", "content": payload},
                ],
                tools=None,
                model_name=model_name,
            )
            self._accumulate_usage(state, response)
            summary = (response["choices"][0]["message"].get("content") or "").strip()
        except Exception as e:
            logger.warning(
                "Compact: не удалось сжать историю для %s: %s",
                getattr(state, "user_id", "?"), e,
            )
            return None

        if not summary:
            return None
        # Резюме само не должно съедать контекст
        return summary[:1000]

    # ---------- Главный обработчик ----------
    async def process_message(self, msg: ChatMessage) -> ChatResponse:
        """Главный вход движка: маршрутизация (команды / LLM-агент), проверки
        доступа и безопасности SQL, возврат ChatResponse."""
        user_id = msg.user_id
        state = self.sessions.get(user_id)
        state.current_turn_uid = uid_gen.generate(_sync=True)
        state.current_turn_step = 0
        state.current_turn_sql_count = 0
        state.current_turn_started_at = datetime.now().isoformat()
        state.current_turn_usage = {}
        state.current_turn_sqls = []
        # Отображаемое имя модели разрешается заново на LLM-ветке хода;
        # для команд остаётся пустым (в телеметрию уходит алиас
        # last_model_used, например "algorithm (command)").
        state.current_model_display = ""
        lock = state.lock

        # default_schema вычисляется ПОСЛЕ загрузки кэша (см. ниже): до
        # восстановления current_db из session:{user_id} схема по умолчанию
        # всегда получалась "public", даже для MySQL.
        default_schema = ""

        if lock.locked():
            return ChatResponse(text="⏳ Пожалуйста, дождитесь ответа на предыдущий вопрос. Я ещё обрабатываю его.")

        await lock.acquire()
        try:
            # text может быть пустым, если пришло только изображение:
            # команды и детерминированные ветки ниже такое просто не матчат.
            text = (msg.text or "").strip()
            audit_question = text or "[изображение]"
            audit_answer = ""

            # Проверка активности — кроме /start и /help (нужны для регистрации).
            if (
                self.user_manager
                and text not in ("/start", "/help")
                and not text.startswith("/help ")
            ):
                if (
                    not self.user_manager.is_admin(user_id)
                    and not self.user_manager.is_user_active(user_id)
                ):
                    return ChatResponse(
                        text="⏳ Ваша заявка на рассмотрении у администратора."
                    )

            # ---------- /help ----------
            if text == "/help":
                state.last_model_used = "algorithm (command)"
                try:
                    with open("config/help.md", "r", encoding="utf-8") as f:
                        audit_answer = f.read()
                except FileNotFoundError:
                    audit_answer = "Файл справки не найден. Используйте /db, /model, /sql."
                self._log_audit(state, msg, audit_question, audit_answer)
                return ChatResponse(text=audit_answer)

            # ---------- Загрузка истории из кэша ----------
            if self.cache_manager is not None:
                cache_key = f"repdix:history:{user_id}"
                cached = await self.cache_manager.get(cache_key)
                if cached:
                    try:
                        payload = json.loads(cached)
                    except json.JSONDecodeError:
                        payload = None
                    if isinstance(payload, dict):
                        state.history = payload.get("history") or []
                        state.summary = payload.get("summary") or ""
                    elif isinstance(payload, list):
                        state.history = payload
                    else:
                        state.history = []
                else:
                    state.history = []

                # Долгосрочная память (repdix:memory:{user_id}, TTL 30 дней).
                mem_key = f"repdix:memory:{user_id}"
                mem_raw = await self.cache_manager.get(mem_key)
                if mem_raw:
                    try:
                        loaded_facts = json.loads(mem_raw)
                    except (json.JSONDecodeError, TypeError):
                        loaded_facts = None
                    if isinstance(loaded_facts, list):
                        state.long_term_facts = [str(f) for f in loaded_facts]

                # Выбранная БД/модель, резюме и последние SQL: отдельный ключ
                # session:{user_id} (формат — JSON-объект).
                session_raw = await self.cache_manager.get(f"session:{user_id}")
                if session_raw:
                    try:
                        session_payload = json.loads(session_raw)
                    except (json.JSONDecodeError, TypeError):
                        session_payload = None
                    if isinstance(session_payload, dict):
                        restored_db = session_payload.get("current_db")
                        if isinstance(restored_db, str) and restored_db:
                            known_dbs = (
                                self.db_manager.get_db_names()
                                if self.db_manager is not None else [restored_db]
                            )
                            if restored_db in known_dbs:
                                state.current_db = restored_db
                        restored_model = session_payload.get("current_model")
                        if isinstance(restored_model, str) and restored_model:
                            state.current_model = restored_model
                        restored_summary = session_payload.get("summary")
                        if isinstance(restored_summary, str) and restored_summary:
                            state.summary = restored_summary
                        restored_sqls = session_payload.get("last_sqls")
                        if isinstance(restored_sqls, list):
                            state.last_sqls = [
                                s for s in restored_sqls if isinstance(s, str)
                            ]

            # Пересчитываем схему по умолчанию уже с восстановленным current_db.
            default_schema = self._get_default_schema(state)

            # ---------- /clear ----------
            if text == "/clear":
                state.last_model_used = "algorithm (command)"
                state.history = []
                state.summary = ""
                state.last_prompt_tokens = 0
                if self.cache_manager is not None:
                    await self.cache_manager.delete(f"repdix:history:{user_id}")
                await self._persist_session(state, user_id)
                audit_answer = "История очищена. Долгосрочная память сохранена."
                self._log_audit(state, msg, audit_question, audit_answer)
                return ChatResponse(text=audit_answer)

            # ---------- /tokens ----------
            if text == "/tokens":
                state.last_model_used = "algorithm (command)"
                history_chars = sum(len(str(m)) for m in state.history)
                history_tokens = self._estimate_tokens(history_chars)
                model_to_use = self._route_query(text, state)
                context_limit = 32768
                if self.llm_client is not None:
                    context_limit = self.llm_client.get_context_length(model_to_use)
                percent = (history_tokens / context_limit * 100) if context_limit > 0 else 0
                lines = [
                    f"Сообщений в истории: {len(state.history)} из {self.max_history}.",
                    f"Лимит контекста: {context_limit} токенов.",
                    f"История: ~{history_tokens} токенов ({percent:.1f}%).",
                ]
                if state.last_prompt_tokens > 0:
                    prompt_percent = (
                        (state.last_prompt_tokens / context_limit * 100)
                        if context_limit > 0 else 0
                    )
                    lines.append(
                        "Последний запрос (система+история+вопрос): "
                        f"~{state.last_prompt_tokens} токенов ({prompt_percent:.1f}%)."
                    )
                audit_answer = "\n".join(lines)
                self._log_audit(state, msg, audit_question, audit_answer)
                return ChatResponse(text=audit_answer)

            # ---------- /faq (отчёт и курируемые примеры, только админ) ----------
            if text == "/faq" or text.startswith("/faq "):
                state.last_model_used = "algorithm (command)"
                if self.user_manager is None or not self.user_manager.is_admin(user_id):
                    audit_answer = "⛔ Команда /faq доступна только администратору."
                else:
                    parts = text.split()
                    if len(parts) == 1:
                        audit_answer = await self._faq_report(30)
                    elif parts[1] == "list":
                        audit_answer = await self._faq_list()
                    elif (
                        len(parts) == 3 and parts[1] == "approve"
                        and parts[2].isdigit()
                    ):
                        audit_answer = await self._faq_approve(
                            int(parts[2]), user_id,
                        )
                    elif (
                        len(parts) == 3 and parts[1] == "drop"
                        and parts[2].isdigit()
                    ):
                        audit_answer = await self._faq_drop(int(parts[2]))
                    elif len(parts) == 2 and parts[1].isdigit():
                        days = int(parts[1])
                        if 1 <= days <= 365:
                            audit_answer = await self._faq_report(days)
                        else:
                            audit_answer = "Число дней должно быть от 1 до 365."
                    else:
                        audit_answer = (
                            "Использование: /faq [дней] (целое 1–365, по "
                            "умолчанию 30) | /faq list | /faq approve <№ "
                            "группы из отчёта> | /faq drop <№ примера>."
                        )
                self._log_audit(state, msg, audit_question, audit_answer)
                return ChatResponse(text=audit_answer)

            # ---------- /feedback (отчёт по оценкам ответов, только админ) ----------
            if text == "/feedback" or text.startswith("/feedback "):
                state.last_model_used = "algorithm (command)"
                if self.user_manager is None or not self.user_manager.is_admin(user_id):
                    audit_answer = "⛔ Команда /feedback доступна только администратору."
                else:
                    parts = text.split()
                    if len(parts) == 1:
                        audit_answer = await self._feedback_report(30)
                    elif len(parts) == 2 and parts[1].isdigit():
                        days = int(parts[1])
                        if 1 <= days <= 365:
                            audit_answer = await self._feedback_report(days)
                        else:
                            audit_answer = "Число дней должно быть от 1 до 365."
                    else:
                        audit_answer = (
                            "Использование: /feedback [дней] (целое "
                            "1–365, по умолчанию 30)."
                        )
                self._log_audit(state, msg, audit_question, audit_answer)
                return ChatResponse(text=audit_answer)

            # ---------- /errors (отчёт по падениям SQL, только админ) ----------
            if text == "/errors" or text.startswith("/errors "):
                state.last_model_used = "algorithm (command)"
                if self.user_manager is None or not self.user_manager.is_admin(user_id):
                    audit_answer = "⛔ Команда /errors доступна только администратору."
                else:
                    parts = text.split()
                    if len(parts) == 1:
                        audit_answer = await self._errors_report(30)
                    elif len(parts) == 2 and parts[1].isdigit():
                        days = int(parts[1])
                        if 1 <= days <= 365:
                            audit_answer = await self._errors_report(days)
                        else:
                            audit_answer = "Число дней должно быть от 1 до 365."
                    else:
                        audit_answer = (
                            "Использование: /errors [дней] (целое "
                            "1–365, по умолчанию 30)."
                        )
                self._log_audit(state, msg, audit_question, audit_answer)
                return ChatResponse(text=audit_answer)

            # ---------- /history ----------
            if text == "/history":
                state.last_model_used = "algorithm (command)"
                if not state.history:
                    audit_answer = "История диалога пуста."
                    self._log_audit(state, msg, audit_question, audit_answer)
                    return ChatResponse(text=audit_answer)
                lines = []
                for m in state.history:
                    role = m.get("role", "unknown")
                    content = str(m.get("content", ""))[:300]
                    lines.append(f"[{role}] {content}\n")
                audit_answer = "".join(lines)
                self._log_audit(state, msg, audit_question, audit_answer)
                return ChatResponse(text=audit_answer)

            # ---------- /compact ----------
            if text == "/compact":
                if not state.history or len(state.history) < 4:
                    state.last_model_used = "algorithm (command)"
                    audit_answer = "История слишком коротка для сжатия."
                    self._log_audit(state, msg, audit_question, audit_answer)
                    return ChatResponse(text=audit_answer)
                if self.llm_client is None:
                    state.last_model_used = "algorithm (command)"
                    audit_answer = "LLM не подключена, сжатие невозможно."
                    self._log_audit(state, msg, audit_question, audit_answer)
                    return ChatResponse(text=audit_answer)
                state.last_model_used = state.current_model or "default"
                # В телеметрию — фактическое имя модели, которая будет
                # использована в вызове сжатия ниже (не алиас).
                state.current_model_display = self._display_model(
                    state.current_model or self.tool_model)
                summary = await self._compact_history(
                    state, state.current_model or self.tool_model, state.history,
                )
                if not summary:
                    # Причина — в логе (WARNING из _compact_history); история
                    # остаётся нетронутой.
                    audit_answer = (
                        "Не удалось сжать историю — история не изменена. "
                        "Повторите позже или очистите её командой /clear."
                    )
                    self._log_audit(state, msg, audit_question, audit_answer)
                    return ChatResponse(text=audit_answer)
                removed_count = len(state.history)
                state.summary = summary
                # Резюме живёт только в state.summary (инжектится в системный
                # промпт); system-сообщение в историю не кладём — иначе оно
                # едет в промпт дважды и при следующем сжатии сжимается заново.
                state.history = []
                if self.cache_manager is not None:
                    await self.cache_manager.set(
                        f"repdix:history:{user_id}",
                        json.dumps(
                            {"history": state.history, "summary": state.summary},
                            ensure_ascii=False,
                        ),
                        ttl=86400,
                    )
                await self._persist_session(state, user_id)
                audit_answer = (
                    f"История сжата в резюме (сообщений убрано: {removed_count}). "
                    f"Резюме: {summary[:300]}..."
                )
                self._log_audit(state, msg, audit_question, audit_answer)
                return ChatResponse(text=audit_answer)

            # ---------- /settings ----------
            if text == "/settings":
                state.last_model_used = "algorithm (command)"
                active_model_display = state.current_model or f"авто-выбор (роутер: {self.tool_model})"
                lines = [
                    f"Активная модель: {active_model_display}",
                    f"Лимит истории: {self.max_history}",
                ]
                if self.llm_client is not None:
                    model_for_limit = state.current_model or self.tool_model
                    context_limit = self.llm_client.get_context_length(model_for_limit)
                    lines.append(f"Лимит контекста: {context_limit}")
                else:
                    lines.append("Лимит контекста: недоступен")
                if self.db_manager is not None:
                    lines.append("Доступные БД:")
                    db_names = self.db_manager.get_db_names()
                    if db_names:
                        for n in db_names:
                            lines.append(
                                f"  • {self.db_manager.get_db_display_name(n)}"
                            )
                    else:
                        lines.append("  (нет)")

                    if state.current_db:
                        lines.append(
                            "Текущая БД: "
                            + self.db_manager.get_db_display_name(state.current_db)
                        )
                        settings_default_schema = self._get_default_schema(state)
                        settings_roles = (
                            self.user_manager.get_user_roles(state.user_id)
                            if self.user_manager else []
                        )
                        try:
                            settings_schemas = await self.db_manager.get_schemas(
                                state.current_db
                            )
                        except Exception:
                            settings_schemas = []
                        if "admin" in settings_roles:
                            settings_allowed = set(settings_schemas)
                        else:
                            settings_allowed = self.rbac.get_allowed_schemas(
                                settings_roles,
                                settings_schemas,
                                settings_default_schema,
                            )
                        lines.append(
                            "Доступные схемы: "
                            + (", ".join(sorted(settings_allowed)) or "—")
                        )
                        lines.append(
                            "Схема по умолчанию: "
                            + (settings_default_schema or "—")
                        )
                else:
                    lines.append("Доступные БД: нет")
                if self.llm_client is not None:
                    model_names = self.llm_client.get_model_names()
                    lines.append(f"Доступные модели: {', '.join(model_names) if model_names else 'нет'}")
                else:
                    lines.append("Доступные модели: нет")

                timeout_val = os.environ.get('SQL_QUERY_TIMEOUT', '15')
                lines.append(f"Таймаут SQL: {timeout_val} сек.")

                audit_answer = "\n".join(lines)
                self._log_audit(state, msg, audit_question, audit_answer)
                return ChatResponse(text=audit_answer)

            # ---------- /remember <текст> ----------
            if text == "/remember" or text.startswith("/remember "):
                state.last_model_used = "algorithm (command)"
                fact = text[len("/remember"):].strip()
                if not fact:
                    audit_answer = (
                        "Напишите, что запомнить (например: "
                        "/remember я работаю с центром 15_Типанова)"
                    )
                else:
                    state.long_term_facts.append(fact)
                    await self._save_memory(user_id, state.long_term_facts)
                    audit_answer = f"🧠 Запомнил: {fact}"
                self._log_audit(state, msg, audit_question, audit_answer)
                return ChatResponse(text=audit_answer)

            # ---------- /memory ----------
            if text == "/memory":
                state.last_model_used = "algorithm (command)"
                memory_response = await self.render_memory(user_id, state=state)
                audit_answer = memory_response.text
                self._log_audit(state, msg, audit_question, audit_answer)
                return ChatResponse(
                    text=audit_answer,
                    reply_markup=memory_response.reply_markup,
                )

            # ---------- /forget <номер> ----------
            if text == "/forget" or text.startswith("/forget "):
                state.last_model_used = "algorithm (command)"
                arg = text[len("/forget"):].strip()
                idx: int | None = None
                if arg.isdigit():
                    num = int(arg)
                    if 1 <= num <= len(state.long_term_facts):
                        idx = num - 1
                if idx is None:
                    audit_answer = "Факт с таким номером не найден."
                else:
                    state.long_term_facts.pop(idx)
                    await self._save_memory(user_id, state.long_term_facts)
                    audit_answer = (
                        f"🗑 Факт удалён. Осталось: {len(state.long_term_facts)}."
                    )
                self._log_audit(state, msg, audit_question, audit_answer)
                return ChatResponse(text=audit_answer)

            # ---------- /reset (история + память + last_sqls) ----------
            if text == "/reset":
                state.last_model_used = "algorithm (command)"
                state.history = []
                state.summary = ""
                state.last_prompt_tokens = 0
                state.long_term_facts = []
                state.last_sqls = []
                if self.cache_manager is not None:
                    await self.cache_manager.delete(f"repdix:history:{user_id}")
                    await self.cache_manager.delete(f"repdix:memory:{user_id}")
                await self._persist_session(state, user_id)
                audit_answer = (
                    "🔄 Всё сброшено: история и долгосрочная память очищены."
                )
                self._log_audit(state, msg, audit_question, audit_answer)
                return ChatResponse(text=audit_answer)

            # ---------- /db <name> ----------
            if text.startswith("/db "):
                state.last_model_used = "algorithm (command)"
                db_name = text[4:].strip()
                available = self.db_manager.get_db_names() if self.db_manager is not None else []
                if db_name not in available:
                    lines = [f"БД '{db_name}' не найдена.", "", "Доступные БД:"]
                    for n in available:
                        lines.append(f"  • {self.db_manager.get_db_display_name(n)}")
                    audit_answer = "\n".join(lines)
                else:
                    state.current_db = db_name
                    await self._persist_session(state, user_id)
                    default_schema = self._get_default_schema(state)
                    display = self.db_manager.get_db_display_name(state.current_db)
                    audit_answer = (
                        f"БД: {display} "
                        f"(схема по умолчанию: {default_schema or '—'})"
                    )
                self._log_audit(state, msg, audit_question, audit_answer)
                return ChatResponse(text=audit_answer)

            if text == "/db":
                state.last_model_used = "algorithm (command)"
                lines: list[str] = []
                if state.current_db and self.db_manager is not None:
                    lines.append(
                        "Текущая БД: "
                        + self.db_manager.get_db_display_name(state.current_db)
                    )
                elif state.current_db:
                    lines.append(f"Текущая БД: {state.current_db}")
                else:
                    lines.append("Текущая БД: не выбрана")
                if self.db_manager is not None:
                    names = self.db_manager.get_db_names()
                    if names:
                        lines.append("")
                        lines.append("Доступные БД:")
                        for n in names:
                            lines.append(
                                f"  • {self.db_manager.get_db_display_name(n)}"
                            )
                audit_answer = "\n".join(lines)
                self._log_audit(state, msg, audit_question, audit_answer)
                return ChatResponse(text=audit_answer)

            # ---------- /model <name> ----------
            if text.startswith("/model "):
                state.last_model_used = "algorithm (command)"
                model_name = text[7:].strip()
                resolved = self.llm_client.resolve_model_name(model_name) if self.llm_client else None
                if resolved:
                    state.current_model = resolved
                    await self._persist_session(state, user_id)
                    audit_answer = f"Модель: {state.current_model}"
                else:
                    available_models = self.llm_client.get_model_names() if self.llm_client else []
                    audit_answer = f"Модель '{model_name}' не найдена или неоднозначна. Доступные: {', '.join(available_models)}"
                self._log_audit(state, msg, audit_question, audit_answer)
                return ChatResponse(text=audit_answer)

            if text == "/model":
                state.last_model_used = "algorithm (command)"
                if state.current_model is None:
                    audit_answer = "Текущая модель: не выбрана (авто-роутер)"
                else:
                    audit_answer = f"Текущая модель: {state.current_model}"
                self._log_audit(state, msg, audit_question, audit_answer)
                return ChatResponse(text=audit_answer)

            # ---------- /models ----------
            if text == "/models":
                state.last_model_used = "algorithm (command)"
                if self.llm_client is not None:
                    names = self.llm_client.get_model_names()
                    audit_answer = "Доступные модели: " + ", ".join(names)
                else:
                    audit_answer = "LLM не подключена"
                self._log_audit(state, msg, audit_question, audit_answer)
                return ChatResponse(text=audit_answer)

            # ---------- /sql <query> ----------
            if text.startswith("/sql "):
                state.last_model_used = "algorithm (command)"
                sql = text[5:].strip()

                if self.user_manager:
                    user_roles_check = self.user_manager.get_user_roles(user_id) or []
                    is_admin_user = self.user_manager.is_admin(user_id)
                    if not is_admin_user and "sql_executor" not in user_roles_check:
                        log_violation(
                            user_id or "unknown", sql,
                            "/sql без роли sql_executor",
                        )
                        audit_answer = (
                            "⛔ Команда /sql доступна только пользователям с ролью "
                            "sql_executor. Обратитесь к администратору."
                        )
                        self._log_audit(state, msg, audit_question, audit_answer)
                        return ChatResponse(text=audit_answer)

                is_valid, reason = validate_sql(sql)

                if not is_valid:
                    log_violation(user_id or "unknown", sql, reason)
                    audit_answer = f"SQL отклонён: {reason}"
                    self._log_audit(state, msg, audit_question, audit_answer)
                    return ChatResponse(text=audit_answer)

                if self.user_manager:
                    user_roles = self.user_manager.get_user_roles(user_id) or []
                    default_schema = self._get_default_schema(state)
                    logger.info(
                        "/sql: user_roles=%s, default_schema=%r, sql=%r",
                        user_roles, default_schema, sql,
                    )
                    rbac_ok, rbac_msg = self.rbac.validate_sql(sql, user_roles, default_schema)
                    technical_denied = (not rbac_ok) and "technical" in (rbac_msg or "").lower()

                    if (
                        not rbac_ok
                        and not technical_denied
                        and self.rbac.is_select_star_denial(rbac_msg)
                    ):
                        expanded_sql = await self._try_expand_select_star(
                            sql, state, user_roles, default_schema,
                            source="manual",
                        )
                        if expanded_sql:
                            sql = expanded_sql
                            rbac_ok, rbac_msg = True, sql

                    if not rbac_ok:
                        if "admin" in user_roles and not technical_denied:
                            logger.info("/sql: admin bypass for non-technical SQL")
                            rbac_ok = True
                        else:
                            log_violation(user_id or "unknown", sql, f"RBAC: {rbac_msg}")
                            audit_answer = f"⛔ Доступ запрещен: {rbac_msg}"
                            self._log_audit(state, msg, audit_question, audit_answer)
                            return ChatResponse(text=audit_answer)
                    else:
                        candidate = (rbac_msg or "").strip()
                        if (
                            candidate
                            and candidate != sql
                            and candidate.upper().startswith(("SELECT", "WITH"))
                        ):
                            sql = candidate

                if state.current_db is None:
                    audit_answer = "Сначала выберите БД командой /db <name>"
                    self._log_audit(state, msg, audit_question, audit_answer)
                    return ChatResponse(text=audit_answer)

                audit_sql = sql
                sql = self._apply_sql_limit(sql)
                sql_for_exec = strip_sql_comments(sql)

                start_time = time.perf_counter()
                try:
                    rows = await self.db_manager.execute_query(state.current_db, sql_for_exec)
                    duration = time.perf_counter() - start_time
                    if rows is None:
                        rows = []
                    extracted = self._extract_table_from_sql(audit_sql)
                    schema_part, table_part = extracted if extracted else (None, None)
                    audit_answer = await self._format_sql_result(
                        rows, db_name=state.current_db,
                        schema=schema_part, table_name=table_part,
                    )
                    state.current_turn_sql_count += 1
                    self._log_sql_audit(
                        audit_sql, duration, "success", source="manual",
                        state=state, user_id=user_id, chat_id=msg.chat_id,
                        tool="manual_sql",
                    )
                    log_manual_sql(
                        user_id=user_id,
                        db_name=state.current_db,
                        sql=audit_sql,
                        duration_ms=duration * 1000,
                        rows_returned=len(rows),
                    )
                    self._log_audit(state, msg, audit_question, audit_answer)
                    return ChatResponse(text=audit_answer)
                except Exception as e:
                    duration = time.perf_counter() - start_time
                    err_str = str(e)
                    self._log_sql_audit(
                        audit_sql, duration, "error", err_str, source="manual",
                        state=state, user_id=user_id, chat_id=msg.chat_id,
                        tool="manual_sql",
                    )
                    log_manual_sql(
                        user_id=user_id,
                        db_name=state.current_db,
                        sql=audit_sql,
                        duration_ms=duration * 1000,
                        error=err_str,
                    )
                    # Журнал падения SQL (таймауты/ошибки) в MySQL —
                    # запросная аналитика «где режут запросы»; fail-open,
                    # при выключенной телеметрии pool=None → no-op.
                    await log_sql_error(
                        self.telemetry.pool,
                        turn_uid=state.current_turn_uid,
                        user_id=user_id,
                        chat_id=msg.chat_id,
                        platform=msg.platform,
                        bot_id=msg.bot_id,
                        model=state.current_model_display
                        or state.last_model_used,
                        db_name=state.current_db,
                        source="manual",
                        sql=audit_sql,
                        error_type=classify_sql_error(e),
                        error_text=err_str,
                        duration_ms=duration * 1000,
                    )
                    if "timeout" in err_str.lower() or "MAX_EXECUTION_TIME" in err_str:
                        timeout_val = os.environ.get('SQL_QUERY_TIMEOUT', '15')
                        audit_answer = f"Запрос выполнялся слишком долго (лимит {timeout_val} сек) и был прерван."
                    else:
                        audit_answer = f"Ошибка выполнения запроса: {err_str}"
                    self._log_audit(state, msg, audit_question, audit_answer)
                    return ChatResponse(text=audit_answer)

            # ---------- Детерминированный запрос имени таблицы ----------
            # При наличии изображения текст — это подпись к фото, а не имя
            # таблицы: детерминированная ветка не должна «съедать» картинку.
            if (
                not msg.image_base64
                and state.current_db is not None
                and re.fullmatch(r"[a-zA-Z0-9_]+", text)
            ):
                state.last_model_used = "algorithm (deterministic)"
                recent_history_text = " ".join(
                    str(m.get("content", "")) for m in state.history[-2:]
                ).lower()

                has_structure_context = any(marker in recent_history_text for marker in STRUCTURE_MARKERS)
                has_time_context = any(marker in recent_history_text for marker in TIME_MARKERS)

                if has_time_context and not has_structure_context:
                    last_date = await self._try_get_last_date(state, text)
                    if last_date:
                        audit_logger.info(json.dumps({
                            "timestamp": datetime.now().isoformat(),
                            "type": "deterministic_last_date",
                            "table": text,
                            "result": str(last_date),
                        }, ensure_ascii=False))
                        audit_answer = f"Последняя запись в таблице {text}: {last_date}"
                        self._log_audit(state, msg, audit_question, audit_answer)
                        return ChatResponse(text=audit_answer)

                try:
                    rows = await self.db_manager.get_table_schema(state.current_db, text)
                    if not rows:
                        audit_answer = f"Таблица '{text}' не найдена в текущей БД."
                        self._log_audit(state, msg, audit_question, audit_answer)
                        return ChatResponse(text=audit_answer)

                    audit_logger.info(json.dumps({
                        "timestamp": datetime.now().isoformat(),
                        "type": "deterministic_table_schema",
                        "table": text,
                    }, ensure_ascii=False))
                    audit_answer = await self._format_sql_result(rows)
                    self._log_audit(state, msg, audit_question, audit_answer)
                    return ChatResponse(text=audit_answer)
                except Exception as e:
                    audit_answer = f"Ошибка выполнения запроса: {str(e)}"
                    self._log_audit(state, msg, audit_question, audit_answer)
                    return ChatResponse(text=audit_answer)

            # ---------- Обработка через LLM ----------
            if self.llm_client is None:
                state.last_model_used = "none (deterministic)"
                audit_answer = f"Эхо: {msg.text}"
                self._log_audit(state, msg, audit_question, audit_answer)
                return ChatResponse(text=audit_answer)

            try:
                model_to_use = self._route_query(msg.text, state)
                state.last_model_used = model_to_use
                # Фактическое имя модели (model_name из models.yaml) —
                # в телеметрию; при сбое резолва остаётся алиас.
                state.current_model_display = self._display_model(model_to_use)

                db_type = self._get_db_type(state)
                prompt_default_schema = self._get_default_schema(state)
                if self.db_manager is not None and state.current_db is not None:
                    try:
                        prompt_schemas = await self.db_manager.get_schemas(
                            state.current_db
                        )
                    except Exception:
                        prompt_schemas = []
                else:
                    prompt_schemas = []
                base_prompt = _build_base_prompt(
                    db_type, prompt_schemas, prompt_default_schema,
                )
                schema = await self._get_db_schema(state, msg.text)

                last_sqls_block = ""
                if state.last_sqls:
                    recent_sqls = state.last_sqls[-3:]
                    last_sqls_block = (
                        "\n\nПоследние выполненные SQL (для контекста):\n"
                        + "\n".join(f"- {s}" for s in recent_sqls)
                        + "\nЕсли пользователь просит 'то же самое, но за другой "
                          "период' — переиспользуй эти запросы, изменив условия "
                          "фильтрации."
                    )

                # Курируемые FAQ-примеры (MySQL faq_examples): 1–3 самых
                # похожих примера «вопрос → проверенный SQL».
                faq_block = await self._faq_examples_block(msg.text or "")

                _now = datetime.now().strftime("%Y-%m-%d %H:%M:%S %A")
                system_content = (
                    base_prompt
                    + f"\n\nСегодня: {_now} (локальное время сервера). "
                    + "Используй эту дату для 'сегодня', 'вчера', 'на этой неделе' и т.п."
                    + last_sqls_block
                    + faq_block
                    + (("\n\n" + schema) if schema else "")
                )

                if state.summary:
                    system_content += (
                        "\n\nРезюме предыдущего диалога: " + state.summary
                    )

                if state.long_term_facts:
                    system_content += (
                        "\n\nДолгосрочная память пользователя "
                        "(учитывай при ответах):\n"
                        + "\n".join(f"- {fact}" for fact in state.long_term_facts)
                    )

                text_lower = msg.text.lower() if msg.text else ""
                if any(marker in text_lower for marker in TIME_MARKERS):
                    last_table = self._extract_last_table_from_history(state)
                    if last_table:
                        system_content += (
                            f"\n\nПодсказка: Вероятно, речь о таблице '{last_table}'. "
                            "Если имя таблицы не указано явно, используй её для запросов о датах."
                        )

                context_limit = self.llm_client.get_context_length(model_to_use)

                def _estimate_prompt_tokens() -> int:
                    """Оценка токенов промпта: система + отправляемая история + вопрос.

                    История считается только в том объёме, который реально
                    уйдёт в промпт: хвост max_history без system-сообщений
                    (они не отправляются, state.summary уже в системном
                    промпте). Изображение добавляет фиксированную оценка
                    _IMAGE_TOKENS_ESTIMATE.
                    """
                    prompt_history = [
                        m for m in state.history[-self.max_history:]
                        if m.get("role") != "system"
                    ]
                    chars = (
                        len(system_content)
                        + sum(len(str(m)) for m in prompt_history)
                        + len(msg.text or "")
                    )
                    tokens = self._estimate_tokens(chars)
                    if msg.image_base64:
                        tokens += self._IMAGE_TOKENS_ESTIMATE
                    return tokens

                estimated_tokens = _estimate_prompt_tokens()

                if estimated_tokens > context_limit * 0.6 and len(state.history) >= 4:
                    compacted = await self._compact_history(
                        state, model_to_use, state.history[:4],
                    )
                    if compacted:
                        prev_summary = state.summary or ""
                        state.summary = compacted
                        # Резюме живёт только в state.summary и один раз
                        # инжектится в системный промпт. В историю его
                        # system-сообщением не кладём: иначе текст едет
                        # в промпт дважды, а при следующем сжатии
                        # сжимается повторно («резюме резюме»).
                        state.history = state.history[4:]
                        if prev_summary:
                            system_content = system_content.replace(
                                "\n\nРезюме предыдущего диалога: " + prev_summary,
                                "",
                                1,
                            )
                        system_content += (
                            "\n\nРезюме предыдущего диалога: " + compacted
                        )
                        estimated_tokens = _estimate_prompt_tokens()

                if estimated_tokens > context_limit * 0.8:
                    if len(state.history) > 2:
                        logger.warning(
                            "Context overflow detected. Trimming history from %d to 2 messages.",
                            len(state.history),
                        )
                        state.history = state.history[-2:]
                        estimated_tokens = _estimate_prompt_tokens()
                        if estimated_tokens > context_limit * 0.8:
                            audit_answer = "Контекст переполнен даже после обрезки. Используйте /compact или /clear."
                            self._log_audit(state, msg, audit_question, audit_answer)
                            return ChatResponse(text=audit_answer)
                    else:
                        audit_answer = "Контекст переполнен. Используйте /compact или /clear."
                        self._log_audit(state, msg, audit_question, audit_answer)
                        return ChatResponse(text=audit_answer)

                state.last_prompt_tokens = estimated_tokens

                if msg.image_base64:
                    system_content += (
                        "\n\nПользователь прислал изображение. Проанализируй его "
                        "и ответь по существу; при необходимости используй "
                        "инструменты для сверки данных."
                    )

                messages: list[dict] = [{"role": "system", "content": system_content}]
                # System-сообщения в истории (устаревшие дампы Redis) не
                # отправляем: state.summary уже учтён в системном промпте.
                messages.extend([
                    m for m in state.history[-self.max_history:]
                    if m.get("role") != "system"
                ])

                if msg.image_base64:
                    user_content = [
                        {
                            "type": "text",
                            "text": msg.text or "Проанализируй это изображение.",
                        },
                        {
                            "type": "image_url",
                            "image_url": {
                                "url": f"data:image/jpeg;base64,{msg.image_base64}",
                            },
                        },
                    ]
                else:
                    user_content = msg.text
                messages.append({"role": "user", "content": user_content})

                # ---------- ЦИКЛ АГЕНТА (до 5 шагов) ----------
                max_steps = self.agent_max_steps
                step = 0
                final_text = ""

                while step < max_steps:
                    step += 1
                    state.current_turn_step = step

                    response = await self.llm_client.chat(
                        messages,
                        tools=TOOLS_DEFINITION,
                        model_name=model_to_use,
                        tool_choice="auto",
                    )
                    self._accumulate_usage(state, response)
                    choice = response["choices"][0]["message"]
                    tool_calls = choice.get("tool_calls")

                    if tool_calls and msg.status_callback:
                        clean_text = re.sub(
                            r"\s+", " ", choice.get("content") or "",
                        ).strip()
                        clean_text = re.sub(r"<[^>]+>", "", clean_text)
                        if clean_text:
                            await msg.status_callback(f"🤖 {clean_text}")
                        else:
                            tool_name = tool_calls[0]["function"]["name"]
                            await msg.status_callback(f"🤖 Выполняю {tool_name}...")

                    if not tool_calls:
                        final_text = choice.get("content") or ""
                        break

                    messages.append({
                        "role": "assistant",
                        "content": choice.get("content") or "",
                        "tool_calls": tool_calls,
                    })

                    for tool_call in tool_calls:
                        tool_name = tool_call["function"]["name"]

                        if tool_name not in {"execute_sql", "get_relations"}:
                            logger.warning("Unknown tool_call from LLM: %s", tool_name)
                            messages.append({
                                "role": "tool",
                                "tool_call_id": tool_call["id"],
                                "content": f"Ошибка: неизвестный инструмент '{tool_name}'",
                            })
                            continue

                        if tool_name == "get_relations":
                            try:
                                args = json.loads(tool_call["function"]["arguments"])
                                table_name = args.get("table_name", "")
                            except (json.JSONDecodeError, TypeError):
                                messages.append({
                                    "role": "tool",
                                    "tool_call_id": tool_call["id"],
                                    "content": "Ошибка: некорректные аргументы инструмента",
                                })
                                continue

                            table_name = str(table_name or "").strip()
                            if not table_name:
                                messages.append({
                                    "role": "tool",
                                    "tool_call_id": tool_call["id"],
                                    "content": "Ошибка: не указано имя таблицы",
                                })
                                continue

                            if is_technical_qualified(table_name):
                                messages.append({
                                    "role": "tool",
                                    "tool_call_id": tool_call["id"],
                                    "content": "Связи для этой таблицы недоступны.",
                                })
                                continue

                            if self.user_manager:
                                user_roles = (
                                    self.user_manager.get_user_roles(user_id) or []
                                )
                                safe_table = f"`{table_name.replace('.', '`.`')}`" if '.' in table_name else f"`{table_name}`"
                                rbac_ok, rbac_msg = self.rbac.validate_sql(
                                    f"SELECT 1 FROM {safe_table}",
                                    user_roles,
                                    default_schema,
                                )
                                if not rbac_ok:
                                    messages.append({
                                        "role": "tool",
                                        "tool_call_id": tool_call["id"],
                                        "content": (
                                            f"⛔ Доступ запрещен: {rbac_msg}. "
                                            "Сообщи пользователю причину отказа и "
                                            "НЕ придумывай результат."
                                        ),
                                    })
                                    continue

                            try:
                                with open("config/relations.yaml", "r", encoding="utf-8") as f:
                                    relations_data = (yaml.safe_load(f) or {}).get("relations", {})
                            except (FileNotFoundError, yaml.YAMLError):
                                relations_data = {}

                            table_relations = relations_data.get(table_name, [])

                            filtered_relations = []
                            for rel in table_relations:
                                col = str(rel.get("column", ""))
                                ref = str(rel.get("references", ""))

                                if is_technical_qualified(col):
                                    continue
                                if "." in ref:
                                    ref_table = ".".join(
                                        ref.split(".")[:-1]
                                    ).lower()
                                    if is_technical_qualified(ref_table):
                                        continue
                                filtered_relations.append(rel)

                            if not filtered_relations:
                                result_text = f"Связи для таблицы {table_name} не описаны."
                            else:
                                lines = [f"Связи для {table_name}:"]
                                for rel in filtered_relations:
                                    lines.append(
                                        f"- {rel['column']} -> {rel['references']} "
                                        f"({rel.get('description', '')})"
                                    )
                                result_text = "\n".join(lines)
                            messages.append({"role": "tool", "tool_call_id": tool_call["id"], "content": result_text})
                            continue

                        # execute_sql
                        try:
                            args = json.loads(tool_call["function"]["arguments"])
                            sql = args.get("sql", "")
                        except (json.JSONDecodeError, TypeError):
                            messages.append({
                                "role": "tool",
                                "tool_call_id": tool_call["id"],
                                "content": "Ошибка: некорректные аргументы инструмента",
                            })
                            continue

                        is_valid, reason = validate_sql(sql)
                        if not is_valid:
                            log_violation(user_id or "unknown", sql, reason)
                            messages.append({
                                "role": "tool",
                                "tool_call_id": tool_call["id"],
                                # Инструкция из README 3.2: текст причины
                                # (reason) не изменяется, добавляется указание
                                # исправить SQL и повторить.
                                "content": f"Ошибка: {reason}. Исправь SQL и повтори.",
                            })
                            continue

                        if self.user_manager:
                            user_roles = self.user_manager.get_user_roles(user_id) or []
                            logger.info(
                                "tool_call execute_sql: user_roles=%s, default_schema=%r, sql=%r",
                                user_roles, default_schema, sql,
                            )
                            rbac_ok, rbac_msg = self.rbac.validate_sql(sql, user_roles, default_schema)
                            technical_denied = (not rbac_ok) and "technical" in (rbac_msg or "").lower()

                            if (
                                not rbac_ok
                                and not technical_denied
                                and self.rbac.is_select_star_denial(rbac_msg)
                            ):
                                expanded_sql = await self._try_expand_select_star(
                                    sql, state, user_roles, default_schema,
                                    source="llm",
                                )
                                if expanded_sql:
                                    sql = expanded_sql
                                    rbac_ok, rbac_msg = True, sql

                            if not rbac_ok:
                                if "admin" in user_roles and not technical_denied:
                                    logger.info("tool_call: admin bypass for non-technical SQL")
                                    rbac_ok = True
                                else:
                                    log_violation(user_id or "unknown", sql, f"RBAC: {rbac_msg}")
                                    messages.append({
                                        "role": "tool",
                                        "tool_call_id": tool_call["id"],
                                        "content": (
                                            f"⛔ Доступ запрещен: {rbac_msg}. "
                                            "Сообщи пользователю причину отказа и НЕ придумывай результат."
                                        ),
                                    })
                                    continue
                            else:
                                candidate = (rbac_msg or "").strip()
                                if (
                                    candidate
                                    and candidate != sql
                                    and candidate.upper().startswith(("SELECT", "WITH"))
                                ):
                                    sql = candidate

                        if state.current_db is None:
                            messages.append({
                                "role": "tool",
                                "tool_call_id": tool_call["id"],
                                "content": "Ошибка: БД не выбрана",
                            })
                            continue

                        try:
                            check_complexity(
                                sql,
                                dialect=db_type,
                                max_joins=self.sql_max_joins,
                                max_depth=self.sql_max_depth,
                                max_unions=self.sql_max_unions,
                            )
                        except SQLTooComplex as e:
                            logger.warning(
                                "SQL rejected by complexity check",
                                extra={
                                    "user_id": user_id,
                                    "reason": e.reason,
                                    "sql": sql[:500],
                                    "dialect": db_type,
                                },
                            )
                            messages.append({
                                "role": "tool",
                                "tool_call_id": tool_call["id"],
                                "content": (
                                    f"Ошибка: {e.reason} "
                                    "Переформулируй запрос проще или попроси "
                                    "пользователя уточнить вопрос."
                                ),
                            })
                            continue

                        has_aggregate = (
                            "group by" in sql.lower()
                            or re.search(
                                r'\b(count|sum|min|max|avg)\s*\(',
                                sql,
                                re.IGNORECASE,
                            )
                        )
                        audit_sql = sql
                        if "limit" not in sql.lower() and not has_aggregate:
                            if "text_transcrib" in sql.lower() or "dialog_from_whisper" in sql.lower():
                                sql = sql.rstrip() + " LIMIT 10"
                            else:
                                sql = sql.rstrip() + f" LIMIT {self.max_rows_in_response}"
                        sql_for_exec = strip_sql_comments(sql)

                        start_time = time.perf_counter()
                        try:
                            rows = await self.db_manager.execute_query(state.current_db, sql_for_exec)
                            duration = time.perf_counter() - start_time
                            if rows is None:
                                rows = []
                            extracted = self._extract_table_from_sql(audit_sql)
                            schema_part, table_part = (
                                extracted if extracted else (None, None)
                            )
                            result_text = await self._format_sql_result(
                                rows, db_name=state.current_db,
                                schema=schema_part, table_name=table_part,
                            )
                            messages.append({
                                "role": "tool",
                                "tool_call_id": tool_call["id"],
                                "content": result_text,
                            })
                            self._log_sql_audit(
                                audit_sql, duration, "success", source="llm",
                                state=state, user_id=user_id, chat_id=msg.chat_id,
                                tool="execute_sql",
                            )
                            logger.info("Executed SQL: %s", audit_sql)
                            state.last_sqls.append(audit_sql)
                            state.current_turn_sql_count += 1
                            # SQL текущего хода — для телеметрии и /faq approve.
                            state.current_turn_sqls.append(audit_sql)
                            if len(state.current_turn_sqls) > 10:
                                state.current_turn_sqls = (
                                    state.current_turn_sqls[-10:]
                                )
                            if len(state.last_sqls) > 20:
                                state.last_sqls = state.last_sqls[-20:]
                        except Exception as e:
                            duration = time.perf_counter() - start_time
                            err_str = str(e)
                            self._log_sql_audit(
                                audit_sql, duration, "error", err_str, source="llm",
                                state=state, user_id=user_id, chat_id=msg.chat_id,
                                tool="execute_sql",
                            )
                            # Журнал падения SQL (таймауты/ошибки) в MySQL —
                            # запросная аналитика «где режут запросы»;
                            # fail-open, при выключенной телеметрии
                            # pool=None → no-op.
                            await log_sql_error(
                                self.telemetry.pool,
                                turn_uid=state.current_turn_uid,
                                user_id=user_id,
                                chat_id=msg.chat_id,
                                platform=msg.platform,
                                bot_id=msg.bot_id,
                                model=state.current_model_display
                                or state.last_model_used,
                                db_name=state.current_db,
                                source="llm",
                                step=step,
                                sql=audit_sql,
                                error_type=classify_sql_error(e),
                                error_text=err_str,
                                duration_ms=duration * 1000,
                            )
                            if "timeout" in err_str.lower() or "MAX_EXECUTION_TIME" in err_str:
                                timeout_val = os.environ.get('SQL_QUERY_TIMEOUT', '15')
                                # Инструкция из README 3.2 для таймаута.
                                error_msg = (
                                    f"Запрос выполнялся слишком долго (лимит {timeout_val} сек) "
                                    "и был прерван. Упрости запрос (меньше JOIN, уже WHERE) "
                                    "и повтори, не меняя тему."
                                )
                            else:
                                # Инструкция из README 3.2 для ошибок выполнения.
                                error_msg = (
                                    f"Ошибка выполнения запроса: {err_str}. "
                                    "Прочитай текст ошибки и исправь SQL, не меняя тему."
                                )
                            messages.append({
                                "role": "tool",
                                "tool_call_id": tool_call["id"],
                                "content": error_msg,
                            })

                # После цикла
                if not final_text and step == max_steps:
                    logger.warning(
                        "Agent loop reached max_steps",
                        extra={
                            "steps": step,
                            "max_steps": max_steps,
                            "user_id": user_id,
                        },
                    )
                if not final_text:
                    messages.append({
                        "role": "system",
                        "content": "Ты уже собрал достаточно данных. НАПИШИ ФИНАЛЬНЫЙ ОТВЕТ ПОЛЬЗОВАТЕЛЮ. Больше не вызывай инструменты.",
                    })
                    final_response = await self.llm_client.chat(messages, tools=None, model_name=model_to_use)
                    self._accumulate_usage(state, final_response)
                    choice = final_response["choices"][0]
                    final_text = choice["message"].get("content") or ""
                    finish_reason = choice.get("finish_reason")

                    # Обрыв ответа: либо модель уперлась в max_tokens
                    # (finish_reason="length"), либо текст не заканчивается
                    # знаком препинания / закрытым HTML-тегом / закрывающей
                    # скобкой (модель оборвалась на полуслове даже при
                    # finish_reason="stop"). Текст, оканчивающийся на
                    # "</b>", "</i>", "</code>" и т.п., считается завершённым:
                    # последний символ ">" входит в список.
                    is_truncated = finish_reason == "length" or (
                        bool(final_text)
                        and not final_text.strip().endswith(
                            (".", "!", "?", ">", "`", ")", "]")
                        )
                    )

                    # Дожимаем ответ вторым запросом, иначе пользователь
                    # получит обрезанный на полуслове текст.
                    if is_truncated and final_text:
                        tail = final_text[-150:]
                        messages_continue = messages + [
                            {"role": "assistant", "content": final_text},
                            {
                                "role": "user",
                                "content": (
                                    "Твой предыдущий ответ оборвался из-за лимита длины. "
                                    "Продолжи ровно с того места, где ты остановился. "
                                    "Не повторяй уже написанное. Не начинай с вступлений, "
                                    "просто продолжи текст. Последние символы твоего "
                                    f"ответа: ...{tail}"
                                ),
                            },
                        ]
                        try:
                            response_cont = await self.llm_client.chat(
                                messages_continue, tools=None,
                                model_name=model_to_use,
                            )
                            self._accumulate_usage(state, response_cont)
                            cont_text = (
                                response_cont["choices"][0]["message"].get("content")
                                or ""
                            )
                        except Exception as e:
                            logger.warning(
                                "Не удалось дожать ответ после "
                                "finish_reason=length: %s", e,
                            )
                            cont_text = ""
                        if cont_text:
                            final_text = final_text + " " + cont_text

                if not final_text or not final_text.strip():
                    final_text = "⚠️ Я собрал данные, но не смог сформулировать вывод. Попробуйте уточнить вопрос."

                lower_text = final_text.lower()
                if "доступ запрещен" in lower_text or "извините" in lower_text or "к сожалению" in lower_text:
                    if len(final_text) > 150:
                        final_text = "⛔ Нет доступа к данным."

                if len(final_text) > self.max_message_length:
                    final_text = final_text[:self.max_message_length - 3] + "..."

                final_text = re.sub(r"execute_sql\s*\([^)]*\)", "", final_text).strip()

                await self._save_history(state, user_id, msg.text, final_text)

                await self._persist_session(state, user_id)

                audit_answer = final_text
                self._log_audit(state, msg, audit_question, audit_answer)
                self._log_turn_summary(
                    state, user_id, msg.chat_id, audit_question, final_text,
                )


                # Кнопки оценки ответа (👍/👎) — только на итоговом анализе
                # LLM-ветки и только при включённой телеметрии (без неё
                # оценку негде хранить). Команды и детерминированные
                # ответы кнопок не получают.
                feedback_markup = (
                    self._build_feedback_markup(
                        state.current_turn_uid, user_id,
                    )
                    if self.telemetry.enabled else None
                )
                return ChatResponse(
                    text=final_text, reply_markup=feedback_markup,
                )

            except Exception as e:
                logger.exception("Ошибка LLM")
                audit_answer = f"Ошибка LLM: {e}"
                self._log_audit(state, msg, audit_question, audit_answer)
                return ChatResponse(text=audit_answer)
        finally:
            lock.release()

    # ---------- Долгосрочная память: рендер и операции ----------
    async def _load_memory(self, user_id: str, state: SessionState) -> list[str]:
        """Подгружает факты из Redis, если в состоянии их ещё нет.

        Нужно для callback-хэндлеров адаптера: они не проходят через
        process_message и могут работать в «свежем» процессе.
        """
        if state.long_term_facts:
            return state.long_term_facts
        if self.cache_manager is None:
            return state.long_term_facts
        try:
            raw = await self.cache_manager.get(f"repdix:memory:{user_id}")
            if not raw:
                return state.long_term_facts
            loaded = json.loads(raw)
        except Exception as e:
            logger.warning("Не удалось загрузить память %s: %s", user_id, e)
            return state.long_term_facts
        if isinstance(loaded, list):
            state.long_term_facts = [str(f) for f in loaded]
        return state.long_term_facts

    @staticmethod
    def _fact_hash(fact: str) -> str:
        """Короткий хэш факта для callback_data: первые 8 символов md5.

        8 hex-символов влезают в лимит Telegram callback_data (64 байта)
        и с запасом покрывают список фактов одного пользователя.
        """
        return hashlib.md5(str(fact).encode("utf-8")).hexdigest()[:8]

    # Лимит подписи кнопки: Telegram допускает 1-64 символа на кнопку,
    # оставляем запас под префикс «❌ N. ».
    _MEMORY_BUTTON_LABEL_MAX = 30

    @staticmethod
    def _memory_button_label(fact: str) -> str:
        """Готовит подпись факта для Inline-кнопки (одна строка, <=30 симв.)."""
        label = re.sub(r"\s+", " ", str(fact or "")).strip()
        limit = RepdixEngine._MEMORY_BUTTON_LABEL_MAX
        if len(label) > limit:
            label = label[:limit - 3].rstrip() + "..."
        return label or "—"

    @staticmethod
    def _build_memory_markup(facts: list[str]) -> dict:
        """Собирает Inline-клавиатуру для /memory (dict формата Telegram).

        Кнопка удаления показывает текст факта («❌ 1. <текст>»), а
        callback_data привязан к содержимому (mem_edit_<hash> /
        mem_del_<hash>): индексы «плывут» после удаления, и кнопка могла
        бы изменить/удалить не тот факт.
        """
        rows: list[list[dict]] = []
        for idx, fact in enumerate(facts):
            fact_hash = RepdixEngine._fact_hash(fact)
            rows.append([
                {
                    "text": (
                        f"❌ {idx + 1}. "
                        f"{RepdixEngine._memory_button_label(fact)}"
                    ),
                    "callback_data": f"mem_del_{fact_hash}",
                },
                {
                    "text": f"✏️ {idx + 1}",
                    "callback_data": f"mem_edit_{fact_hash}",
                },
            ])
        rows.append([
            {"text": "➕ Добавить", "callback_data": "mem_add"},
            {"text": "🗑 Очистить всё", "callback_data": "mem_clear"},
        ])
        return {"inline_keyboard": rows}

    async def render_memory(self, user_id: str,
                             state: SessionState | None = None) -> ChatResponse:
        """Формирует ответ /memory: текст + кнопки управления фактами.

        Текст экранируется: факты вводит пользователь, а адаптер отправляет
        сообщение с parse_mode="HTML".
        """
        state = state or self.sessions.get(user_id)
        facts = await self._load_memory(user_id, state)

        if not facts:
            return ChatResponse(
                text=(
                    "🧠 Долгосрочная память пуста. Используйте "
                    "/remember <текст> или кнопку «Добавить»."
                ),
                reply_markup={
                    "inline_keyboard": [[
                        {"text": "➕ Добавить", "callback_data": "mem_add"},
                    ]],
                },
            )

        lines = ["🧠 Твоя память:"]
        for i, fact in enumerate(facts, 1):
            lines.append(f"{i}. {html.escape(str(fact))}")
        lines.append(
            "Удалить или изменить факт можно кнопками ниже "
            "(/forget <номер> тоже работает)."
        )
        return ChatResponse(
            text="\n".join(lines),
            reply_markup=self._build_memory_markup(facts),
        )

    async def memory_get(self, user_id: str, idx: int) -> str | None:
        """Возвращает факт по индексу (0-based) или None."""
        state = self.sessions.get(user_id)
        facts = await self._load_memory(user_id, state)
        if 0 <= idx < len(facts):
            return facts[idx]
        return None

    async def memory_find_by_hash(self, user_id: str,
                                  fact_hash: str) -> tuple[int, str] | None:
        """Ищет факт по хэшу (первые 8 символов md5 текста).

        Returns:
            (индекс, текст факта) или None, если факт уже удалён/изменён.
        """
        state = self.sessions.get(user_id)
        facts = await self._load_memory(user_id, state)
        target = (fact_hash or "").strip().lower()
        if not target:
            return None
        for idx, fact in enumerate(facts):
            if self._fact_hash(fact).lower() == target:
                return idx, fact
        return None

    async def memory_add(self, user_id: str, fact: str) -> bool:
        """Добавляет факт в долгосрочную память."""
        fact = (fact or "").strip()
        if not fact:
            return False
        state = self.sessions.get(user_id)
        facts = await self._load_memory(user_id, state)
        facts.append(fact)
        await self._save_memory(user_id, facts)
        return True

    async def memory_update(self, user_id: str, idx: int, fact: str) -> bool:
        """Заменяет факт по индексу (0-based)."""
        fact = (fact or "").strip()
        if not fact:
            return False
        state = self.sessions.get(user_id)
        facts = await self._load_memory(user_id, state)
        if not (0 <= idx < len(facts)):
            return False
        facts[idx] = fact
        await self._save_memory(user_id, facts)
        return True

    async def memory_delete(self, user_id: str, idx: int) -> bool:
        """Удаляет факт по индексу (0-based)."""
        state = self.sessions.get(user_id)
        facts = await self._load_memory(user_id, state)
        if not (0 <= idx < len(facts)):
            return False
        facts.pop(idx)
        await self._save_memory(user_id, facts)
        return True

    async def memory_delete_by_hash(self, user_id: str, fact_hash: str) -> bool:
        """Удаляет факт по хэшу. False — факт уже удалён/изменён."""
        found = await self.memory_find_by_hash(user_id, fact_hash)
        if found is None:
            return False
        idx, _fact = found
        return await self.memory_delete(user_id, idx)

    async def memory_update_by_hash(self, user_id: str, fact_hash: str,
                                     fact: str) -> bool:
        """Заменяет факт по хэшу. False — факт уже удалён/изменён."""
        found = await self.memory_find_by_hash(user_id, fact_hash)
        if found is None:
            return False
        idx, _old = found
        return await self.memory_update(user_id, idx, fact)

    async def memory_clear(self, user_id: str) -> None:
        """Полностью очищает долгосрочную память пользователя."""
        state = self.sessions.get(user_id)
        state.long_term_facts = []
        await self._save_memory(user_id, [])

    # ---------- Долгосрочная память ----------
    async def _save_memory(self, user_id: str, facts: list[str]) -> None:
        """Сохраняет долгосрочную память пользователя в Redis (TTL 30 дней).

        При отсутствии/сбое Redis просто логируем — факты остаются в
        state.long_term_facts на время жизни процесса (graceful degradation).
        """
        if self.cache_manager is None:
            return
        try:
            await self.cache_manager.set(
                f"repdix:memory:{user_id}",
                json.dumps(facts, ensure_ascii=False),
                ttl=30 * 86400,
            )
        except Exception as e:
            logger.warning("Не удалось сохранить память %s: %s", user_id, e)

    # ---------- Персистенция сессии (session:{user_id}) ----------
    async def _persist_session(self, state: SessionState, user_id: str) -> None:
        """Зеркалит current_db/current_model/summary/last_sqls в Redis.

        Ключ session:{user_id} (TTL 24 часа) дополняет repdix:history и
        repdix:memory: история и память живут отдельно, а выбранная БД,
        модель и последние SQL иначе теряются при рестарте процесса.
        При отсутствии/сбое Redis просто логируем (graceful degradation).
        """
        if self.cache_manager is None:
            return
        payload = {
            "current_db": state.current_db,
            "current_model": state.current_model,
            "summary": state.summary,
            "last_sqls": [str(s) for s in state.last_sqls],
        }
        try:
            await self.cache_manager.set(
                f"session:{user_id}",
                json.dumps(payload, ensure_ascii=False),
                ttl=86400,
            )
        except Exception as e:
            logger.warning("Не удалось сохранить сессию %s: %s", user_id, e)

    # ---------- Сохранение истории ----------
    async def _save_history(self, state: SessionState, user_id: str,
                             user_text: str, assistant_text: str) -> None:
        """Сохраняет пару user/assistant в историю и Redis.

        ВАЖНО: обрезка идёт по парам, чтобы не терять контекст. Устаревшие
        system-сообщения (из старых дампов Redis) при обрезке удаляются
        первыми; в промпт они не отправляются — state.summary инжектится
        в системный промпт отдельно.
        """
        state.history.append({"role": "user", "content": user_text})
        state.history.append({"role": "assistant", "content": assistant_text})

        if len(state.history) > self.max_history:
            trimmed = state.history[-self.max_history:]
            while trimmed and trimmed[0].get("role") == "system":
                trimmed.pop(0)
            state.history = trimmed

        if self.cache_manager is not None:
            await self.cache_manager.set(
                f"repdix:history:{user_id}",
                json.dumps(
                    {"history": state.history, "summary": state.summary},
                    ensure_ascii=False,
                ),
                ttl=86400,
            )

    # ---------- SELECT *: авторазвёртывание ----------
    async def _expand_select_star_sql(
        self,
        sql: str,
        state: SessionState,
        user_roles: list[str],
        default_schema: str,
    ) -> str | None:
        """Пробует развернуть SELECT * в явный список разрешённых полей.

        Колонки подгружаются заранее (async), затем синхронный
        rbac.expand_select_star получает их через коллбэк-словарь.

        Returns:
            Новый SQL (ещё не проверенный RBAC) или None, если развернуть
            не удалось.
        """
        current_db = getattr(state, "current_db", None)
        if self.db_manager is None or current_db is None:
            return None

        try:
            tables = self.rbac.extract_tables(sql, default_schema)
        except Exception as e:
            logger.debug("expand_select_star: не удалось разобрать SQL: %s", e)
            return None
        if not tables:
            return None

        columns_cache: dict[str, list[str]] = {}
        for qualified in tables:
            schema_part, table_part = self._split_qualified(
                qualified, default_schema,
            )
            try:
                columns = await self.db_manager.get_table_schema(
                    current_db, table_part, schema_part or None,
                )
            except Exception as e:
                logger.debug(
                    "expand_select_star: не удалось получить поля %s: %s",
                    qualified, e,
                )
                continue
            names = [
                str(c.get("column_name", ""))
                for c in (columns or [])
                if c.get("column_name")
            ]
            if names:
                columns_cache[qualified.lower()] = names
                columns_cache.setdefault(table_part.lower(), names)

        def _getter(name: str) -> list[str] | None:
            """Геттер колонок таблицы для expand_select_star: по полному имени или последнему компоненту."""
            key = str(name or "").lower()
            if not key:
                return None
            return columns_cache.get(key) or columns_cache.get(
                key.split(".")[-1]
            )

        try:
            expanded = self.rbac.expand_select_star(
                sql, user_roles, default_schema, all_columns_getter=_getter,
            )
        except Exception as e:
            logger.warning("expand_select_star: ошибка развёртывания: %s", e)
            return None

        if not expanded or expanded.strip() == (sql or "").strip():
            return None
        return expanded

    async def _try_expand_select_star(
        self,
        sql: str,
        state: SessionState,
        user_roles: list[str],
        default_schema: str,
        source: str,
    ) -> str | None:
        """Разворачивает SELECT * и повторно валидирует результат.

        Args:
            source: "llm" (tool_call) или "manual" (/sql) — для audit.log.

        Returns:
            Валидный SQL или None, если «починить» запрос не удалось.
        """
        user_id_for_log = getattr(state, "user_id", None) or "unknown"

        expanded = await self._expand_select_star_sql(
            sql, state, user_roles, default_schema,
        )
        if not expanded:
            audit_logger.info(json.dumps({
                "timestamp": datetime.now().isoformat(),
                "type": "expand_select_star_failed",
                "user_id": user_id_for_log,
                "source": source,
                "sql": (sql or "")[:1000],
            }, ensure_ascii=False))
            return None

        ok, message = self.rbac.validate_sql(
            expanded, user_roles, default_schema,
        )
        if not ok:
            logger.info(
                "expand_select_star: развёрнутый запрос не прошёл RBAC: %s",
                message,
            )
            log_violation(
                user_id_for_log,
                expanded,
                f"expand_select_star rejected: {message}",
            )
            return None

        self._log_star_expansion(sql, expanded, source=source)
        return expanded

    # ---------- Аудит ----------
    @staticmethod
    def _classify_answer_status(answer: str) -> str:
        """Классифицирует итоговый ответ для аудита: failed/truncated/ok."""
        text = str(answer or "")
        if text.startswith("⚠️") or text.startswith("⛔") or text.startswith("Ошибка"):
            return "failed"
        if text.endswith("..."):
            return "truncated"
        return "ok"

    async def _faq_report(self, days: int) -> str:
        """Собирает отчёт /faq из MySQL-телеметрии (read-only, без LLM).

        Отчёт — инструмент наблюдения: помимо топ-N групп с полным списком
        исходных вопросов (идентификаторы ``turns.uid``) содержит счётчики
        журнала действий за период (``faq_actions``, fail-soft: ошибка
        чтения → отметка «данные недоступны» в отчёте) и распределение
        размеров групп.

        Args:
            days: глубина периода в днях.

        Returns:
            Текст отчёта. При выключенной телеметрии (нет подключения к
            db_repdix) — внятное сообщение (команда не падает).
        """
        if not self.telemetry.enabled:
            return (
                "Телеметрия пуста или выключена: подключение к MySQL "
                "(db_repdix) не установлено."
            )
        try:
            rows, total = await fetch_question_rows(self.telemetry.pool, days)
        except Exception as e:
            logger.warning("faq: не удалось прочитать телеметрию: %s", e)
            return f"Не удалось прочитать телеметрию: {e}"
        # Группы последнего отчёта — для /faq approve <N> (N — номер из
        # этого отчёта; хранится в памяти процесса до следующего /faq).
        self._last_faq_groups = rank_groups(rows)
        self._last_faq_days = days
        # Счётчики журнала действий за период: fail-soft внутри
        # fetch_action_counts (ошибка чтения → None → в отчёте отметка
        # «данные недоступны»; сам отчёт при этом не роняется).
        action_counts = await fetch_action_counts(self.telemetry.pool, days)
        return build_report(rows, days, total, action_counts)

    # ------------------------------------------------------------------
    # Оценки ответов (кнопки 👍/👎 под итоговым анализом)
    # ------------------------------------------------------------------

    def _remember_turn_meta(self, *, turn_uid: int, user_id: str,
                            model: str | None, question: str) -> None:
        """Запоминает мету последнего хода для оценок (индекс в памяти).

        Вызывается из _log_audit(): к моменту нажатия пользователем
        👍/👎 очередь телеметрии могла ещё не слиться в MySQL, поэтому
        rate_turn() сначала смотрит в этот индекс и лишь затем читает
        таблицу turns. Индекс ограничен (_TURN_META_LIMIT), старейшие
        записи вытесняются.

        Args:
            turn_uid: uid хода (0 — индекс не пополняется).
            user_id: автор вопроса (владелец хода для проверки оценок).
            model: модель хода (дубль в строку оценки).
            question: текст вопроса (превью обрезается до 500 символов).
        """
        if not turn_uid:
            return
        self._turn_meta_index[turn_uid] = {
            "user_id": str(user_id),
            "model": model,
            "question_preview": str(question or "")[:500],
        }
        self._turn_meta_index.move_to_end(turn_uid)
        while len(self._turn_meta_index) > _TURN_META_LIMIT:
            self._turn_meta_index.popitem(last=False)

    @staticmethod
    def _build_feedback_markup(turn_uid: int, user_id: str) -> dict | None:
        """Собирает inline-клавиатуру «👍 / 👎» под ответом для оценки.

        callback_data содержит user_id автора — быстрый фильтр «оценку
        может нажать только автор вопроса» для групповых чатов (формальная
        проверка владельца — в rate_turn() по мете хода).

        Args:
            turn_uid: uid оцениваемого хода (0 — кнопок нет).
            user_id: автор вопроса.

        Returns:
            dict-клавиатура Telegram или None.
        """
        if not turn_uid:
            return None
        return {"inline_keyboard": [[
            {
                "text": "👍",
                "callback_data": f"rate_{user_id}_{turn_uid}_up",
            },
            {
                "text": "👎",
                "callback_data": f"rate_{user_id}_{turn_uid}_down",
            },
        ]]}

    async def rate_turn(self, user_id: str, chat_id: str, turn_uid: int,
                        rating: str) -> tuple[bool, str]:
        """Сохраняет оценку ответа пользователя (👍/👎) в turn_feedback.

        Проверки: оценка только автором вопроса (мета — из индекса
        последних ходов, при промахе — из таблицы turns телеметрии);
        в строку оценки дублируются model/question_preview — краткое
        саммари для отчёта /feedback без JOIN. Повторная оценка
        перезаписывает предыдущую (UPSERT, комментарий сохраняется).

        Args:
            user_id: ID поставившего оценку (строка ядра).
            chat_id: ID чата (строка ядра).
            turn_uid: uid оцениваемого хода (18-значный bigint).
            rating: ``up`` или ``down``.

        Returns:
            ``(успех, сообщение пользователю)``. Отказ — невалидная
            оценка, телеметрия выключена, ход не найден, оценивающий не
            автор вопроса или ошибка БД.
        """
        if rating not in VALID_RATINGS:
            return False, "Неизвестная оценка."
        if not self.telemetry.enabled:
            return False, (
                "Оценки недоступны: телеметрия MySQL (db_repdix) не "
                "подключена."
            )
        if not turn_uid:
            return False, "Не удалось опознать ход для оценки."
        meta = self._turn_meta_index.get(turn_uid)
        if meta is None:
            # В индексе только последние ходы: для старых сообщений
            # (или после перезапуска процесса) — фолбэк в таблицу turns.
            try:
                meta = await fetch_turn_meta(self.telemetry.pool, turn_uid)
            except Exception as e:
                logger.warning(
                    "feedback: не удалось прочитать ход %s из телеметрии: %s",
                    turn_uid, e,
                )
                meta = None
        if meta is None:
            return False, (
                "Не удалось найти ход для оценки — возможно, база "
                "телеметрии сброшена."
            )
        if str(meta.get("user_id") or "") != str(user_id):
            return False, "Оценить ответ может только автор вопроса."
        ok = await save_rating(
            self.telemetry.pool,
            turn_uid=turn_uid, user_id=user_id, chat_id=chat_id,
            model=meta.get("model"),
            question_preview=meta.get("question_preview"),
            rating=rating,
        )
        if not ok:
            return False, "Не удалось сохранить оценку — телеметрия недоступна."
        return True, "Спасибо! Оценка учтена."

    async def save_feedback_comment(self, user_id: str, turn_uid: int,
                                    comment: str) -> tuple[bool, str]:
        """Сохраняет комментарий пользователя к его оценке ответа.

        Комментарий возможен только к существующей оценке (строка
        turn_feedback пары (turn_uid, user_id)); владельца гарантирует
        сам UX: кнопка «💬 Комментарий» появляется после нажатия 👍/👎
        и FSM-ввод привязан к пользователю.

        Args:
            user_id: автор оценки (строка ядра).
            turn_uid: uid оцениваемого хода (18-значный bigint).
            comment: текст комментария.

        Returns:
            ``(успех, сообщение пользователю)``.
        """
        if not self.telemetry.enabled:
            return False, (
                "Оценки недоступны: телеметрия MySQL (db_repdix) не "
                "подключена."
            )
        if not comment or not comment.strip():
            return False, "Комментарий не может быть пустым."
        ok = await save_comment(
            self.telemetry.pool, turn_uid, user_id, comment,
        )
        if not ok:
            return False, (
                "Не удалось сохранить комментарий: оценка не найдена или "
                "телеметрия недоступна."
            )
        return True, "Комментарий сохранён. Спасибо!"

    async def _feedback_report(self, days: int) -> str:
        """Собирает отчёт /feedback из MySQL-телеметрии (read-only).

        Args:
            days: глубина периода в днях.

        Returns:
            Текст отчёта (общая статистика, разрез по моделям, последние
            плохие оценки). При выключенной телеметрии — внятное сообщение
            (команда не падает).
        """
        if not self.telemetry.enabled:
            return (
                "Телеметрия пуста или выключена: подключение к MySQL "
                "(db_repdix) не установлено."
            )
        try:
            data = await fetch_feedback_report(self.telemetry.pool, days)
        except Exception as e:
            logger.warning("feedback: не удалось прочитать оценки: %s", e)
            return f"Не удалось прочитать оценки: {e}"
        return build_feedback_report(data, days)

    async def _errors_report(self, days: int) -> str:
        """Собирает отчёт /errors из MySQL-телеметрии (read-only).

        Отчёт по журналу падения SQL-запросов (таймауты и ошибки
        выполнения, таблица ``db_repdix.sql_errors``, запись —
        app/core/sql_error_store.py): счётчики по типам, разрез по БД и
        моделям, последние события с ``turn_uid`` для сверки с ходами.

        Args:
            days: глубина периода в днях.

        Returns:
            Текст отчёта. При выключенной телеметрии — внятное сообщение
            (команда не падает).
        """
        if not self.telemetry.enabled:
            return (
                "Телеметрия пуста или выключена: подключение к MySQL "
                "(db_repdix) не установлено."
            )
        try:
            data = await fetch_error_report(self.telemetry.pool, days)
        except Exception as e:
            logger.warning("errors: не удалось прочитать журнал SQL-ошибок: %s", e)
            return f"Не удалось прочитать журнал SQL-ошибок: {e}"
        return build_error_report(data, days)

    async def _faq_approve(self, index: int, user_id: str) -> str:
        """Одобряет группу вопросов как FAQ-пример «вопрос → проверенный SQL».

        Берёт группу № ``index`` из последнего отчёта ``/faq``, находит в
        телеметрии самый свежий ход этой группы, в котором выполнился SQL,
        и сохраняет пару в таблицу ``faq_examples`` (MySQL, db_repdix).
        Если пример с таким же нормализованным вопросом уже есть —
        обновляет его. Кэш инъекций в промпт инвалидируется. Успешное
        одобрение фиксируется в журнале действий ``faq_actions``
        (app/core/faq_journal.py, fail-open): метка approve — сигнал,
        который нельзя восстановить задним числом.

        Args:
            index: номер группы в последнем отчёте (1-based).
            user_id: администратор, одобривший пример (метаданные).

        Returns:
            Сообщение об результате (одобрено/обновлено, нет группы,
            не было SQL, база данных недоступна).
        """
        groups = self._last_faq_groups
        if not groups:
            return (
                "Сначала выполните /faq — номер группы берётся из "
                "свежего отчёта."
            )
        if not 1 <= index <= len(groups):
            return (
                f"Группы №{index} нет в последнем отчёте "
                f"(всего групп: {len(groups)})."
            )
        group = groups[index - 1]
        if not self.telemetry.enabled:
            return (
                "Телеметрия пуста или выключена: подключение к MySQL "
                "(db_repdix) не установлено."
            )
        try:
            rows, _total = await fetch_question_rows(
                self.telemetry.pool, self._last_faq_days,
            )
        except Exception as e:
            logger.warning("faq: не удалось прочитать телеметрию: %s", e)
            return f"Не удалось прочитать телеметрию: {e}"

        # Самый свежий ход группы с выполненным SQL (последний SQL хода —
        # тот, который сформировал ответ).
        candidates = sorted(
            (
                row for row in rows
                if normalize_question(
                    str(row.get("question") or "")
                ) == group["key"]
            ),
            key=lambda row: str(row.get("ts") or ""),
            reverse=True,
        )
        best_sql = ""
        best_ts = ""
        for row in candidates:
            sqls = parse_turn_sqls(row.get("sqls"))
            if sqls:
                best_sql = sqls[-1]
                best_ts = str(row.get("ts") or "")
                break
        if not best_sql:
            return (
                f"В ходах группы «{group['key'][:60]}» не выполнено ни "
                "одного SQL — одобрять нечего."
            )

        entries = await load_faq_entries(self.telemetry.pool)
        entry = make_faq_entry(
            question=group["question"], sql=best_sql,
            user_id=user_id, source_ts=best_ts,
        )
        existing = next(
            (
                position for position, item in enumerate(entries)
                if normalize_question(str(item.get("question") or ""))
                == group["key"]
            ),
            None,
        )
        if existing is None:
            entries.append(entry)
            action = "добавлен"
        else:
            entries[existing] = entry
            action = "обновлён"
        if not await save_faq_entries(self.telemetry.pool, entries):
            return "Не удалось сохранить в базу (db_repdix) — повторите позже."
        self._faq_cache_at = 0.0
        # Журнал действий /faq: метка approve рождается только в момент
        # действия админа и не восстанавливается задним числом (данные для
        # решения о необходимости семантической близости). fail-open:
        # ошибка записи журнала не влияет на результат одобрения.
        await log_faq_action(
            self.telemetry.pool,
            ACTION_APPROVE,
            actor_id=user_id,
            group_index=index,
            question=str(group["question"]),
            details={"updated": existing is not None, "source_ts": best_ts},
        )
        return (
            f"✅ FAQ-пример {action} (№{len(entries)}): "
            f"«{str(group['question'])[:80]}»\nSQL: {best_sql[:200]}"
        )

    async def _faq_list(self) -> str:
        """Показывает курируемые FAQ-примеры из MySQL (нумерованный список).

        Returns:
            Список с номерами (для ``/faq drop <N>``) либо сообщение
            «пока пусто» с подсказкой.
        """
        if not self.telemetry.enabled:
            return (
                "Телеметрия пуста или выключена: подключение к MySQL "
                "(db_repdix) не установлено."
            )
        entries = await load_faq_entries(self.telemetry.pool)
        if not entries:
            return (
                "FAQ-примеров пока нет. Выполните /faq, затем "
                "/faq approve <номер группы>."
            )
        lines = [f"📚 FAQ-примеры ({len(entries)}):", ""]
        for position, entry in enumerate(entries, 1):
            question = str(entry.get("question") or "")[:80]
            sql = str(entry.get("sql") or "")
            sql_short = sql[:100] + ("…" if len(sql) > 100 else "")
            created = str(entry.get("created_at") or "")[:10]
            lines.append(f"{position}. {question}")
            lines.append(f"   SQL: {sql_short}; {created}")
        lines.append("")
        lines.append("Удалить пример: /faq drop <номер>.")
        return "\n".join(lines)

    async def _faq_drop(self, index: int) -> str:
        """Удаляет FAQ-пример по номеру из ``/faq list``.

        Args:
            index: номер примера (1-based).

        Returns:
            Сообщение об результате.
        """
        entries = await load_faq_entries(self.telemetry.pool)
        if not entries:
            return "FAQ пуст — удалять нечего."
        if not 1 <= index <= len(entries):
            return f"Примера №{index} нет (всего: {len(entries)})."
        removed = entries.pop(index - 1)
        if not await save_faq_entries(self.telemetry.pool, entries):
            return "Не удалось сохранить в базу (db_repdix) — повторите позже."
        self._faq_cache_at = 0.0
        return (
            f"✅ Пример удалён: «{str(removed.get('question') or '')[:80]}»"
        )

    async def _get_faq_entries(self) -> list[dict]:
        """Возвращает FAQ-примеры из MySQL с кэшем в памяти (TTL).

        Кэшируются и непустые, и пустые результаты — чтобы не обращаться
        к БД на каждое сообщение, когда FAQ пуст. Инвалидация — при
        approve/drop (``_faq_cache_at = 0``).

        Returns:
            Список записей (пустой — БД недоступна или FAQ пуст).
        """
        now = time.monotonic()
        if now - self._faq_cache_at < _FAQ_CACHE_TTL:
            return self._faq_cache_entries
        entries = await load_faq_entries(self.telemetry.pool)
        self._faq_cache_at = now
        self._faq_cache_entries = entries
        return entries

    async def _faq_examples_block(self, question: str) -> str:
        """Собирает блок промпта с самыми похожими FAQ-примерами.

        Отбирает не более ``_FAQ_INJECT_LIMIT`` примеров по похожести с
        вопросом (app/core/faq_store.py::find_similar_faq). Нет примеров
        или нет похожих — пустая строка (блок в промпт не попадает).
        Ошибки БД обработаны внутри load_faq_entries (пустой список).

        Args:
            question: вопрос пользователя (сырой текст).

        Returns:
            Блок для системного промпта или пустая строка.
        """
        entries = await self._get_faq_entries()
        if not entries:
            return ""
        similar = find_similar_faq(question, entries, limit=_FAQ_INJECT_LIMIT)
        if not similar:
            return ""
        lines = [
            "\n\nПроверенные запросы (выборка администратора — используй "
            "как ориентир для похожих вопросов):"
        ]
        for entry in similar:
            lines.append(
                f"- Вопрос: {str(entry.get('question') or '')}\n"
                f"  SQL: {str(entry.get('sql') or '')}"
            )
        lines.append(
            "Если вопрос отличается по смыслу — не копируй SQL дословно, "
            "адаптируй условия фильтрации."
        )
        return "\n".join(lines)

    def _log_audit(self, state: SessionState, msg: ChatMessage,
                    question: str, answer: str) -> None:
        """Структурированный аудит хода в audit.log (JSON) + сводка в очередь телеметрии."""
        data = {
            "timestamp": datetime.now().isoformat(),
            "user_id": msg.user_id,
            "chat_id": msg.chat_id,
            "platform": msg.platform,
            "bot_id": msg.bot_id,
            "question": question,
            "answer": answer,
            "db": state.current_db,
            "model": state.current_model or "default",
            "model_used": state.last_model_used,
            "turn_uid": state.current_turn_uid,
            "turn": state.current_turn_step,
            "status": self._classify_answer_status(answer),
            "sql_count": state.current_turn_sql_count,
            "steps_used": state.current_turn_step,
        }
        if state.current_turn_started_at:
            data["duration_sec"] = round(
                (datetime.now() - datetime.fromisoformat(
                    state.current_turn_started_at
                )).total_seconds(),
                3,
            )
        audit_logger.info(json.dumps(data, ensure_ascii=False))
        # Дублируем сводку хода в MySQL-телеметрию (неблокирующая постановка
        # в очередь; при выключенной телеметрии — no-op с WARNING один раз
        # на инстанс). Полный текст вопроса и ответа теперь пишется и в
        # таблицу turns (колонки question/answer — доступ из внешних
        # приложений); audit.log продолжает хранить полную аудиторскую
        # запись. Здесь также метрики хода и SQL хода (для /faq approve).
        self.telemetry.log_turn({
            "ts": data["timestamp"],
            "turn_uid": data["turn_uid"],
            "user_id": msg.user_id,
            "chat_id": msg.chat_id,
            "platform": msg.platform,
            "bot_id": msg.bot_id,
            # turns.model — фактическое имя использованной модели
            # (model_name из models.yaml), а не алиас конфигурации;
            # если имя не разрешено (команды, нет llm_client) — алиас.
            "model": state.current_model_display or data["model_used"],
            "question": question,
            # Ключ дешёвой агрегации по нормализованному тексту вопроса:
            # sha256-хеш (faq_report.question_norm_key) + версия правил
            # нормализации; GROUP BY question_norm в SQL не требует
            # пересчёта нормализации по истории. Старые строки догоняет
            # ручной батчевый скрипт backfill_question_norm.py.
            "question_norm": question_norm_key(question),
            "question_norm_ver": NORMALIZATION_VERSION,
            "answer": answer,
            "answer_status": data["status"],
            "steps_used": data["steps_used"],
            "sql_count": data["sql_count"],
            "duration_sec": data.get("duration_sec"),
            "prompt_tokens": state.current_turn_usage.get("prompt_tokens"),
            "completion_tokens": state.current_turn_usage.get("completion_tokens"),
            "total_tokens": state.current_turn_usage.get("total_tokens"),
            "sqls": (
                json.dumps(
                    [str(s)[:2000] for s in state.current_turn_sqls],
                    ensure_ascii=False,
                )
                if state.current_turn_sqls else None
            ),
        })
        # Мета хода в индекс оценок: очередь log_turn может не успеть
        # слиться к моменту нажатия пользователем 👍/👎 — rate_turn()
        # берёт мету сначала отсюда (см. _remember_turn_meta).
        self._remember_turn_meta(
            turn_uid=data["turn_uid"], user_id=msg.user_id,
            model=data["model_used"], question=question,
        )

    def _accumulate_usage(self, state: SessionState,
                            response: dict | None) -> None:
        """Накапливает расход токенов LLM по всем вызовам хода.

        Args:
            state: состояние сессии (хранит аккумулятор current_turn_usage,
                сбрасывается в начале каждого вопроса).
            response: ответ LLM (результат model_dump()); может быть None
                или без поля usage (например, у некоторых прокси).
        """
        usage = (response or {}).get("usage") or {}
        if not isinstance(usage, dict):
            return
        for key in ("prompt_tokens", "completion_tokens", "total_tokens"):
            value = usage.get(key)
            if isinstance(value, int) and value >= 0:
                state.current_turn_usage[key] = (
                    state.current_turn_usage.get(key, 0) + value
                )

    def _log_turn_summary(self, state: SessionState, user_id: str,
                           chat_id: str, question: str, answer: str) -> None:
        """Сводка по одному turn: связывает question/answer со step-логами."""
        data = {
            "timestamp": datetime.now().isoformat(),
            "type": "turn_summary",
            "turn_uid": state.current_turn_uid,
            "user_id": user_id,
            "chat_id": chat_id,
            "question_preview": str(question or "")[:200],
            "answer_status": self._classify_answer_status(answer),
            "sql_count": state.current_turn_sql_count,
            "steps_used": state.current_turn_step,
        }
        if state.current_turn_started_at:
            data["duration_sec"] = round(
                (datetime.now() - datetime.fromisoformat(
                    state.current_turn_started_at
                )).total_seconds(),
                3,
            )
        audit_logger.info(json.dumps(data, ensure_ascii=False))

    def _log_sql_audit(self, sql: str, duration: float, status: str,
                        error: str | None = None, source: str = "llm", *,
                        state: SessionState | None = None,
                        user_id: str | None = None,
                        chat_id: str | None = None,
                        tool: str = "execute_sql") -> None:
        """Пишет SQL-аудит. source: 'llm' (из tool_call) или 'manual' (/sql).

        turn_uid/user_id/chat_id/step связывают запись с конкретным turn.
        """
        data = {
            "timestamp": datetime.now().isoformat(),
            "type": f"sql_{source}",
            "sql": sql,
            "duration_sec": round(duration, 3),
            "status": status,
            "turn_uid": (
                getattr(state, "current_turn_uid", 0) if state else 0
            ),
            "user_id": user_id,
            "chat_id": chat_id,
            "step": getattr(state, "current_turn_step", 0) if state else 0,
            "tool": tool,
        }
        if error:
            data["error"] = error
        audit_logger.info(json.dumps(data, ensure_ascii=False))

    def _log_star_expansion(self, original_sql: str, expanded_sql: str,
                            source: str = "llm") -> None:
        """Пишет в audit.log факт авторазвёртывания SELECT *."""
        audit_logger.info(json.dumps({
            "timestamp": datetime.now().isoformat(),
            "type": "select_star_expanded",
            "source": source,
            "original_sql": original_sql,
            "expanded_sql": expanded_sql,
        }, ensure_ascii=False))