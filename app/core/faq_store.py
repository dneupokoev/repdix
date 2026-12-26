# app/core/faq_store.py
dv_file_version = '261226.01'
"""Курируемые FAQ-примеры «вопрос → проверенный SQL» в MySQL (схема ``db_repdix``).

Админ approves примеры из отчёта ``/faq`` (команды ``/faq approve <N>``,
``/faq list``, ``/faq drop <N>``). Хранение — таблица ``faq_examples``
в той же БД db_repdix, что и телеметрия ходов; пул подключений —
``TelemetryStore.pool``, схема (``CREATE TABLE IF NOT EXISTS``) создаётся
при ``TelemetryStore.start()``.

Почему не Redis: курируемые данные не должны гибнуть при политике
вытеснения памяти (``maxmemory-policy``); Redis остаётся только для
эфемерных кэшей с TTL (история/память сессий). Разовый перенос старых
ключей ``repdix:faq`` выполнялся скриптом ``migrate_faq_to_mysql.py``;
он отработал и удалён из репозитория.

Запись (dict, возвращаемый ``load_faq_entries``):
    {"uid": int, "question": ..., "sql": ..., "created_at": ISO,
     "approved_by": user_id, "source_ts": ISO}

Первичный ключ таблицы — ``uid`` (18-значный bigint из
app/core/uid_gen.py); суррогатный ``id AUTO_INCREMENT`` не используется —
``uid`` записей проставляет ``save_faq_entries`` при сохранении.

Отказоустойчивость (как у телеметрии): чтение при ошибке — пустой список
с WARNING; запись — одна транзакция (DELETE + INSERT), при ошибке —
rollback (таблица остаётся прежней) и False. При недоступной БД команды
``/faq`` сообщают об этом, бот продолжает работать.

Эти примеры используются при сборке промпта (инъекция «проверенные
запросы» для похожих вопросов, app/core/engine.py).

Матчинг — только лексический overlap с порогом
(fallback ``_MIN_SIMILARITY``; источник истины — ``FAQ`` в
app/core/settings.py)
(эмбеддинги не используются: на малой выборке overlap точнее и
интерпретируемее). Ядро оценки общее у подбора для инжекта
(``find_similar_faq``) и наблюдаемости (``describe_faq_matches`` —
те же пары с overlap, порогом и нормализованными ключами вопроса/
кандидата через ``question_norm_key``); журналирование промахов/ложных
срабатываний (``faq_actions``) включится при появлении подтверждений
матчинга в UX (перечень точек — docstring app/core/faq_journal.py).
"""

import logging
from datetime import datetime

from app.core.faq_report import normalize_question, question_norm_key
from app.core.settings import get_settings
from app.core.uid_gen import uid_gen

logger = logging.getLogger(__name__)

# Размер колонки question VARCHAR(1024): строка сверх длины отклоняется
# строгим режимом MySQL — лучше обрезать хвост, чем потерять запись.
_QUESTION_LIMIT = 1024
# Размер колонки approved_by VARCHAR(64).
_APPROVED_BY_LIMIT = 64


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
    return text[:limit]


def _to_datetime(value: object) -> datetime | None:
    """Конвертирует ISO-метку времени в datetime для DATETIME(6)-колонки.

    Args:
        value: ISO-строка (``created_at``/``source_ts``), datetime или None.

    Returns:
        Наивный datetime (локальное время) или None для пустого/битого
        значения (NULL в колонке — пример всё равно валиден).
    """
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value
    try:
        result = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        logger.warning("faq: битая метка времени %r, сохраняю NULL", value)
        return None
    if result.tzinfo is not None:
        # Часовой пояс отбрасывается после перевода в локальное время:
        # DATETIME(6) в MySQL не хранит offset.
        result = result.astimezone().replace(tzinfo=None)
    return result


def _iso(value: object) -> str:
    """datetime/значение из БД → ISO-строка (контракт словаря записи)."""
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value or "")


async def load_faq_entries(pool) -> list[dict]:
    """Читает список FAQ-примеров из таблицы ``faq_examples``.

    Args:
        pool: пул aiomysql из ``TelemetryStore.pool`` (None — телеметрия
            выключена, примеров нет).

    Returns:
        Список записей (dict с ключами ``uid``, ``question``, ``sql``,
        ``created_at``, ``approved_by``, ``source_ts``), отсортированный
        по ``uid``. При ошибке БД — пустой список с WARNING (graceful
        degradation).
    """
    if pool is None:
        return []
    try:
        async with pool.acquire() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    "SELECT uid, question, sql_text, created_at,"
                    " approved_by, source_ts"
                    " FROM faq_examples ORDER BY uid",
                )
                rows = await cur.fetchall()
    except Exception as e:
        logger.warning("faq: не удалось прочитать faq_examples: %s", e)
        return []
    return [
        {
            "uid": row[0],
            "question": str(row[1] or ""),
            "sql": str(row[2] or ""),
            "created_at": _iso(row[3]),
            "approved_by": "" if row[4] is None else str(row[4]),
            "source_ts": _iso(row[5]),
        }
        for row in rows
    ]


async def save_faq_entries(pool, entries: list[dict]) -> bool:
    """Полностью заменяет содержимое ``faq_examples`` переданным списком.

    Замена выполняется одной транзакцией (DELETE + INSERT): при ошибке —
    rollback, таблица остаётся неизменной. Таблица курируемая и маленькая
    (десятки записей), полная перезапись дешёва и атомарна — та же
    семантика, что была у Redis-версии (полная замена ключа ``repdix:faq``).

    Args:
        pool: пул aiomysql (None — сохранение невозможно).
        entries: список записей (ключи ``question``, ``sql``,
            ``created_at``, ``approved_by``, ``source_ts``; ``uid``
            игнорируется — проставляется ``uid_gen`` при вставке).
            Пустая/битая ``created_at`` заменяется текущим временем
            (колонка NOT NULL). Пустая/битая ``source_ts`` → NULL.

    Returns:
        True — сохранено; False — пул не задан или ошибка БД (вызывающая
        сторона сообщает пользователю).
    """
    if pool is None:
        return False
    try:
        async with pool.acquire() as conn:
            async with conn.cursor() as cur:
                await conn.begin()
                try:
                    await cur.execute("DELETE FROM faq_examples")
                    if entries:
                        await cur.executemany(
                            "INSERT INTO faq_examples"
                            " (uid, question, sql_text, created_at,"
                            " approved_by, source_ts)"
                            " VALUES (%s, %s, %s, %s, %s, %s)",
                            [
                                (
                                    uid_gen.generate(_sync=True),
                                    _to_text(
                                        entry.get("question"),
                                        _QUESTION_LIMIT,
                                    ),
                                    str(entry.get("sql") or ""),
                                    # created_at NOT NULL: пустая/битая
                                    # метка → текущее время (не откат
                                    # всей транзакции записи).
                                    _to_datetime(entry.get("created_at"))
                                    or datetime.now(),
                                    _to_text(
                                        entry.get("approved_by"),
                                        _APPROVED_BY_LIMIT,
                                    ),
                                    _to_datetime(entry.get("source_ts")),
                                )
                                for entry in entries
                            ],
                        )
                    await conn.commit()
                except Exception:
                    await conn.rollback()
                    raise
    except Exception as e:
        logger.warning("faq: не удалось сохранить faq_examples: %s", e)
        return False
    return True


def make_faq_entry(question: str, sql: str, user_id: str,
                   source_ts: str = "") -> dict:
    """Формирует запись FAQ-примера с метаданными.

    Args:
        question: исходный (сырой) вопрос пользователя.
        sql: проверенный SQL из хода.
        user_id: кто утвердил (админ).
        source_ts: ISO-метка исходного хода (из телеметрии).

    Returns:
        Словарь-запись для списка FAQ-примеров (``uid`` проставит
        ``save_faq_entries`` через ``uid_gen`` при сохранении).
    """
    return {
        "question": str(question),
        "sql": str(sql),
        "created_at": datetime.now().isoformat(),
        "approved_by": str(user_id),
        "source_ts": str(source_ts or ""),
    }


# Порог похожести нормализованных вопросов (overlap coefficient):
# доля общих токенов от меньшего множества. 0.5 — «половина слов совпала»:
# «кто работал на прошлой неделе» ≈ «кто работал на прошлой месяце»,
# но «сколько строк в таблицах» ≠ «кто работал».
# Fallback; источник истины — app/core/settings.py, FAQ["min_similarity"].
_MIN_SIMILARITY = 0.5


def _token_set(text: str) -> set[str]:
    """Нормализованные токены вопроса (см. faq_report.normalize_question)."""
    return set(normalize_question(text).split())


def _scored_matches(question: str, entries: list[dict],
                    limit: int) -> list[tuple[float, dict]]:
    """Оценивает похожесть записей FAQ с вопросом — общее ядро подбора.

    Чистая функция: overlap coefficient нормализованных токенов
    (``_token_set``), отбор с порогом (settings.py FAQ["min_similarity"],
    fallback ``_MIN_SIMILARITY``), сортировка по
    убыванию оценки (при равенстве — порядок входа сохраняется), не более
    ``limit`` пар. Используется и подбором для инжекта
    (``find_similar_faq``), и наблюдаемостью (``describe_faq_matches``) —
    логика оценки в одном месте.

    Args:
        question: вопрос пользователя (сырой текст).
        entries: записи из ``faq_examples`` (см. load_faq_entries).
        limit: максимум пар в результате (<= 0 — пустой список).

    Returns:
        Пары (overlap, запись) по убыванию оценки; пустой список при
        пустом вопросе/лимите или когда ни одна запись не прошла порог.
    """
    threshold = get_settings().get_float("faq", "min_similarity", _MIN_SIMILARITY)
    question_tokens = _token_set(question)
    if not question_tokens or limit <= 0:
        return []
    scored: list[tuple[float, dict]] = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        entry_tokens = _token_set(str(entry.get("question") or ""))
        if not entry_tokens:
            continue
        score = (
            len(question_tokens & entry_tokens)
            / min(len(question_tokens), len(entry_tokens))
        )
        if score >= threshold:
            scored.append((score, entry))
    scored.sort(key=lambda pair: pair[0], reverse=True)
    return scored[:limit]


def find_similar_faq(question: str, entries: list[dict],
                     limit: int = 3) -> list[dict]:
    """Подбирает наиболее похожие FAQ-примеры к вопросу пользователя.

    Мера похожести — overlap coefficient нормализованных токенов:
    ``|A ∩ B| / min(|A|, |B|)`` (устойчив к разной длине вопросов).
    Отбираются записи с оценкой не ниже ``_MIN_SIMILARITY``, не более
    ``limit`` штук, по убыванию оценки (при равенстве — порядок входа).

    Args:
        question: вопрос пользователя (сырой текст).
        entries: записи из ``faq_examples`` (см. load_faq_entries).
        limit: максимум примеров для инъекции в промпт.

    Returns:
        Список записей-примеров (ссылки на элементы ``entries``).

    Note:
        Тот же подбор с метаданными матча (overlap, порог,
        нормализованные ключи вопроса/кандидата) —
        ``describe_faq_matches``; источник инжекта в промпт не меняется.
    """
    return [entry for _, entry in _scored_matches(question, entries, limit)]


def describe_faq_matches(question: str, entries: list[dict],
                         limit: int = 3) -> list[dict]:
    """Наблюдаемость матчинга: пары подбора с overlap и нормализованными ключами.

    Возвращает те же пары и в том же порядке, что и ``find_similar_faq``
    (порог ``_MIN_SIMILARITY`` не меняется), но каждый элемент — словарь
    с полным контекстом матча для журнала ``faq_actions``
    (``match_miss``/``match_false_positive``, app/core/faq_journal.py):

    - ``entry`` — запись FAQ-примера (ссылка на элемент ``entries``;
      ``question``/``uid`` кандидата);
    - ``overlap`` — overlap coefficient пары;
    - ``threshold`` — порог (settings.py FAQ["min_similarity"], fallback
      ``_MIN_SIMILARITY``), относительно которого интерпретируется overlap;
    - ``question_norm`` — нормализованный ключ входящего вопроса
      (``question_norm_key`` — существующая функция нормализации, без
      дублирования);
    - ``candidate_norm`` — нормализованный ключ вопроса кандидата.

    Точек вызова в текущем UX нет: подтверждений матчинга не существует,
    подбор используется только для инъекции примеров в промпт; функция
    готова к подключению разметки. Нюанс промаха: пары ниже порога в
    подбор не попадают — точке журналирования ``match_miss`` понадобится
    оценка произвольной пары (см. docstring app/core/faq_journal.py).

    Args:
        question: вопрос пользователя (сырой текст).
        entries: записи из ``faq_examples`` (см. load_faq_entries).
        limit: максимум пар в результате.

    Returns:
        Список словарей матча (пустой — как у ``find_similar_faq``).
    """
    question_norm = question_norm_key(question)
    threshold = get_settings().get_float("faq", "min_similarity", _MIN_SIMILARITY)
    return [
        {
            "entry": entry,
            "overlap": score,
            "threshold": threshold,
            "question_norm": question_norm,
            "candidate_norm": question_norm_key(
                str(entry.get("question") or "")
            ),
        }
        for score, entry in _scored_matches(question, entries, limit)
    ]
