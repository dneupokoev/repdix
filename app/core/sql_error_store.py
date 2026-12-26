# app/core/sql_error_store.py
dv_file_version = '261225.01'
"""Журнал падений SQL-запросов: таймауты и ошибки выполнения (MySQL, ``db_repdix.sql_errors``).

Прерывания по таймауту (серверный ``MAX_EXECUTION_TIME``/``max_statement_time``
или клиентский ``wait_for``) и прочие ошибки ``execute_query`` раньше жили
только в audit.log (``_log_sql_audit``) и в tool-сообщениях LLM: в
запросной телеметрии их не было вовсе, и «сколько таймаутов и где»
приходилось узнавать грепом по ротирующемуся файлу. Журнал делает эти
события строками MySQL (append-only; типы — константы ``ERROR_TYPE_*``):

- ``timeout`` — запрос прерван по таймауту (серверный лимит или
  клиентский ``wait_for``);
- ``db_error`` — ошибка драйвера/БД (``aiomysql.Error``);
- ``other`` — прочие исключения при выполнении SQL.

Контекст записи связывает событие с ходом телеметрии (``turn_uid``),
пользователем, шагом Agent Loop, целевой БД и источником запроса
(``llm`` — tool_call agent loop, ``manual`` — команда ``/sql``).

Запись — ``log_sql_error``: fail-open для аналитики (любая ошибка БД —
WARNING, основной сценарий не роняется). Пул — ``TelemetryStore.pool``;
таблица ``sql_errors`` создаётся ``TelemetryStore.start()`` (DDL —
app/core/telemetry.py::_SCHEMA_SQL_ERRORS). Чтение —
``fetch_error_report`` + ``build_error_report`` (read-only отчёт
админ-команды ``/errors``).

Точки вызова записи (состояние на 2026-12-07):
- agent loop (tool ``execute_sql``) — app/core/engine.py, ветка except
  вокруг ``execute_query``;
- ручной ``/sql`` — app/core/engine.py, ветка except вокруг
  ``execute_query``;
- прочие места (ошибки LLM-вызовов, RBAC-отказы) — точек вызова нет:
  RBAC/валидация живут в security.log, fallback LLM — в llm_client.
"""

import logging
from datetime import datetime, timedelta

import aiomysql

from app.core.settings import APP_VERSION
from app.core.uid_gen import uid_gen

logger = logging.getLogger(__name__)

# Типы ошибок журнала (значения колонки sql_errors.error_type).
ERROR_TYPE_TIMEOUT = "timeout"
ERROR_TYPE_DB = "db_error"
ERROR_TYPE_OTHER = "other"

_TYPES = frozenset({ERROR_TYPE_TIMEOUT, ERROR_TYPE_DB, ERROR_TYPE_OTHER})

# Источники запроса (значения колонки sql_errors.source).
_SOURCE_LLM = "llm"
_SOURCE_MANUAL = "manual"
_SOURCES = frozenset({_SOURCE_LLM, _SOURCE_MANUAL})

# Капы текстов: записи журнала должны оставаться компактными для
# аналитических выборок; полные тексты запросов не нужны и в audit.log.
_SQL_TEXT_LIMIT = 4000
_ERROR_TEXT_LIMIT = 2000

# Сколько последних событий показывает отчёт /errors.
_RECENT_LIMIT = 10

# Подписи типов для текста отчёта /errors.
_TYPE_LABELS = {
    ERROR_TYPE_TIMEOUT: "таймауты",
    ERROR_TYPE_DB: "ошибки БД",
    ERROR_TYPE_OTHER: "прочие",
}

# Порядок колонок совпадает с порядком полей в log_sql_error().
_INSERT_SQL_ERROR = """
INSERT INTO sql_errors (
    uid, ts, turn_uid, user_id, chat_id, platform, bot_id, model,
    db_name, source, step, sql_text, error_type, error_text, duration_ms,
    app_version
) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
"""


def _to_bigint(value: object) -> int | None:
    """Конвертирует ID (user/chat/turn uid) в int для BIGINT-колонок.

    Args:
        value: исходное значение (строка ядра, число или None).

    Returns:
        Целое число или None, если значение отсутствует/нечисловое
        (журнал best-effort: запись при этом не блокируется).
    """
    if value is None:
        return None
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def _to_int(value: object) -> int | None:
    """Конвертирует номер шага в int для INT UNSIGNED-колонки.

    Args:
        value: исходное значение (число, строка или None).

    Returns:
        Целое число или None (NULL в колонке), если значение не число.
    """
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _to_float(value: object) -> float | None:
    """Конвертирует длительность в float для DOUBLE-колонки.

    Args:
        value: исходное значение (число, строка или None).

    Returns:
        Дробное число или None (NULL в колонке), если значение не число.
    """
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _to_text(value: object, limit: int) -> str | None:
    """Приводит текстовое поле к строке и обрезает до капа колонки.

    Журнал best-effort: лучше потерять хвост длинного SQL, чем всю
    запись (строгий режим MySQL отклонил бы строку целиком).

    Args:
        value: исходное значение (строка или None).
        limit: кап текста в символах (размер колонки или кап модуля).

    Returns:
        Строка не длиннее ``limit`` или None.
    """
    if value is None:
        return None
    text = str(value)
    return text[:limit] if len(text) > limit else text


def is_timeout_error(err: object) -> bool:
    """Проверяет текст ошибки выполнения SQL на признак таймаута.

    Признаки те же, что раньше жила проверка в engine: подстрока
    ``timeout`` (в нижнем регистре) или имя серверного лимита
    ``MAX_EXECUTION_TIME``; клиентский ``wait_for`` поднимает исключение
    db_manager с текстом «Query timeout exceeded ...», оно тоже
    попадает под ``timeout``.

    Args:
        err: исключение или текст ошибки выполнения SQL.

    Returns:
        True — ошибку можно квалифицировать как таймаут.
    """
    low = str(err or "").lower()
    return "timeout" in low or "max_execution_time" in low


def classify_sql_error(err: BaseException) -> str:
    """Квалифицирует исключение выполнения SQL в тип журнала.

    Args:
        err: исключение из ветки ``except`` вокруг ``execute_query``.

    Returns:
        ``ERROR_TYPE_TIMEOUT`` — таймаут; ``ERROR_TYPE_DB`` — ошибка
        драйвера/БД (``aiomysql.Error``); иначе ``ERROR_TYPE_OTHER``.
    """
    if is_timeout_error(err):
        return ERROR_TYPE_TIMEOUT
    if isinstance(err, aiomysql.Error):
        return ERROR_TYPE_DB
    return ERROR_TYPE_OTHER


async def log_sql_error(
    pool: aiomysql.Pool | None,
    *,
    turn_uid: object = None,
    user_id: object = None,
    chat_id: object = None,
    platform: object = None,
    bot_id: object = None,
    model: object = None,
    db_name: object = None,
    source: str = _SOURCE_LLM,
    step: object = None,
    sql: object = None,
    error_type: str,
    error_text: object = None,
    duration_ms: object = None,
    app_version: object = APP_VERSION,
) -> bool:
    """Записывает падение SQL-запроса в ``sql_errors`` (fail-open).

    Ошибка журналирования НЕ роняет основной сценарий: любая проблема БД
    логируется как WARNING, функция возвращает False. Вызов для аналитики —
    best-effort; таблицу ``sql_errors`` создаёт ``TelemetryStore.start()``.

    Args:
        pool: пул aiomysql из ``TelemetryStore.pool`` (None — журнал
            выключен, запись пропускается).
        turn_uid: uid хода телеметрии, в котором произошла ошибка.
        user_id: ID пользователя на платформе источника.
        chat_id: ID чата.
        platform: источник хода (telegram/cli/...).
        bot_id: @username бота (для нескольких ботов на общей БД).
        model: модель хода (фактическое имя или ``algorithm (command)``).
        db_name: целевая БД, в которой выполнялся запрос.
        source: источник запроса (``llm`` — tool_call agent loop,
            ``manual`` — команда ``/sql``). Неизвестный источник — пропуск
            записи с WARNING.
        step: номер шага Agent Loop.
        sql: текст упавшего SQL (кап ``_SQL_TEXT_LIMIT``).
        error_type: тип ошибки (константы ``ERROR_TYPE_*``). Неизвестный
            тип — пропуск записи с WARNING.
        error_text: текст ошибки (кап ``_ERROR_TEXT_LIMIT``).
        duration_ms: длительность выполнения до прерывания, мс.
        app_version: версия приложения на момент ошибки (по умолчанию
            единая ``APP_VERSION`` из app/core/settings.py).

    Returns:
        True — запись выполнена; False — пул не задан, неизвестный тип/
        источник или ошибка БД (WARNING).
    """
    if pool is None:
        logger.debug(
            "sql errors: пул не задан — ошибка %s не записана", error_type,
        )
        return False
    if error_type not in _TYPES:
        logger.warning(
            "sql errors: неизвестный тип ошибки %r — запись пропущена",
            error_type,
        )
        return False
    if source not in _SOURCES:
        logger.warning(
            "sql errors: неизвестный источник %r — запись пропущена", source,
        )
        return False
    try:
        params = (
            uid_gen.generate(_sync=True),
            datetime.now(),
            _to_bigint(turn_uid),
            _to_bigint(user_id),
            _to_bigint(chat_id),
            _to_text(platform, 16),
            _to_text(bot_id, 64),
            _to_text(model, 128),
            _to_text(db_name, 64),
            source,
            _to_int(step),
            _to_text(sql, _SQL_TEXT_LIMIT),
            error_type,
            _to_text(error_text, _ERROR_TEXT_LIMIT),
            _to_float(duration_ms),
            _to_text(app_version, 32),
        )
        async with pool.acquire() as conn:
            async with conn.cursor() as cur:
                await cur.execute(_INSERT_SQL_ERROR, params)
    except Exception as e:
        logger.warning(
            "sql errors: не удалось записать ошибку %s: %s", error_type, e,
        )
        return False
    return True


async def fetch_error_report(pool: aiomysql.Pool, days: int) -> dict:
    """Читает агрегаты журнала ошибок SQL за период для отчёта ``/errors``.

    Пять запросов к ``sql_errors`` (таблица мелкая — падений мало,
    предагрегации не нужны): общее число, счётчики по ``error_type``,
    разрезы по ``db_name`` и ``model`` и последние события с текстами.

    Args:
        pool: пул телеметрии (``TelemetryStore.pool``).
        days: глубина периода в днях (граница — ``now - days``).

    Returns:
        Словарь ``{"total": int, "by_type": [{"type", "count"}, ...],
        "by_db": [{"db", "count"}, ...], "by_model": [{"model", "count"},
        ...], "recent": [{"ts", "turn_uid", "type", "db", "source",
        "step", "sql", "error"}, ...] (сначала свежие, не более
        _RECENT_LIMIT)}``.

    Raises:
        Exception: БД недоступна или схема не совпадает — вызывающая
        сторона трактует как «телеметрия недоступна».
    """
    cutoff = datetime.now() - timedelta(days=days)
    async with pool.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                "SELECT COUNT(*) FROM sql_errors WHERE ts >= %s", (cutoff,),
            )
            rows = await cur.fetchall()
            total = int(rows[0][0]) if rows else 0
            await cur.execute(
                "SELECT error_type, COUNT(*) FROM sql_errors"
                " WHERE ts >= %s GROUP BY error_type"
                " ORDER BY COUNT(*) DESC",
                (cutoff,),
            )
            by_type = [
                {"type": str(r[0]), "count": int(r[1])}
                for r in await cur.fetchall()
            ]
            await cur.execute(
                "SELECT IFNULL(db_name, ''), COUNT(*) FROM sql_errors"
                " WHERE ts >= %s GROUP BY db_name"
                " ORDER BY COUNT(*) DESC LIMIT 5",
                (cutoff,),
            )
            by_db = [
                {"db": str(r[0] or ""), "count": int(r[1])}
                for r in await cur.fetchall()
            ]
            await cur.execute(
                "SELECT IFNULL(model, ''), COUNT(*) FROM sql_errors"
                " WHERE ts >= %s GROUP BY model"
                " ORDER BY COUNT(*) DESC LIMIT 5",
                (cutoff,),
            )
            by_model = [
                {"model": str(r[0] or ""), "count": int(r[1])}
                for r in await cur.fetchall()
            ]
            await cur.execute(
                "SELECT ts, turn_uid, error_type, IFNULL(db_name, ''), source,"
                " step, sql_text, error_text FROM sql_errors"
                " WHERE ts >= %s ORDER BY ts DESC LIMIT %s",
                (cutoff, _RECENT_LIMIT),
            )
            recent = [
                {
                    "ts": r[0],
                    "turn_uid": _to_bigint(r[1]),
                    "type": str(r[2]),
                    "db": str(r[3] or ""),
                    "source": str(r[4]),
                    "step": _to_int(r[5]),
                    "sql": str(r[6] or ""),
                    "error": str(r[7] or ""),
                }
                for r in await cur.fetchall()
            ]
    return {
        "total": total,
        "by_type": by_type,
        "by_db": by_db,
        "by_model": by_model,
        "recent": recent,
    }


def build_error_report(data: dict, days: int) -> str:
    """Собирает текст отчёта ``/errors`` из агрегатов fetch_error_report.

    Args:
        data: словарь из ``fetch_error_report``.
        days: глубина периода в днях (для заголовка).

    Returns:
        Текст отчёта: всего и разрез по типам, разрез по БД и моделям,
        последние события с ``turn_uid`` для сверки с ходами телеметрии.
    """
    lines = [f"Ошибки SQL за период {days} дн.:"]
    total = int(data.get("total") or 0)
    counts = {item["type"]: item["count"] for item in data.get("by_type", [])}
    breakdown = ", ".join(
        f"{_TYPE_LABELS.get(t, t)}: {counts.get(t, 0)}"
        for t in (ERROR_TYPE_TIMEOUT, ERROR_TYPE_DB, ERROR_TYPE_OTHER)
    )
    lines.append(f"Всего: {total} ({breakdown})")
    if total == 0:
        lines.append("Падений SQL за период нет.")
        return "\n".join(lines)
    by_db = data.get("by_db") or []
    if by_db:
        lines.append(
            "По БД: " + ", ".join(
                f"{item['db'] or '(без БД)'} — {item['count']}"
                for item in by_db
            ),
        )
    by_model = data.get("by_model") or []
    if by_model:
        lines.append(
            "По моделям: " + ", ".join(
                f"{item['model'] or '(без модели)'} — {item['count']}"
                for item in by_model
            ),
        )
    lines.append("Последние события:")
    for item in data.get("recent") or []:
        ts = item.get("ts")
        ts_text = (
            ts.strftime("%Y-%m-%d %H:%M") if hasattr(ts, "strftime")
            else str(ts or "-")
        )
        turn_uid = item.get("turn_uid") or 0
        sql_preview = str(item.get("sql") or "")[:80].replace("\n", " ")
        error_preview = str(item.get("error") or "")[:80].replace("\n", " ")
        lines.append(
            f"- {ts_text} {_TYPE_LABELS.get(item.get('type'), item.get('type'))}"
            f" db={item.get('db') or '-'} source={item.get('source')}"
            f" step={item.get('step')} turn_uid={turn_uid}",
        )
        lines.append(f"  SQL: {sql_preview}")
        lines.append(f"  ошибка: {error_preview}")
    return "\n".join(lines)