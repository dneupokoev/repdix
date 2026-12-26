# app/core/feedback_store.py
dv_file_version = '261225.01'
"""Оценки ответов бота (👍/👎) с комментариями в MySQL (схема ``db_repdix``).

Хранение — таблица ``turn_feedback`` (DDL — app/core/telemetry.py,
создаётся при ``TelemetryStore.start()``; пул — ``TelemetryStore.pool``).
Оценку ставит автор вопроса inline-кнопками под ответом бота
(``app/interfaces/telegram_adapter.py``), комментарий вводится FSM-сообщением
после оценки. Админ-отчёт — команда ``/feedback [дней]`` (app/core/engine.py).

Ключи таблицы — 18-значные uid (app/core/uid_gen.py): собственный ``uid``
каждой оценки и ссылка ``turn_uid`` на ``turns.uid`` (суррогатные
``id AUTO_INCREMENT``/``turn_id VARCHAR`` не используются).

Семантика записи:
- ``save_rating`` — upsert по ``(turn_uid, user_id)``: повторная оценка
  ПЕРЕЗАПИСЫВАЕТ ``rating`` (и обновляет ``ts``/дубль ``model``/превью),
  ``comment`` при этом сохраняется;
- ``save_comment`` — обновляет ``comment`` существующей оценки; если оценки
  ещё нет (rowcount = 0) — False (комментарий возможен только после оценки);
- ``model``/``question_preview`` дублируются в строку оценки («краткое
  саммари»): отчёт ``/feedback`` в разрезе моделей читает ОДНУ таблицу,
  без JOIN с ``turns``.

Отказоустойчивость (как у телеметрии/faq_store): запись — False при ошибке
БД (вызывающая сторона сообщает пользователю), чтение отчёта бросает
исключение (engine трактует как «телеметрия недоступна»). Битые user_id/
chat_id (нечисловые) — запись отклоняется с WARNING: колонки BIGINT NOT NULL.

``fetch_turn_meta`` читает метаданные хода из ``turns`` (владелец, модель,
превью) для подстановки в строку оценки и проверки «оценка только автору
вопроса»; хода в телеметрии нет (очередь ещё не слилась / телеметрия
перезапускалась) — None.
"""

import logging
from datetime import datetime, timedelta

from app.core.settings import APP_VERSION
from app.core.uid_gen import uid_gen

logger = logging.getLogger(__name__)

# Допустимые оценки (значения колонки rating VARCHAR(8)).
RATING_UP = "up"
RATING_DOWN = "down"
VALID_RATINGS = (RATING_UP, RATING_DOWN)

# Размеры колонок turn_feedback (обрезка — лучше потерять хвост, чем
# отклонение строки строгим режимом MySQL).
_MODEL_LIMIT = 128
_QUESTION_PREVIEW_LIMIT = 512
_COMMENT_LIMIT = 65_535

# Сколько последних плохих оценок показывает отчёт.
_RECENT_DOWN_LIMIT = 5
# Порог «модель с проблемой» в отчёте: доля плохих оценок, % (при Samples
# не ниже _MODEL_MIN_SAMPLE — на серии из одной оценки процент шумный).
_MODEL_BAD_PCT = 25
_MODEL_MIN_SAMPLE = 3

# Обрезка полей в отчёте (символов): превью вопроса и комментария.
_REPORT_PREVIEW_LIMIT = 90
_REPORT_COMMENT_LIMIT = 120


def _to_bigint(value: object) -> int | None:
    """Конвертирует user_id/chat_id (строку ядра) в int для BIGINT-колонки.

    Args:
        value: исходное значение ID (строка, число или None).

    Returns:
        Целое число или None, если значение отсутствует/нечисловое
        (запись отклоняется: колонки BIGINT NOT NULL).
    """
    if value is None:
        return None
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def _to_text(value: object, limit: int) -> str | None:
    """Приводит значение к строке и обрезает до размера колонки.

    Args:
        value: исходное значение (строка или None).
        limit: размер колонки в символах.

    Returns:
        Строка не длиннее ``limit`` или None.
    """
    if value is None:
        return None
    text = str(value)
    return text[:limit] if len(text) > limit else text


def _iso_day_time(value: object) -> str:
    """datetime из БД → «дд.мм.гггг чч:мм» для отчёта (прочее — как есть)."""
    if isinstance(value, datetime):
        return value.strftime("%d.%m.%Y %H:%M")
    return str(value or "")


async def fetch_turn_meta(pool, turn_uid: int) -> dict | None:
    """Читает метаданные хода из ``turns`` по ``turn_uid``.

    Источник для дублей ``model``/``question_preview`` в строке оценки и
    для проверки владельца хода («оценка только автору вопроса»); вопрос
    берётся из ``turns.question`` и обрезается до 500 символов
    (исторический размер превью, колонка ``turn_feedback`` — 512).

    Args:
        pool: пул aiomysql из ``TelemetryStore.pool`` (None — хода нет).
        turn_uid: uid хода (18-значный bigint из uid_gen; это PRIMARY KEY
            таблицы ``turns``).

    Returns:
        Словарь ``{"user_id": str, "model": str | None,
        "question_preview": str | None}`` или None — хода в телеметрии нет
        (очередь ещё не слилась, телеметрия выключена/перезапускалась).

    Raises:
        Exception: БД недоступна — вызывающая сторона решает, что делать
        (оценку без метаданных сохранить всё равно можно).
    """
    if pool is None or not turn_uid:
        return None
    async with pool.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                "SELECT user_id, model,"
                " LEFT(question, 500) AS question_preview FROM turns"
                " WHERE uid = %s LIMIT 1",
                (int(turn_uid),),
            )
            row = await cur.fetchone()
    if row is None:
        return None
    return {
        "user_id": "" if row[0] is None else str(row[0]),
        "model": row[1],
        "question_preview": row[2],
    }


async def save_rating(pool, *, turn_uid: int, user_id: str, chat_id: str,
                      model: str | None, question_preview: str | None,
                      rating: str, app_version: object = APP_VERSION) -> bool:
    """Сохраняет (или перезаписывает) оценку хода пользователя.

    Upsert по уникальному ключу ``(turn_uid, user_id)``: повторное нажатие
    кнопки обновляет ``rating``/``ts``/дубль метаданных; ``comment`` НЕ
    трогается (комментарий переживает смену оценки). Собственный ``uid``
    строки оценки генерируется ``uid_gen`` (PRIMARY KEY таблицы).

    Args:
        pool: пул aiomysql (None — сохранение невозможно).
        turn_uid: uid оцениваемого хода (18-значный bigint из uid_gen;
            0/отсутствует — оценка не сохраняется: связь с ходом обязательна).
        user_id: ID автора оценки (строка ядра; нечисловой → False).
        chat_id: ID чата (строка ядра; нечисловой → False).
        model: модель хода (дубль из turns; None — телеметрия отстала).
        question_preview: превью вопроса (обрезок ``turns.question`` до
            500 символов; может быть None).
        rating: ``up`` или ``down`` (иное значение → False).
        app_version: версия приложения на момент оценки (по умолчанию
            единая ``APP_VERSION`` из app/core/settings.py).

    Returns:
        True — сохранено; False — пул не задан, невалидный вход или ошибка
        БД (вызывающая сторона сообщает пользователю).
    """
    if pool is None:
        return False
    if rating not in VALID_RATINGS:
        logger.warning("feedback: некорректная оценка %r — запись отклонена",
                       rating)
        return False
    if not turn_uid:
        logger.warning(
            "feedback: отсутствует turn_uid — оценка не записана "
            "(user_id=%r, chat_id=%r)", user_id, chat_id,
        )
        return False
    db_user_id = _to_bigint(user_id)
    db_chat_id = _to_bigint(chat_id)
    if db_user_id is None or db_chat_id is None:
        logger.warning(
            "feedback: нечисловой user_id/chat_id — оценка не записана "
            "(turn_uid=%s, user_id=%r, chat_id=%r)",
            turn_uid, user_id, chat_id,
        )
        return False
    try:
        async with pool.acquire() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    "INSERT INTO turn_feedback"
                    " (uid, ts, turn_uid, user_id, chat_id, model,"
                    " question_preview, rating, app_version)"
                    " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)"
                    " ON DUPLICATE KEY UPDATE"
                    " ts = VALUES(ts), model = VALUES(model),"
                    " question_preview = VALUES(question_preview),"
                    " rating = VALUES(rating),"
                    " app_version = VALUES(app_version)",
                    (
                        uid_gen.generate(_sync=True),
                        datetime.now(),
                        int(turn_uid),
                        db_user_id,
                        db_chat_id,
                        _to_text(model, _MODEL_LIMIT),
                        _to_text(question_preview, _QUESTION_PREVIEW_LIMIT),
                        rating,
                        _to_text(app_version, 32),
                    ),
                )
    except Exception as e:
        logger.warning(
            "feedback: не удалось сохранить оценку (turn_uid=%s): %s",
            turn_uid, e,
        )
        return False
    return True


async def save_comment(pool, turn_uid: int, user_id: str,
                       comment: str) -> bool:
    """Сохраняет комментарий к существующей оценке хода.

    Комментарий возможен только после оценки (кнопка «💬 Комментарий»
    появляется на клавиатуре после нажатия 👍/👎): оценки с парой
    ``(turn_uid, user_id)`` нет — False, таблица не меняется.

    Args:
        pool: пул aiomysql (None — сохранение невозможно).
        turn_uid: uid хода (18-значный bigint из uid_gen).
        user_id: ID автора оценки (строка ядра; нечисловой → False).
        comment: текст комментария (обрезается до _COMMENT_LIMIT).

    Returns:
        True — комментарий сохранён; False — пул не задан, нет оценки или
        ошибка БД.
    """
    if pool is None:
        return False
    db_user_id = _to_bigint(user_id)
    if db_user_id is None:
        logger.warning(
            "feedback: нечисловой user_id — комментарий не сохранён"
            " (turn_uid=%s, user_id=%r)", turn_uid, user_id,
        )
        return False
    try:
        async with pool.acquire() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    "UPDATE turn_feedback SET comment = %s"
                    " WHERE turn_uid = %s AND user_id = %s",
                    (
                        _to_text(comment, _COMMENT_LIMIT),
                        int(turn_uid) if turn_uid else None,
                        db_user_id,
                    ),
                )
                return cur.rowcount > 0
    except Exception as e:
        logger.warning(
            "feedback: не удалось сохранить комментарий (turn_uid=%s): %s",
            turn_uid, e,
        )
        return False


async def fetch_feedback_report(pool, days: int) -> dict:
    """Читает агрегаты оценок за период для отчёта ``/feedback``.

    Три запроса к ``turn_feedback`` (таблица мелкая — оценок мало,
    предагрегации не нужны): счётчики по ``rating``, разрез по ``model``
    и последние плохие оценки с комментариями.

    Args:
        pool: пул телеметрии (``TelemetryStore.pool``).
        days: глубина периода в днях (граница — ``now - days``).

    Returns:
        Словарь ``{"total": int, "up": int, "down": int,
        "by_model": [{"model", "total", "up", "down"}, ...] (сортировка —
        по убыванию доли плохих, затем по числу оценок),
        "recent_down": [{"ts", "turn_uid", "model", "question_preview",
        "comment"}, ...] (сначала свежие, не более _RECENT_DOWN_LIMIT;
        ``turn_uid`` — int или None, если исходный ход утерян при
        миграции)}``.

    Raises:
        Exception: БД недоступна или схема не совпадает — вызывающая
        сторона трактует как «телеметрия недоступна».
    """
    cutoff = datetime.now() - timedelta(days=days)
    async with pool.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                "SELECT rating, COUNT(*) FROM turn_feedback"
                " WHERE ts >= %s GROUP BY rating",
                (cutoff,),
            )
            counts = {str(r[0]): int(r[1]) for r in await cur.fetchall()}
            await cur.execute(
                "SELECT IFNULL(model, ''), COUNT(*),"
                " SUM(rating = 'up'), SUM(rating = 'down')"
                " FROM turn_feedback WHERE ts >= %s GROUP BY model",
                (cutoff,),
            )
            by_model = [
                {
                    "model": str(r[0] or ""),
                    "total": int(r[1]),
                    "up": int(r[2] or 0),
                    "down": int(r[3] or 0),
                }
                for r in await cur.fetchall()
            ]
            await cur.execute(
                "SELECT ts, turn_uid, model, question_preview, comment"
                " FROM turn_feedback WHERE ts >= %s AND rating = 'down'"
                " ORDER BY ts DESC LIMIT %s",
                (cutoff, _RECENT_DOWN_LIMIT),
            )
            recent_down = [
                {
                    "ts": r[0],
                    "turn_uid": int(r[1]) if r[1] is not None else None,
                    "model": str(r[2] or ""),
                    "question_preview": str(r[3] or ""),
                    "comment": str(r[4] or ""),
                }
                for r in await cur.fetchall()
            ]
    by_model.sort(
        key=lambda m: (
            m["down"] / m["total"] if m["total"] else 0.0,
            m["total"],
        ),
        reverse=True,
    )
    return {
        "total": sum(counts.values()),
        "up": counts.get(RATING_UP, 0),
        "down": counts.get(RATING_DOWN, 0),
        "by_model": by_model,
        "recent_down": recent_down,
    }


def _plural(count: int, forms: tuple[str, str, str]) -> str:
    """Русская форма существительного: 1 оценка / 2 оценки / 5 оценок."""
    n = abs(count) % 100
    if 11 <= n <= 14:
        return forms[2]
    remainder = n % 10
    if remainder == 1:
        return forms[0]
    if 2 <= remainder <= 4:
        return forms[1]
    return forms[2]


def build_feedback_report(data: dict, days: int) -> str:
    """Форматирует текстовый отчёт ``/feedback`` из агрегатов БД.

    Чистая функция (без I/O): результат ``fetch_feedback_report`` → текст
    (обычный текст, без HTML-разметки — как отчёт ``/faq``). Модели с долей
    плохих оценок не ниже ``_MODEL_BAD_PCT``% при выборке не ниже
    ``_MODEL_MIN_SAMPLE`` помечаются «⚠» — быстрый сигнал «какие модели
    плохие».

    Args:
        data: агрегаты из ``fetch_feedback_report``.
        days: глубина периода в днях (для заголовка).

    Returns:
        Текст отчёта; при отсутствии оценок — одно сообщение.
    """
    total = int(data.get("total") or 0)
    if not total:
        return f"Оценок за последние {days} дн. нет."
    up = int(data.get("up") or 0)
    down = int(data.get("down") or 0)
    bad_pct = round(down * 100 / total)
    lines = [
        f"👍👎 Оценки ответов за последние {days} дн.",
        f"Всего оценок: {total} | 👍 {up} | 👎 {down} ({bad_pct}% плохих)",
        "",
    ]
    by_model = data.get("by_model") or []
    if by_model:
        lines.append("По моделям (убывание доли плохих):")
        for item in by_model:
            model_total = int(item.get("total") or 0)
            model_down = int(item.get("down") or 0)
            model_pct = round(model_down * 100 / model_total) if model_total else 0
            name = str(item.get("model") or "—")
            flag = " ⚠" if (model_total >= _MODEL_MIN_SAMPLE
                            and model_pct >= _MODEL_BAD_PCT) else ""
            lines.append(
                f"  {name}: {model_total} "
                f"{_plural(model_total, ('оценка', 'оценки', 'оценок'))},"
                f" 👎 {model_down} ({model_pct}%){flag}"
            )
        lines.append("")
    recent = data.get("recent_down") or []
    if recent:
        lines.append(f"Последние плохие оценки ({len(recent)}):")
        for position, item in enumerate(recent, 1):
            when = _iso_day_time(item.get("ts"))
            model = str(item.get("model") or "—")
            preview = str(item.get("question_preview") or "")
            preview = preview[:_REPORT_PREVIEW_LIMIT] + (
                "…" if len(preview) > _REPORT_PREVIEW_LIMIT else ""
            )
            lines.append(f"  {position}. {when} | {model} | «{preview}»")
            comment = str(item.get("comment") or "").strip()
            if comment:
                comment = comment[:_REPORT_COMMENT_LIMIT] + (
                    "…" if len(comment) > _REPORT_COMMENT_LIMIT else ""
                )
                lines.append(f"     💬 {comment}")
    return "\n".join(lines)
