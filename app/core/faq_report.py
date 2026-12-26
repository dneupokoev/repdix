# app/core/faq_report.py
dv_file_version = '261207.08'
"""Отчёт по частым вопросам из телеметрии (read-only, без LLM).

Источник — таблица ``turns`` в MySQL-телеметрии (схема ``db_repdix``,
app/core/telemetry.py). Вопросы нормализуются (нижний регистр, числа/даты
→ ``#``, пунктуация и лишние пробелы убираются) и группируются: так «кто
работал на прошлой неделе», «кто работал 1 декабря» и «кто работал
05.10.2026» попадают в одну группу. Для каждой группы считаются частота,
средние шаги/длительность/токены и дата последнего появления.

Команда ``/faq [дней]`` (только админ) печатает топ-N групп; чтение БД —
через пул телеметрии (``TelemetryStore.pool``): функция асинхронная,
вызывается из engine напрямую, блокировки event loop нет. Отчёт не трогает
целевые БД и audit.log.

Отчёт — также инструмент наблюдения (хватает ли точной нормализации):
счётчики журнала действий за период (таблица ``faq_actions``,
``fetch_action_counts`` — fail-soft: ошибка чтения становится отметкой
в отчёте, а не падением), распределение размеров групп
(одиночные/2/3+) и для каждой показанной группы полный список исходных
вопросов с идентификаторами хода (``turns.uid``; ``rank_groups``
собирает ``items`` группы — логика группировки не меняется). В
сообщении Telegram каждый вопрос обрезается визуально
(``_QUESTION_LIMIT``), а число строк списка на группу мягко ограничено
(``_ITEMS_LIMIT`` + отметка «…и ещё K») — защита от патологических
групп из тысяч одинаковых вопросов. Данные не теряются: полный список
остаётся в ``items`` группы, кап действует только на сформированное
сообщение; при превышении лимита сообщения адаптер разбивает
существующим ``_split_long_text``. Метрика «доля approve без ручной
правки представителя» явно помечается как недоступная: сигнал ручной
правки в текущем UX не собирается.

``rank_groups`` дополнительно используется командой ``/faq approve``:
по номеру группы из последнего отчёта берётся свежий вопрос и выполненные
в его ходах SQL (колонка ``sqls`` телеметрии) для сохранения FAQ-примера
в таблицу ``faq_examples`` (app/core/faq_store.py).

Правила нормализации версионируются (``NORMALIZATION_VERSION``): при записи
хода движок сохраняет рядом с вопросом стабильный ключ
``question_norm`` (sha256-хеш нормализованного текста) и версию
``question_norm_ver``, чтобы агрегация по ключу в SQL не требовала
пересчёта нормализации по всей истории. Читатели (``rank_groups``/
``build_report``) считают нормализацию на лету и ведут себя как раньше.
Старые строки ключа не имеют — их догоняет ручной батчевый скрипт
``backfill_question_norm.py`` (корень репозитория); автоматического
бэкфилла при старте нет.
"""

import hashlib
import json
import logging
import re
from datetime import datetime, timedelta

import aiomysql

logger = logging.getLogger(__name__)

# Сколько групп показывать в отчёте.
_TOP_N = 10
# Максимальная длина ключа группы в отчёте (символов).
_KEY_LIMIT = 90
# Визуальный кап текста вопроса в списке группы (символов): полный текст
# хранится в turns и в items группы (rank_groups) — данные не теряются.
_QUESTION_LIMIT = 60
# Мягкий кап числа строк вопросов группы в отчёте (только вывод): защита
# от патологических групп из тысяч одинаковых вопросов. Обоснование 15:
# (1) читаемость — ~18 строк на группу, отчёт топ-10 групп умещается
# примерно в 3-4 сообщения Telegram; (2) типичный размер группы — 1-5
# ходов, практически все реальные группы умещаются в кап целиком;
# (3) лимиты Telegram — сообщение ограничено 4096 символами, тысячи строк
# давали бы десятки частей _split_long_text и риск rate-limit. Данные не
# теряются: rank_groups собирает полный список items, кап применяется
# только при формировании сообщения в build_report; счётчики журнала
# (faq_actions) и распределение размеров групп считаются по полным данным.
_ITEMS_LIMIT = 15

# Порядок и русские подписи счётчиков журнала действий в отчёте (значения
# колонки faq_actions.action — константы ACTION_* в app/core/faq_journal.py;
# строковые литералы здесь, чтобы не создавать цикл импортов: faq_journal
# использует question_norm_key этого модуля).
_JOURNAL_ORDER = (
    ("approve", "одобрений"),
    ("merge", "объединений"),
    ("split", "разъединений"),
    ("match_miss", "промахов матчинга"),
    ("match_false_positive", "ложных срабатываний"),
)

# Последовательность цифр (возможно с разделителями .,: ) → «#»: вопросы,
# отличающиеся только числами/датами («топ 5»/«топ 10», «в 2025»/«в 2026»),
# попадают в одну группу.
_NUMBER_RE = re.compile(r"\d+(?:[.,:]\d+)*")
# Всё, кроме буквенно-цифровых символов (включая кириллицу), пробелов и «#».
_NON_WORD_RE = re.compile(r"[^\w\s#]+")
_SPACES_RE = re.compile(r"\s+")


def normalize_question(text: str) -> str:
    """Нормализует вопрос для группировки в отчёте.

    Args:
        text: исходный текст вопроса (может быть пустым).

    Returns:
        Нормализованный ключ: нижний регистр, числа → «#», пунктуация
        удалена, пробелы схлопнуты. Пустой вопрос → пустая строка.
    """
    lowered = (text or "").lower()
    lowered = _NUMBER_RE.sub("#", lowered)
    lowered = _NON_WORD_RE.sub(" ", lowered)
    return _SPACES_RE.sub(" ", lowered).strip()


# Версия правил нормализации (normalize_question). Поднимается при любом
# изменении поведения функции: старые ключи/хеши в turns.question_norm
# становятся некорректными для текущих правил, история догоняется ручным
# батчевым скриптом backfill_question_norm.py (корень репозитория).
NORMALIZATION_VERSION = 1


def question_norm_key(text: str | None) -> str | None:
    """Стабильный хеш нормализованного вопроса (ключ turns.question_norm).

    sha256-хеш результата ``normalize_question``: фиксированная длина
    (64 hex-символа), стабилен между запусками и версиями Python;
    агрегация ``GROUP BY question_norm`` в SQL не требует пересчёта
    нормализации по всей истории.

    Args:
        text: исходный текст вопроса (может быть None/пустым).

    Returns:
        hex-представление sha256-хеша нормализованного текста или None,
        если нормализованный вопрос пуст (ключ не сохраняется).
    """
    normalized = normalize_question(text or "")
    if not normalized:
        return None
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


async def fetch_question_rows(
    pool: aiomysql.Pool, days: int,
) -> tuple[list[dict], int]:
    """Асинхронно читает вопросы за период из MySQL-телеметрии.

    Команды (``/...``) и пустые вопросы в выборку не попадают; в ``total``
    входят все ходы периода (включая команды) — для контекста «сколько
    всего спрашивали».

    Args:
        pool: пул телеметрии (``TelemetryStore.pool``).
        days: глубина периода в днях (граница — ``now - days``, сравнение
            с колонкой ``ts`` типа DATETIME).

    Returns:
        Кортеж (rows, total): rows — словари с полями uid (идентификатор
        хода ``turns.uid``), question, steps_used, duration_sec,
        total_tokens, ts (ISO-строка), sqls (JSON-строка выполненных за
        ход SQL или None); total — число всех ходов за период.

    Raises:
        Exception: БД недоступна или схема не совпадает — вызывающая
        сторона трактует как «телеметрия недоступна».
    """
    cutoff = datetime.now() - timedelta(days=days)
    async with pool.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                "SELECT uid, question, steps_used, duration_sec,"
                " total_tokens, ts, sqls FROM turns"
                " WHERE ts >= %s AND question IS NOT NULL"
                " AND question != '' AND question NOT LIKE '/%%'",
                (cutoff,),
            )
            fetched = await cur.fetchall()
            await cur.execute(
                "SELECT COUNT(*) FROM turns WHERE ts >= %s", (cutoff,),
            )
            total = (await cur.fetchone())[0]
    return [
        {
            "uid": r[0],
            "question": r[1],
            "steps_used": r[2],
            "duration_sec": r[3],
            "total_tokens": r[4],
            # DATETIME → ISO-строка: контракт строк для rank_groups/
            # build_report не меняется (строковые сравнения и срез [:10]).
            "ts": r[5].isoformat() if isinstance(r[5], datetime) else r[5],
            "sqls": r[6],
        }
        for r in fetched
    ], total


async def fetch_action_counts(
    pool: aiomysql.Pool, days: int,
) -> dict[str, int] | None:
    """Асинхронно читает счётчики журнала действий /faq за период.

    Таблица ``faq_actions`` (запись — app/core/faq_journal.py)
    агрегируется по типам действий за тот же период, что и отчёт
    (граница — ``now - days``, сравнение с колонкой ``ts``).

    Fail-soft: любая ошибка (БД недоступна, таблицы нет) — WARNING и
    None: отчёт покажет «данные недоступны» и не будет сорван.

    Args:
        pool: пул телеметрии (``TelemetryStore.pool``).
        days: глубина периода в днях.

    Returns:
        Словарь {действие: число записей} (только типы, которые есть в
        периоде) или None, если журнал недоступен.
    """
    cutoff = datetime.now() - timedelta(days=days)
    try:
        async with pool.acquire() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    "SELECT action, COUNT(*) FROM faq_actions"
                    " WHERE ts >= %s GROUP BY action",
                    (cutoff,),
                )
                fetched = await cur.fetchall()
    except Exception as e:
        logger.warning("faq: не удалось прочитать журнал действий: %s", e)
        return None
    return {str(row[0]): int(row[1]) for row in fetched}


def parse_turn_sqls(raw: object) -> list[str]:
    """Разбирает колонку ``sqls`` телеметрии в список SQL хода.

    Колонка хранит JSON-список текстов (см. app/core/telemetry.py).
    Битый JSON, не-список или None — пустой список (fail-soft: вызывающая
    сторона трактует как «SQL в ходе не было»).

    Args:
        raw: значение колонки ``sqls`` (строка JSON или None).

    Returns:
        Список непустых строк-SQL в порядке выполнения.
    """
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return []
    if not isinstance(data, list):
        return []
    return [str(item) for item in data if item]


def rank_groups(rows: list[dict]) -> list[dict]:
    """Группирует вопросы по нормализованному ключу и сортирует по частоте.

    Чистая функция (без I/O). Используется и отчётом (``build_report``),
    и командой ``/faq approve``: номер группы в отчёте — это позиция в
    этом списке (1-based).

    Args:
        rows: строки из ``fetch_question_rows``.

    Returns:
        Список групп, отсортированный по убыванию (частота, свежесть).
        Каждая группа — словарь с полями: ``key`` (нормализованный ключ),
        ``count``, ``steps``, ``durations``, ``tokens``, ``last_ts``,
        ``question`` (самый свежий сырой вопрос группы — для approve) и
        ``items`` — полный список исходных вопросов группы (словари
        question/uid/ts, отсортированы от свежих к старым; для отчёта —
        наблюдение за качеством нормализации). Логика группировки
        (ключи, частоты, сортировка групп) не меняется.
    """
    groups: dict[str, dict] = {}
    for row in rows:
        key = normalize_question(str(row.get("question") or ""))
        if not key:
            continue
        group = groups.setdefault(key, {
            "count": 0, "steps": [], "durations": [], "tokens": [],
            "last_ts": "", "question": "", "items": [],
        })
        group["count"] += 1
        group["items"].append({
            "question": str(row.get("question") or ""),
            "uid": row.get("uid"),
            "ts": str(row.get("ts") or ""),
        })
        if row.get("steps_used") is not None:
            group["steps"].append(int(row["steps_used"]))
        if row.get("duration_sec") is not None:
            group["durations"].append(float(row["duration_sec"]))
        if row.get("total_tokens") is not None:
            group["tokens"].append(int(row["total_tokens"]))
        ts = str(row.get("ts") or "")
        if ts >= group["last_ts"]:
            group["last_ts"] = ts
            group["question"] = str(row.get("question") or "")
    ranked = sorted(
        ({"key": key, **group} for key, group in groups.items()),
        key=lambda g: (g["count"], g["last_ts"]),
        reverse=True,
    )
    # Внутри группы вопросы — от свежих к старым (согласовано с
    # семантикой last_ts; порядок строк драйвера не используется).
    for group in ranked:
        group["items"].sort(key=lambda item: item["ts"], reverse=True)
    return ranked


def _plural(count: int, one: str, few: str, many: str) -> str:
    """Русская форма существительного для числа (1 / 2-4 / 5+).

    Args:
        count: число, для которого подбирается форма.
        one: форма для 1 (например, «вопрос»).
        few: форма для 2-4 (например, «вопроса»).
        many: форма для 0 и 5+ (например, «вопросов»).

    Returns:
        подходящая форма существительного; числительное не включается.
    """
    tens = abs(count) % 100
    if 11 <= tens <= 14:
        return many
    last = tens % 10
    if last == 1:
        return one
    if last in (2, 3, 4):
        return few
    return many


def _questions_word(count: int) -> str:
    """«N вопросов» с правильной формой существительного."""
    return f"{count} {_plural(count, 'вопрос', 'вопроса', 'вопросов')}"


def _clip(text: str, limit: int) -> str:
    """Обрезает текст до ``limit`` символов (многоточие — если обрезали)."""
    return text[:limit] + ("…" if len(text) > limit else "")


def _journal_lines(action_counts: dict[str, int] | None) -> list[str]:
    """Секция журнала действий: счётчики + отметка о недоступной метрике.

    Args:
        action_counts: счётчики из ``fetch_action_counts`` (None —
            журнал недоступен: ошибка чтения/нет таблицы).

    Returns:
        Две строки отчёта: счётчики по типам действий (отсутствующие
        типы — нули) и явная отметка, что метрика «доля approve без
        ручной правки представителя» недоступна (сигнал не собирается).
    """
    note = (
        "Доля approve без ручной правки представителя: метрика "
        "недоступна — ручной правки представителя до approve в текущем "
        "UX нет, сигнал не собирается."
    )
    if action_counts is None:
        return ["Журнал действий: данные недоступны (faq_actions).", note]
    counters = " · ".join(
        f"{label}: {action_counts.get(key, 0)}"
        for key, label in _JOURNAL_ORDER
    )
    return [f"Журнал действий: {counters}", note]


def _distribution_line(ranked: list[dict]) -> str:
    """Распределение размеров групп по всем группам периода.

    Args:
        ranked: все группы из ``rank_groups`` (не только топ-N).

    Returns:
        Строка отчёта: одиночные / пары / 3+ (число групп и вопросов
        в каждой категории, с русской плюрализацией).
    """
    sizes = [group["count"] for group in ranked]
    singles = sum(1 for size in sizes if size == 1)
    pairs = sum(1 for size in sizes if size == 2)
    big = [size for size in sizes if size >= 3]
    return (
        "Размер групп: "
        f"одиночные — {singles} · "
        f"пары — {pairs} ({_questions_word(2 * pairs)}) · "
        f"3+ — {len(big)} ({_questions_word(sum(big))})"
    )


def build_report(
    rows: list[dict], days: int, total: int,
    action_counts: dict[str, int] | None = None,
) -> str:
    """Группирует вопросы и форматирует текстовый отчёт.

    Чистая функция (без I/O): группировка через ``rank_groups``
    (по нормализованному ключу, сортировка по частоте, при равенстве —
    по свежести), топ ``_TOP_N`. Отчёт — инструмент наблюдения: счётчики
    журнала действий за период (``action_counts`` — ``fetch_action_counts``;
    None → отметка «данные недоступны»), распределение размеров групп
    (одиночные/2/3+) и для каждой показанной группы список исходных
    вопросов с идентификаторами хода (``turns.uid``): каждый вопрос
    визуально обрезается до ``_QUESTION_LIMIT``, а число строк на группу
    мягко ограничено ``_ITEMS_LIMIT`` (с отметкой «…и ещё K») — данные
    не теряются, полный список остаётся в ``items`` группы. При
    превышении лимита сообщения Telegram адаптер разбивает на части
    существующим ``_split_long_text`` (отдельной команды «детали по
    запросу» нет — новую UX не вводим).

    Args:
        rows: строки из ``fetch_question_rows``.
        days: глубина периода в днях (для заголовка/сообщения «нет данных»).
        total: общее число ходов за период (для заголовка).
        action_counts: счётчики журнала действий /faq за период
            (``fetch_action_counts``); None — журнал недоступен.

    Returns:
        Текст отчёта (обычный текст, без HTML-разметки).
    """
    ranked = rank_groups(rows)

    if not ranked:
        return f"Нет вопросов за последние {days} дн. (ходов за период: {total})."

    lines = [
        f"📊 Частые вопросы за последние {days} дн. "
        f"(всего ходов: {total}, нормализация v{NORMALIZATION_VERSION}):",
        "",
        *_journal_lines(action_counts),
        _distribution_line(ranked),
        "",
    ]
    for position, group in enumerate(ranked[:_TOP_N], 1):
        stats = [f"{group['count']}×"]
        if group["steps"]:
            avg_steps = sum(group["steps"]) / len(group["steps"])
            stats.append(f"~{avg_steps:.1f} шаг.")
        if group["durations"]:
            avg_dur = sum(group["durations"]) / len(group["durations"])
            stats.append(f"{avg_dur:.1f} с")
        if group["tokens"]:
            avg_tokens = sum(group["tokens"]) / len(group["tokens"])
            stats.append(f"{avg_tokens:.0f} ток.")
        shown = group["key"][:_KEY_LIMIT] + (
            "…" if len(group["key"]) > _KEY_LIMIT else ""
        )
        lines.append(f"{position}. {shown}")
        lines.append(
            f"   {', '.join(stats)}; последний: {group['last_ts'][:10]}"
        )
        lines.append("   вопросы:")
        items = group["items"]
        for item in items[:_ITEMS_LIMIT]:
            uid = item["uid"] if item["uid"] is not None else "—"
            lines.append(
                f"   • {uid} "
                f"{_clip(str(item['question']), _QUESTION_LIMIT)}"
            )
        if len(items) > _ITEMS_LIMIT:
            lines.append(f"   …и ещё {len(items) - _ITEMS_LIMIT}")
    if len(ranked) > _TOP_N:
        lines.append("")
        lines.append(f"Показано {_TOP_N} из {len(ranked)} групп.")
    return "\n".join(lines)
