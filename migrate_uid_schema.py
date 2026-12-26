# migrate_uid_schema.py
dv_file_version = '261207.04'
"""Разовая миграция таблиц ``db_repdix`` со старой схемы (суррогатный
``id AUTO_INCREMENT`` + ``turns.turn_id VARCHAR(32)``) на uid-схему
(``uid BIGINT UNSIGNED`` — PRIMARY KEY, ``turn_feedback.turn_uid`` →
``turns.uid``; формат uid — ``app/core/uid_gen.py``).

Запуск из корня проекта с ОСТАНОВЛЕННЫМ приложением и настроенными
``DB_REPDIX_*`` (``pipenv`` загружает ``.env`` автоматически):

    pipenv run python migrate_uid_schema.py            # выполнить миграцию
    pipenv run python migrate_uid_schema.py --dry-run  # только отчёт, без изменений

Что делает скрипт:

1. определяет состояние схемы таблиц ``turns``, ``faq_examples``,
   ``turn_feedback`` по ``information_schema``: ``new`` (есть ``uid``),
   ``old`` (есть ``id``), ``missing``, ``broken``; если старых таблиц нет —
   выход с кодом 0 (идемпотентность);
2. для каждой старой таблицы создаёт копию ``<таблица>_new`` с новой DDL
   (источник DDL — ``app/core/telemetry.py``, единственная версия правды);
3. копирует строки, назначая каждой новый ``uid``: timestamp-часть — unix-время
   метки строки (в 1/100 с), инкрементная — счётчик в пределах метки (формула
   как в ``app/core/uid_gen.py``; «uid содержит дату» строки сохраняется).
   Для ``turns`` строится таблица соответствий старый ``turn_id`` → новый
   ``uid``; ``turn_feedback.turn_uid`` перевязывается по ней, осиротевшие
   оценки получают ``turn_uid = NULL`` (комментарии не теряются).
    Колонка ``turns.question_preview`` не переносится (из новой схемы
    удалена; полный текст вопроса — в ``question``); превью оценки
    ``turn_feedback.question_preview`` переносится как раньше;
    Колонки ``turns.platform``/``turns.bot_id`` у перенесённых строк
    остаются NULL (в старой схеме их не было); ``turns.question_norm``/
    ``turns.question_norm_ver`` — тоже NULL, их догоняет ручной
    ``backfill_question_norm.py``;
4. атомарно переименовывает таблицы одним ``RENAME TABLE``: старые →
   ``<таблица>_old`` (остаются как резервная копия), ``<таблица>_new`` →
   ``<таблица>``; после переименования проверяет состояние схемы.

Безопасность:

- данные не удаляются: исходные таблицы сохраняются как ``*_old`` до ручного
  удаления после проверки; при ошибке копирования промежуточные ``*_new``
  удаляются (в них нет уникальных данных), исходные таблицы не трогаются;
- если ``*_old`` уже существует, а основная таблица всё ещё на старой схеме —
  состояние после прерванного запуска не согласовано: скрипт требует ручного
  разбирательства (код 1), ничего не меняя;
- запускать с остановленным приложением: строки, записанные между копированием
  и RENAME, останутся в ``*_old`` (не теряются, но и не попадут в рабочую
  таблицу — их можно перенести вручную при необходимости).
"""

import argparse
import asyncio
import logging
import os
import sys
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
from typing import Any, NamedTuple

import aiomysql
from dotenv import load_dotenv

from app.core.telemetry import (
    _DEFAULT_DB_NAME,
    _DEFAULT_PORT,
    _SCHEMA_FAQ,
    _SCHEMA_FEEDBACK,
    _SCHEMA_TURNS,
)

logger = logging.getLogger(__name__)

# Сдвиг timestamp-части uid — должен совпадать с app/core/uid_gen.py.
_TS_SHIFT = 10 ** 6
_INCREMENT_MAX = _TS_SHIFT - 1
# Число строк в одном пакете INSERT (executemany).
_BATCH_SIZE = 500


class TableSpec(NamedTuple):
    """Описание мигрируемой таблицы: имена, DDL и маппинг колонок.

    Attributes:
        name: имя таблицы в БД (старой схемы).
        ddl: DDL новой схемы (константа из app/core/telemetry.py).
        select_columns: колонки, читаемые из старой таблицы (порядок фиксирован).
        insert_columns: колонки вставляемой строки (порядок фиксирован).
        ts_column: колонка-источник метки времени для вычисления uid.
        build_rows: сборка новых строк из прочитанных (dict → tuple).
    """

    name: str
    ddl: str
    select_columns: tuple[str, ...]
    insert_columns: tuple[str, ...]
    ts_column: str
    build_rows: Callable[
        [Sequence[Mapping[str, Any]], dict[str, int], dict[int, int]],
        list[tuple],
    ]


def _row_ts(row: Mapping[str, Any], column: str) -> datetime:
    """Метка времени строки; не-DATETIME (битая строка) → now() с WARNING.

    Args:
        row: строка старой таблицы (DictCursor).
        column: имя колонки метки времени.

    Returns:
        Наивный локальный datetime для вычисления timestamp-части uid.
    """
    ts = row.get(column)
    if not isinstance(ts, datetime):
        logger.warning(
            "Строка со значением %r в %s — uid получает текущую метку времени",
            ts, column,
        )
        return datetime.now()
    return ts


def _make_uid(ts: datetime, counters: dict[int, int]) -> int:
    """Формирует uid из метки времени строки: ``ts_cs * 10**6 + счётчик``.

    Формула совпадает с ``app/core/uid_gen.py``: timestamp-часть сохраняет
    дату строки, инкрементная различает строки в пределах одной 1/100 секунды
    (счётчик отдельный для каждой копируемой таблицы).

    Args:
        ts: метка времени строки (наивный локальный datetime).
        counters: счётчики по значениям ts_cs этой таблицы.

    Returns:
        Новый 18-значный uid.

    Raises:
        RuntimeError: строк с одной меткой времени больше 999999 —
            инкрементная часть переполнится (миграция прерывается).
    """
    ts_cs = int(ts.timestamp() * 100)
    increment = counters.get(ts_cs, 0)
    if increment > _INCREMENT_MAX:
        raise RuntimeError(
            f"Более {_INCREMENT_MAX} строк с одной меткой времени "
            f"({ts.isoformat()}) — переполнение инкремента uid",
        )
    counters[ts_cs] = increment + 1
    return ts_cs * _TS_SHIFT + increment


def _build_turns_rows(
    rows: Sequence[Mapping[str, Any]],
    mapping: dict[str, int],
    counters: dict[int, int],
) -> list[tuple]:
    """Собирает строки ``turns_new``: uid = uid хода; старый turn_id → mapping.

    Args:
        rows: строки старой таблицы ``turns`` (упорядочены по ts, id).
        mapping: выходной маппинг старый ``turn_id`` (str) → новый ``uid``.
        counters: счётчики инкремента uid по меткам времени.

    Returns:
        Кортежи строк в порядке колонок ``insert_columns``.
    """
    result: list[tuple] = []
    for row in rows:
        uid = _make_uid(_row_ts(row, "ts"), counters)
        old_turn_id = row.get("turn_id")
        if old_turn_id:
            mapping[str(old_turn_id)] = uid
        result.append((
            uid, row["ts"], row["user_id"], row["chat_id"], row["model"],
            row["question"], row["answer"],
            row["answer_status"], row["steps_used"], row["sql_count"],
            row["prompt_tokens"], row["completion_tokens"],
            row["total_tokens"], row["duration_sec"], row["sqls"],
        ))
    return result


def _build_faq_rows(
    rows: Sequence[Mapping[str, Any]],
    mapping: dict[str, int],
    counters: dict[int, int],
) -> list[tuple]:
    """Собирает строки ``faq_examples_new``: uid из метки утверждения.

    Ссылок на другие таблицы нет — ``mapping`` не используется.

    Args:
        rows: строки старой таблицы ``faq_examples`` (упорядочены по created_at).
        mapping: не используется (соглашение единого сигнатурного контракта).
        counters: счётчики инкремента uid по меткам времени.

    Returns:
        Кортежи строк в порядке колонок ``insert_columns``.
    """
    return [
        (
            _make_uid(_row_ts(row, "created_at"), counters),
            row["question"], row["sql_text"], row["created_at"],
            row["approved_by"], row["source_ts"],
        )
        for row in rows
    ]


def _build_feedback_rows(
    rows: Sequence[Mapping[str, Any]],
    mapping: dict[str, int],
    counters: dict[int, int],
) -> list[tuple]:
    """Собирает строки ``turn_feedback_new``: свой uid + turn_uid по маппингу.

    Осиротевшие оценки (старый ``turn_id`` не найден в ``turns``) получают
    ``turn_uid = NULL`` — комментарий пользователя сохраняется.

    Args:
        rows: строки старой таблицы ``turn_feedback`` (упорядочены по ts).
        mapping: маппинг старый ``turn_id`` (str) → новый ``turns.uid``.
        counters: счётчики инкремента uid по меткам времени.

    Returns:
        Кортежи строк в порядке колонок ``insert_columns``.
    """
    return [
        (
            _make_uid(_row_ts(row, "ts"), counters),
            row["ts"],
            mapping.get(str(row["turn_id"])) if row.get("turn_id") else None,
            row["user_id"], row["chat_id"], row["model"],
            row["question_preview"], row["rating"], row["comment"],
        )
        for row in rows
    ]


_TABLE_SPECS = (
    TableSpec(
        name="turns",
        ddl=_SCHEMA_TURNS,
        select_columns=(
            "turn_id", "ts", "user_id", "chat_id", "model",
            "question", "answer", "answer_status",
            "steps_used", "sql_count", "prompt_tokens", "completion_tokens",
            "total_tokens", "duration_sec", "sqls",
        ),
        insert_columns=(
            "uid", "ts", "user_id", "chat_id", "model",
            "question", "answer", "answer_status", "steps_used", "sql_count",
            "prompt_tokens", "completion_tokens", "total_tokens",
            "duration_sec", "sqls",
        ),
        ts_column="ts",
        build_rows=_build_turns_rows,
    ),
    TableSpec(
        name="faq_examples",
        ddl=_SCHEMA_FAQ,
        select_columns=(
            "question", "sql_text", "created_at", "approved_by", "source_ts",
        ),
        insert_columns=(
            "uid", "question", "sql_text", "created_at", "approved_by",
            "source_ts",
        ),
        ts_column="created_at",
        build_rows=_build_faq_rows,
    ),
    TableSpec(
        name="turn_feedback",
        ddl=_SCHEMA_FEEDBACK,
        select_columns=(
            "ts", "turn_id", "user_id", "chat_id", "model",
            "question_preview", "rating", "comment",
        ),
        insert_columns=(
            "uid", "ts", "turn_uid", "user_id", "chat_id", "model",
            "question_preview", "rating", "comment",
        ),
        ts_column="ts",
        build_rows=_build_feedback_rows,
    ),
)


async def _table_exists(cur: aiomysql.Cursor, name: str) -> bool:
    """Проверяет наличие таблицы в текущей схеме БД.

    Args:
        cur: активный курсор соединения.
        name: имя таблицы.

    Returns:
        True, если таблица существует.
    """
    await cur.execute(
        "SELECT COUNT(*) FROM information_schema.TABLES"
        " WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = %s",
        (name,),
    )
    row = await cur.fetchone()
    return bool(row and row[0])


async def _table_state(cur: aiomysql.Cursor, name: str) -> str:
    """Определяет версию схемы таблицы по ключевой колонке.

    Args:
        cur: активный курсор соединения.
        name: имя таблицы.

    Returns:
        ``new`` (есть ``uid``), ``old`` (есть ``id``), ``missing`` (нет
        таблицы) или ``broken`` (таблица есть, но ни ``uid``, ни ``id``).
    """
    if not await _table_exists(cur, name):
        return "missing"
    await cur.execute(
        "SELECT COLUMN_NAME FROM information_schema.COLUMNS"
        " WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = %s"
        " AND COLUMN_NAME IN ('uid', 'id')",
        (name,),
    )
    columns = {row[0] for row in await cur.fetchall()}
    if "uid" in columns:
        return "new"
    if "id" in columns:
        return "old"
    return "broken"


async def _count_rows(cur: aiomysql.Cursor, name: str) -> int:
    """Читает число строк таблицы (для отчёта --dry-run).

    Args:
        cur: активный курсор соединения.
        name: имя таблицы.

    Returns:
        Количество строк (0 при ошибке чтения — отчёт не критичен).
    """
    try:
        await cur.execute(f"SELECT COUNT(*) FROM `{name}`")
        row = await cur.fetchone()
        return int(row[0]) if row else 0
    except Exception as e:
        logger.warning("Не удалось посчитать строки %s: %s", name, e)
        return 0


def _ddl_for_new_table(spec: TableSpec) -> str:
    """Возвращает DDL ``<таблица>_new`` из DDL новой схемы telemetry.py.

    Args:
        spec: описание таблицы.

    Returns:
        Текст ``CREATE TABLE IF NOT EXISTS <таблица>_new (...)``.

    Raises:
        RuntimeError: формат DDL изменился — переименование в шаблоне
            невозможно (миграция прерывается, чтобы не создать чужую схему).
    """
    source = f"CREATE TABLE IF NOT EXISTS {spec.name} ("
    target = f"CREATE TABLE IF NOT EXISTS {spec.name}_new ("
    if spec.ddl.count(source) != 1:
        raise RuntimeError(
            f"Не удалось переименовать таблицу в DDL {spec.name} "
            "(формат DDL изменился)",
        )
    return spec.ddl.replace(source, target, 1)


async def _copy_table(
    conn: aiomysql.Connection,
    cur: aiomysql.Cursor,
    spec: TableSpec,
    turn_mapping: dict[str, int],
    created_new: list[str],
) -> tuple[int, int]:
    """Копирует таблицу в ``<таблица>_new`` (создание, чтение, вставка).

    Вставка выполняется одной транзакцией пакетами по ``_BATCH_SIZE`` строк;
    при ошибке транзакция откатывается, исключение пробрасывается (вызывающий
    код удалит промежуточную копию и прервёт миграцию).

    Args:
        conn: соединение MySQL (для транзакции и DictCursor).
        cur: курсор для DDL и INSERT.
        spec: описание таблицы.
        turn_mapping: маппинг старый ``turn_id`` → новый ``turns.uid``
            (пополняется при копировании ``turns``, читается при ``turn_feedback``).
        created_new: список созданных ``*_new`` для очистки при ошибке.

    Returns:
        Пара (число скопированных строк, число осиротевших оценок
        с ``turn_uid = NULL``; для таблиц без ``turn_uid`` — 0).
    """
    await cur.execute(_ddl_for_new_table(spec))
    created_new.append(f"{spec.name}_new")

    select_sql = (
        f"SELECT {', '.join(spec.select_columns)} FROM `{spec.name}`"
        f" ORDER BY `{spec.ts_column}`, `id`"
    )
    async with conn.cursor(aiomysql.DictCursor) as dict_cur:
        await dict_cur.execute(select_sql)
        rows = await dict_cur.fetchall()
    new_rows = spec.build_rows(rows, turn_mapping, {})

    placeholders = ", ".join(["%s"] * len(spec.insert_columns))
    insert_sql = (
        f"INSERT INTO `{spec.name}_new`"
        f" ({', '.join(spec.insert_columns)}) VALUES ({placeholders})"
    )
    await conn.begin()
    try:
        for start in range(0, len(new_rows), _BATCH_SIZE):
            await cur.executemany(
                insert_sql, new_rows[start:start + _BATCH_SIZE],
            )
        await conn.commit()
    except Exception:
        await conn.rollback()
        raise

    orphans = 0
    if "turn_uid" in spec.insert_columns:
        idx = spec.insert_columns.index("turn_uid")
        orphans = sum(1 for row in new_rows if row[idx] is None)
    return len(new_rows), orphans


async def _migrate(cur: aiomysql.Cursor, conn: aiomysql.Connection,
                   dry_run: bool) -> int:
    """Выполняет миграцию (или отчёт --dry-run); возвращает код возврата.

    Args:
        cur: курсор для DDL и служебных запросов.
        conn: соединение MySQL.
        dry_run: только отчёт — без изменений в БД.

    Returns:
        0 — успех или нечего мигрировать, 1 — ошибка/несогласованное состояние.
    """
    states = {
        spec.name: await _table_state(cur, spec.name)
        for spec in _TABLE_SPECS
    }
    for name, state in states.items():
        logger.info("Таблица %s: схема %s", name, state)
    if any(state == "broken" for state in states.values()):
        logger.error(
            "Есть таблица без ключевой колонки uid/id — требуется ручной "
            "осмотр схемы БД",
        )
        return 1

    old_specs = [s for s in _TABLE_SPECS if states[s.name] == "old"]
    if not old_specs:
        logger.info("Старых схем нет — миграция не требуется")
        return 0

    # Оценки перевязываются по маппингу turn_id → uid из копии turns: если
    # сам turns уже на новой схеме, источника соответствий больше нет.
    old_names = {s.name for s in old_specs}
    if "turn_feedback" in old_names and states.get("turns") != "old":
        logger.error(
            "turn_feedback на старой схеме, а turns — нет: источник "
            "перевязки turn_uid отсутствует — требуется ручное "
            "разбирательство",
        )
        return 1

    if dry_run:
        for spec in old_specs:
            count = await _count_rows(cur, spec.name)
            logger.info(
                "[dry-run] %s: строк %d — будет скопировано в %s_new "
                "и переименовано (старая → %s_old)",
                spec.name, count, spec.name, spec.name,
            )
        logger.info("[dry-run] Изменения не вносились")
        return 0

    # Предпроверка: *_old не должен существовать (иначе состояние после
    # прерванного запуска не согласовано), *_new — остатки прошлой попытки.
    for spec in old_specs:
        if await _table_exists(cur, f"{spec.name}_old"):
            logger.error(
                "%s_old уже существует, а %s всё ещё на старой схеме — "
                "несогласованное состояние, требуется ручной осмотр",
                spec.name, spec.name,
            )
            return 1
    for spec in old_specs:
        if await _table_exists(cur, f"{spec.name}_new"):
            logger.warning(
                "%s_new существует — удаление остаточной промежуточной копии",
                spec.name,
            )
            await cur.execute(f"DROP TABLE `{spec.name}_new`")

    created_new: list[str] = []
    turn_mapping: dict[str, int] = {}
    try:
        totals: list[tuple[str, int, int]] = []
        for spec in old_specs:
            count, orphans = await _copy_table(
                conn, cur, spec, turn_mapping, created_new,
            )
            totals.append((spec.name, count, orphans))
            logger.info(
                "%s: скопировано строк %d%s",
                spec.name, count,
                f", осиротевших оценок (turn_uid=NULL) — {orphans}"
                if orphans else "",
            )
        # Атомарное переименование всех таблиц одним оператором.
        rename_parts = [
            f"`{s.name}` TO `{s.name}_old`, `{s.name}_new` TO `{s.name}`"
            for s in old_specs
        ]
        await cur.execute("RENAME TABLE " + ", ".join(rename_parts))
        created_new.clear()
    except Exception as e:
        logger.error("Ошибка миграции: %s", e)
        for name in created_new:
            try:
                await cur.execute(f"DROP TABLE IF EXISTS `{name}`")
                logger.warning("Промежуточная копия %s удалена", name)
            except Exception as drop_error:
                logger.error("Не удалось удалить %s: %s", name, drop_error)
        return 1

    for spec in old_specs:
        state = await _table_state(cur, spec.name)
        if state != "new":
            logger.error(
                "Контроль после миграции: %s — схема %s (ожидалась new); "
                "исходные данные сохранены в %s_old",
                spec.name, state, spec.name,
            )
            return 1

    if turn_mapping:
        examples = ", ".join(
            f"{old} → {new}" for old, new in list(turn_mapping.items())[:3]
        )
        logger.info("Примеры перевязки turn_id → uid: %s", examples)
    logger.info(
        "Миграция завершена: %s. Старые таблицы сохранены как *_old — "
        "после проверки можно удалить их вручную; приложение можно запускать.",
        "; ".join(f"{name}: {count} строк" for name, count, _ in totals),
    )
    return 0


async def _run(dry_run: bool) -> int:
    """Подключается к MySQL и запускает миграцию; возвращает код возврата.

    Args:
        dry_run: только отчёт — без изменений в БД.

    Returns:
        Код возврата процесса (0 — успех, 1 — ошибка).
    """
    host = os.environ.get("DB_REPDIX_HOST", "").strip()
    user = os.environ.get("DB_REPDIX_USER", "").strip()
    if not host or not user:
        logger.error(
            "DB_REPDIX_HOST/DB_REPDIX_USER не настроены — миграция невозможна",
        )
        return 1
    db_name = os.environ.get("DB_REPDIX_NAME", "").strip() or _DEFAULT_DB_NAME
    try:
        conn = await aiomysql.connect(
            host=host,
            port=int(os.environ.get("DB_REPDIX_PORT", "").strip()
                     or _DEFAULT_PORT),
            user=user,
            password=os.environ.get("DB_REPDIX_PASSWORD", ""),
            db=db_name,
            charset="utf8mb4",
            autocommit=True,
        )
    except Exception as e:
        logger.error("Нет связи с MySQL %s:%s/%s: %s", host, _DEFAULT_PORT,
                     db_name, e)
        return 1
    try:
        async with conn.cursor() as cur:
            return await _migrate(cur, conn, dry_run)
    finally:
        conn.close()


def main() -> None:
    """Точка входа: разбирает аргументы, грузит .env и запускает миграцию."""
    parser = argparse.ArgumentParser(
        description=(
            "Миграция db_repdix на uid-схему (uid BIGINT PRIMARY KEY, "
            "turn_feedback.turn_uid → turns.uid)"
        ),
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="показать состояние схемы и числа строк без изменений в БД",
    )
    args = parser.parse_args()
    load_dotenv(override=False)
    logging.basicConfig(
        level=logging.INFO, format="%(levelname)s %(name)s: %(message)s",
    )
    try:
        rc = asyncio.run(_run(args.dry_run))
    except KeyboardInterrupt:
        logger.warning("Миграция прервана пользователем")
        rc = 1
    sys.exit(rc)


if __name__ == "__main__":
    main()