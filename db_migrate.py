# db_migrate.py
dv_file_version = '261226.02'
"""Мини-раннер версионированных миграций схемы БД телеметрии.

Схема БД телеметрии (``db_repdix`` / ``db_repdix_dev``) эволюционирует
двумя путями: НОВЫЕ таблицы создаёт приложение само (``CREATE TABLE IF
NOT EXISTS`` в ``TelemetryStore.start()``, ``app/core/telemetry.py``),
а ИЗМЕНЕНИЯ существующих таблиц (ALTER, новые колонки/индексы,
UPDATE-бэкфиллы) — нумерованными SQL-миграциями из каталога
``migrations/``, которые применяет этот скрипт по порядку.

Имена файлов Flyway-совместимые (``V<номер>__<описание>.sql``): при
желении перейти на настоящий Flyway CLI файлы переносятся без
переписывания. История применения — таблица ``schema_migrations``
(создаётся раннером; в baseline не входит): версия, описание,
SHA-256 файла на момент применения, метка времени и полный текст
применённой миграции (аудит «что именно выполнено на БД»).

Режимы запуска (из корня проекта; ``.env`` загружается автоматически,
настройки — те же ``DB_REPDIX_*``, что и у телеметрии):

    pipenv run python db_migrate.py                  # применить ожидающие
    pipenv run python db_migrate.py --status         # что применено/ожидает
    pipenv run python db_migrate.py --dry-run        # напечатать SQL-скрипт
                                                     # ожидающих миграций
                                                     # (ничего не исполняя)
    pipenv run python db_migrate.py --diff [PROD_DB] # сверка схем dev и
                                                     # прода (один сервер)
    pipenv run python db_migrate.py --generate       # сравнить схемы и
  [PROD_DB]                                          # записать черновик
                                                     # миграции (аддитивное)
    pipenv run python db_migrate.py --new "описание" # шаблон новой миграции
    pipenv run python db_migrate.py --mark-applied N # отметить применённой
                                                     # без выполнения SQL

Флаг ``--db NAME`` переопределяет целевую БД (по умолчанию —
``DB_REPDIX_NAME`` из окружения или ``db_repdix``). dev- и прод-БД
лежат на одном MySQL-сервере, поэтому применение на прод — обычный
запуск с dev-машины: ``pipenv run python db_migrate.py --db
db_repdix`` (нужны права DDL у пользователя ``DB_REPDIX_USER`` на
проду; иначе — запускать с хоста, у которого они есть).

Релизный цикл (вариант «явный ручной шаг», DDL на прод — только с
явного действия):

1. разработка: изменение схемы в ``db_repdix_dev`` + файл миграции
   ``migrations/VNNN__....sql`` (заготовка — ``--new``; либо черновик
   аддитивных изменений из сравнения схем — ``--generate``);
2. ``pipenv run python db_migrate.py`` — применить на dev, записать
   историю;
3. перед релизом: ``--status`` (что ждёт прод) и
   ``--dry-run --db db_repdix > release.sql`` — скрипт изменений на
   ревью; ``--diff`` — страховка от дрейфа схем;
4. релиз: ``pipenv run python db_migrate.py --db db_repdix`` (после
   ревью), затем обычный деплой (сборка образа из бандла
   ``for_docker/`` + ``docker compose up -d --build``).

Автогенерация (``--generate``): сравнивает списки таблиц dev (A) и
прода (B) из information_schema на одном сервере, а определения — из
``SHOW CREATE TABLE`` обеих схем — и пишет черновик
``migrations/VNNN__schema_sync.sql``. Генерируются только аддитивные
инструкции: новые таблицы (дословный DDL dev с ``IF NOT EXISTS``),
новые колонки общих таблиц (определение дословно из ``SHOW CREATE
TABLE`` dev) и новые индексы (``CREATE [UNIQUE] INDEX``). БД при этом
НЕ меняются; если DDL какой-то таблицы недоступен — генерация
прерывается с ошибкой (fail-closed, молчаливая деградация недопустима
— черновик был бы неполным). Не генерируется (попадает в список
«требует ручного внимания» в шапке файла): смена типов/nullability/
DEFAULT колонок, объекты только в B (дрейф), PRIMARY KEY, FOREIGN KEY,
перестроения и любой деструктив, UPDATE-бэкфиллы.
Черновик обязательно вычитать и дописать бэкфиллы; на dev (схема уже
актуальна) версию зафиксировать ``--mark-applied``, иначе следующий
прогон раннера на dev упадёт на дублях колонок.

Правила миграций:

- только изменения, работающие на уже существующей БД (``ALTER``,
  новые таблицы, ``UPDATE``-бэкфиллы в SQL). Деструктивные переезды
  (переименования, перестроения с сохранением данных — прецедент:
  отработавший разовый скрипт uid-миграции, удалён из репозитория) —
  отдельными ревью-скриптами, не миграциями;
- DDL в MySQL **не транзакционный**: при сбое посередине миграция НЕ
  отмечается применённой — исправь текст и запусти заново; внутри
  файла по возможности делай инструкции идемпотентными
  (``CREATE TABLE/INDEX IF NOT EXISTS``);
- файл после применения **не редактировать**: checksum фиксируется в
  ``schema_migrations``, расхождение — ошибка раннера (и наоборот:
  раннер отказывается применять миграции при расхождении);
- номера выдаются ``--new`` (max+1); порядок применения — строгий,
  out-of-order миграции — ошибка;
- fresh-БД, созданная приложением (``start()`` сразу даёт актуальную
  схему), раннером не прогоняется: V002+ упадёт на «колонка уже
  существует». Для такой БД используй ``--mark-applied`` по всем
  версиям либо не запускай раннер вовсе.

Бэкфиллы, которым нужен Python (например, sha256-нормализация
вопроса — ``backfill_question_norm.py``), в чистый SQL не
выражаются без расхождения с кодом: остаются отдельными разовыми
скриптами, а миграция-DDL ссылается на них комментарием.

Ограничения: откат миграций (down) не поддерживается (forward-only,
как у Flyway Community); ``DELIMITER``-блоки (процедуры/триггеры)
сплиттером не поддерживаются — в миграциях не используются.
"""

import argparse
import asyncio
import hashlib
import logging
import os
import re
import sys
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import aiomysql
from dotenv import load_dotenv

logger = logging.getLogger(__name__)

# Каталог миграций: рядом со скриптом (корень проекта).
_MIGRATIONS_DIR = Path(__file__).resolve().parent / "migrations"
# Имя файла миграции: V<номер>__<slug>.sql (Flyway-совместимо).
_MIGRATION_NAME_RE = re.compile(r"^V(\d+)__([A-Za-z0-9._-]+)\.sql$")
# Имя в backtick-идентификаторе строки SHOW CREATE TABLE (эскап ``→`»).
_CREATE_IDENT_RE = re.compile(r"^`((?:``|[^`])+)`")
# Определение индекса из SHOW CREATE TABLE: "`имя` (колонки) [USING ...]".
_INDEX_DEF_RE = re.compile(
    r"^(?P<name>`(?:``|[^`])+`)\s*\((?P<cols>.*)\)"
    r"(?:\s+(?P<opts>USING\s+(?:BTREE|HASH)))?$",
)
# Таблица журнала применённых миграций (создаётся раннером).
_HISTORY_TABLE = "schema_migrations"
# Код ошибки MySQL «таблица не существует» (журнал ещё не создан).
_TABLE_NOT_EXIST = 1146
# Значения по умолчанию (те же, что в app/core/telemetry.py).
_DEFAULT_PORT = 3306
_DEFAULT_DB_NAME = "db_repdix"

# DDL журнала применённых миграций: версия (строка числа — сортировка
# и сравнение выполняются в Python), описание, checksum файла на момент
# применения, метка времени и полный текст миграции (аудит).
_HISTORY_DDL = f"""
CREATE TABLE IF NOT EXISTS {_HISTORY_TABLE} (
    version VARCHAR(16) NOT NULL COMMENT 'Номер миграции (число из имени файла VNNN__*.sql)',
    description VARCHAR(255) NOT NULL COMMENT 'Описание миграции (slug из имени файла)',
    checksum CHAR(64) NOT NULL COMMENT 'SHA-256 содержимого файла миграции на момент применения; пустая строка — отмечено вручную (--mark-applied) без файла',
    applied_at DATETIME(6) NOT NULL COMMENT 'Метка времени применения (локальное время, микросекунды)',
    sql_text MEDIUMTEXT NOT NULL COMMENT 'Полный текст применённой миграции (аудит: что именно выполнено на БД)',
    PRIMARY KEY (version)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='Журнал применённых миграций схемы БД телеметрии (db_migrate.py); раннер применяет только отсутствующие версии по порядку'
"""

# Шаблон нового файла миграции (--new): правила в комментариях, чтобы
# они были перед глазами у того, кто пишет следующую миграцию.
_NEW_MIGRATION_TEMPLATE = """\
-- {number}__{slug}.sql
-- Миграция схемы БД телеметрии; применяется db_migrate.py по порядку номеров.
--
-- Правила (подробно — в docstring db_migrate.py):
--   * только изменения на уже существующей БД (ALTER, новые таблицы,
--     UPDATE-бэкфиллы); деструктивные переезды — отдельный скрипт
--     (прецедент: отработавший разовый скрипт uid-миграции);
--   * DDL в MySQL не транзакционный: при сбое миграция не отмечается
--     применённой — исправь текст и запусти db_migrate.py заново;
--   * по возможности идемпотентно (CREATE TABLE/INDEX IF NOT EXISTS);
--   * примени сначала на dev (DB_REPDIX_NAME из .env), затем на прод
--     (--db db_repdix) после ревью скрипта: --dry-run --db db_repdix;
--   * после применения файл НЕ редактировать (checksum в журнале).

-- Пример аддитивной миграции (раскомментируй/замени, закомментированное
-- ниже исполнять не нужно):
-- ALTER TABLE turns ADD COLUMN example_col VARCHAR(64) NULL COMMENT '...';
"""

# Транслитерация кириллицы для slug имени файла (имена — только латиница).
_TRANSLIT = {
    "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "yo",
    "ж": "zh", "з": "z", "и": "i", "й": "y", "к": "k", "л": "l", "м": "m",
    "н": "n", "о": "o", "п": "p", "р": "r", "с": "s", "т": "t", "у": "u",
    "ф": "f", "х": "kh", "ц": "ts", "ч": "ch", "ш": "sh", "щ": "shch",
    "ъ": "", "ы": "y", "ь": "", "э": "e", "ю": "yu", "я": "ya",
}


@dataclass(frozen=True)
class Migration:
    """Одна миграция: файл ``VNNN__slug.sql`` и его содержимое."""

    version: int
    stem: str
    path: Path
    description: str
    sql_text: str
    checksum: str


@dataclass(frozen=True)
class AppliedRecord:
    """Запись журнала ``schema_migrations`` о применённой миграции."""

    checksum: str
    applied_at: datetime | None


@dataclass(frozen=True)
class Plan:
    """Результат планирования: что применять и какие есть проблемы."""

    pending: list[Migration]
    errors: list[str]
    warnings: list[str]


@dataclass(frozen=True)
class SyncResult:
    """Результат сравнения схем для автогенерации миграции.

    Attributes:
        statements: аддитивные инструкции (без завершающих ``;``) в
            порядке применения: новые таблицы → новые колонки → индексы.
        manual: пункты, требующие ручного внимания (не генерируются).
        n_new_tables: число новых таблиц.
        n_new_columns: число новых колонок.
        n_new_indexes: число новых индексов.
    """

    statements: list[str]
    manual: list[str]
    n_new_tables: int = 0
    n_new_columns: int = 0
    n_new_indexes: int = 0


# ----------------------------------------------------------------------
# Разбор SQL и имён файлов
# ----------------------------------------------------------------------

def split_statements(sql: str) -> list[str]:
    """Режет SQL-текст на отдельные инструкции по ``;`` вне литералов.

    Понимает одинарные/двойные кавычки (с escape-последовательностями
    ``\\\\'`` и удвоенными кавычками ``''``), backtick-идентификаторы,
    комментарии ``--``/``#`` (до конца строки) и ``/* ... */``.
    Пустые инструкции и хвостовые комментарии отбрасываются;
    ``;`` в конце инструкции в результат не входит.

    Args:
        sql: полный текст миграции.

    Returns:
        Список инструкций без завершающих ``;`` (порядок сохранён).
    """
    statements: list[str] = []
    buf: list[str] = []
    i = 0
    n = len(sql)
    while i < n:
        ch = sql[i]
        if ch in ("'", '"', "`"):
            quote = ch
            buf.append(ch)
            i += 1
            while i < n:
                c = sql[i]
                if c == "\\" and quote != "`" and i + 1 < n:
                    buf.append(sql[i:i + 2])
                    i += 2
                    continue
                buf.append(c)
                i += 1
                if c == quote:
                    if i < n and sql[i] == quote:
                        buf.append(sql[i])
                        i += 1
                        continue
                    break
            continue
        if ch == "-" and sql.startswith("--", i) and (
                i + 2 >= n or sql[i + 2] in " \t\r\n"):
            while i < n and sql[i] not in "\r\n":
                i += 1
            continue
        if ch == "#":
            while i < n and sql[i] not in "\r\n":
                i += 1
            continue
        if sql.startswith("/*", i):
            end = sql.find("*/", i + 2)
            i = n if end == -1 else end + 2
            continue
        if ch == ";":
            stmt = "".join(buf).strip()
            if stmt:
                statements.append(stmt)
            buf = []
            i += 1
            continue
        buf.append(ch)
        i += 1
    tail = "".join(buf).strip()
    if tail:
        statements.append(tail)
    return statements


def slugify(description: str) -> str:
    """Транслитерирует описание миграции в slug для имени файла.

    Латиница/цифры сохраняются, кириллица транслитерируется, прочие
    символы (включая пробелы) — разделители ``_``; повторяющиеся
    разделители сворачиваются. Пустой результат — ``migration``.

    Args:
        description: описание из командной строки (любой язык).

    Returns:
        Slug не длиннее 64 символов (только ``[a-z0-9_]``).
    """
    text = description.strip().lower()
    out: list[str] = []
    for ch in text:
        if "a" <= ch <= "z" or "0" <= ch <= "9":
            out.append(ch)
        elif ch in _TRANSLIT:
            out.append(_TRANSLIT[ch])
        else:
            out.append("_")
    slug = re.sub(r"_+", "_", "".join(out)).strip("_")[:64].rstrip("_")
    return slug or "migration"


def load_migrations(migrations_dir: Path | None = None) -> list[Migration]:
    """Читает каталог миграций и возвращает их, отсортированных по номеру.

    Файлы, не соответствующие шаблону ``VNNN__slug.sql`` (README,
    черновики), игнорируются. Дубликаты номеров — ошибка.

    Args:
        migrations_dir: каталог миграций (по умолчанию ``migrations/``).

    Returns:
        Список ``Migration`` по возрастанию номера.

    Raises:
        ValueError: при дублях номеров миграций.
    """
    directory = migrations_dir or _MIGRATIONS_DIR
    if not directory.is_dir():
        return []
    items: list[Migration] = []
    for path in sorted(directory.iterdir()):
        match = _MIGRATION_NAME_RE.match(path.name)
        if match is None:
            continue
        version = int(match.group(1))
        slug = match.group(2)
        raw = path.read_bytes()
        items.append(Migration(
            version=version,
            stem=path.name[:-len(".sql")],
            path=path,
            description=slug.replace("_", " "),
            sql_text=raw.decode("utf-8"),
            checksum=hashlib.sha256(raw).hexdigest(),
        ))
    items.sort(key=lambda m: m.version)
    versions = [m.version for m in items]
    duplicates = {v for v in versions if versions.count(v) > 1}
    if duplicates:
        raise ValueError(
            "дубликаты номеров миграций в {}: {}".format(
                directory, sorted(f"V{v:03d}" for v in duplicates)),
        )
    return items


def create_new_migration(description: str,
                         migrations_dir: Path | None = None) -> Path:
    """Создаёт файл-заготовку новой миграции со следующим номером.

    Args:
        description: описание миграции (кириллица транслитерируется).
        migrations_dir: каталог миграций (по умолчанию ``migrations/``).

    Returns:
        Путь к созданному файлу ``VNNN__slug.sql``.

    Raises:
        FileExistsError: если файл с таким именем уже существует.
    """
    directory = migrations_dir or _MIGRATIONS_DIR
    directory.mkdir(parents=True, exist_ok=True)
    next_version = max((m.version for m in load_migrations(directory)),
                       default=0) + 1
    number = f"V{next_version:03d}"
    slug = slugify(description)
    path = directory / f"{number}__{slug}.sql"
    if path.exists():
        raise FileExistsError(f"файл миграции уже существует: {path}")
    path.write_text(
        _NEW_MIGRATION_TEMPLATE.format(number=number, slug=slug),
        encoding="utf-8",
    )
    return path


# ----------------------------------------------------------------------
# Планирование
# ----------------------------------------------------------------------

def build_plan(migrations: list[Migration],
               applied: dict[str, AppliedRecord]) -> Plan:
    """Сопоставляет файлы миграций с журналом применённых.

    Проверяет: checksum применённых миграций (файл не должен меняться
    после применения), порядок (out-of-order миграции — ошибка),
    наличие файлов для записей журнала (пропуск — предупреждение).

    Args:
        migrations: миграции из каталога (порядок не важен).
        applied: журнал ``schema_migrations`` (ключ — номер строкой).

    Returns:
        ``Plan``: ожидающие миграции, ошибки (блокируют применение)
        и предупреждения (не блокируют).
    """
    errors: list[str] = []
    warnings: list[str] = []
    applied_versions: set[int] = set()
    for key, record in applied.items():
        if not key.isdigit():
            warnings.append(f"журнал: некорректный номер миграции {key!r}")
            continue
        version = int(key)
        applied_versions.add(version)
        migration = next((m for m in migrations if m.version == version),
                         None)
        if migration is None:
            warnings.append(
                f"журнал: миграция V{version:03d} применена, но файл не "
                "найден (проверка checksum пропущена)",
            )
            continue
        if record.checksum and record.checksum != migration.checksum:
            errors.append(
                f"V{version:03d} ({migration.stem}): файл изменён после "
                f"применения (checksum в журнале {record.checksum[:12]}… "
                f"≠ {migration.checksum[:12]}…) — откати правку или используй "
                "новую миграцию",
            )
    max_applied = max(applied_versions, default=0)
    pending: list[Migration] = []
    for migration in migrations:
        if migration.version in applied_versions:
            continue
        if migration.version < max_applied:
            errors.append(
                f"V{migration.version:03d} ({migration.stem}): нарушен "
                f"порядок — уже применена более поздняя миграция "
                f"(V{max_applied:03d}); перенумеруй файл или используй "
                "--mark-applied",
            )
            continue
        pending.append(migration)
    return Plan(pending=pending, errors=errors, warnings=warnings)


# ----------------------------------------------------------------------
# Доступ к БД (журнал миграций)
# ----------------------------------------------------------------------

async def ensure_history_table(conn: aiomysql.Connection) -> None:
    """Создаёт таблицу журнала ``schema_migrations``, если её нет."""
    async with conn.cursor() as cur:
        await cur.execute(_HISTORY_DDL)


async def fetch_applied(conn: aiomysql.Connection) -> dict[str, AppliedRecord]:
    """Читает журнал применённых миграций.

    Отсутствующая таблица журнала (чистая БД, read-only режимы) —
    пустой результат, а не ошибка.

    Args:
        conn: соединение с целевой БД.

    Returns:
        Словарь «номер строкой → запись журнала».

    Raises:
        aiomysql.Error: при любой другой ошибке БД.
    """
    try:
        async with conn.cursor() as cur:
            await cur.execute(
                f"SELECT version, checksum, applied_at"
                f" FROM {_HISTORY_TABLE}",
            )
            rows = await cur.fetchall()
    except aiomysql.Error as exc:
        if exc.args and exc.args[0] == _TABLE_NOT_EXIST:
            return {}
        raise
    result: dict[str, AppliedRecord] = {}
    for row in rows:
        result[str(row[0])] = AppliedRecord(
            checksum=str(row[1] or ""), applied_at=row[2],
        )
    return result


async def _insert_history(conn: aiomysql.Connection, version: int,
                          description: str, checksum: str,
                          sql_text: str) -> None:
    """Пишет одну запись журнала применённых миграций."""
    async with conn.cursor() as cur:
        await cur.execute(
            f"INSERT INTO {_HISTORY_TABLE}"
            " (version, description, checksum, applied_at, sql_text)"
            " VALUES (%s, %s, %s, %s, %s)",
            (str(version), description, checksum, datetime.now(), sql_text),
        )


async def apply_migration(conn: aiomysql.Connection,
                          migration: Migration) -> int:
    """Выполняет все инструкции миграции по одной, в порядке файла.

    При сбое на любой инструкции исключение пробрасывается с
    указанием номера инструкции и её текста; запись в журнал
    при этом НЕ выполняется (вызывается отдельно после успеха).

    Args:
        conn: соединение с целевой БД.
        migration: миграция для применения.

    Returns:
        Число выполненных инструкций (0 — пустой файл).

    Raises:
        RuntimeError: при ошибке выполнения инструкции (с контекстом).
    """
    statements = split_statements(migration.sql_text)
    async with conn.cursor() as cur:
        for index, stmt in enumerate(statements, 1):
            try:
                await cur.execute(stmt)
            except aiomysql.Error as exc:
                raise RuntimeError(
                    f"{migration.stem}: сбой на инструкции {index}/"
                    f"{len(statements)}: {exc}\nSQL: {stmt}",
                ) from exc
            logger.debug("%s: инструкция %d/%d выполнена",
                         migration.stem, index, len(statements))
    return len(statements)


async def record_migration(conn: aiomysql.Connection,
                           migration: Migration) -> None:
    """Отмечает миграцию применённой в журнале ``schema_migrations``."""
    await _insert_history(
        conn, migration.version, migration.description,
        migration.checksum, migration.sql_text,
    )


# ----------------------------------------------------------------------
# Отчёты (тексты для stdout)
# ----------------------------------------------------------------------

def _format_checksum(record: AppliedRecord) -> str:
    if not record.checksum:
        return "checksum: — (mark-applied)"
    return f"checksum: {record.checksum[:12]}…"


def format_status(migrations: list[Migration],
                  applied: dict[str, AppliedRecord], plan: Plan,
                  db_label: str) -> str:
    """Собирает человекочитаемый отчёт ``--status``.

    Args:
        migrations: все миграции из каталога.
        applied: журнал применённых (номер строкой → запись).
        plan: результат планирования (pending/errors/warnings).
        db_label: описание целевой БД («имя (host:port)»).

    Returns:
        Многострочный отчёт для stdout.
    """
    lines = [f"Целевая БД: {db_label}"]
    if not applied:
        lines.append(
            f"Журнал {_HISTORY_TABLE} пуст (или отсутствует) — применённых "
            "миграций нет.",
        )
    else:
        lines.append(f"Применено миграций: {len(applied)}")
        for key in sorted(applied, key=lambda v: int(v) if v.isdigit() else 0):
            record = applied[key]
            stem = next(
                (m.stem for m in migrations if str(m.version) == key),
                f"V{int(key):03d}" if key.isdigit() else key,
            )
            applied_at = (record.applied_at.strftime("%Y-%m-%d %H:%M")
                          if record.applied_at else "—")
            lines.append(f"  {stem:<40} {applied_at}  "
                         f"{_format_checksum(record)}")
    lines.append(f"Ожидают применения: {len(plan.pending)}")
    for migration in plan.pending:
        lines.append(f"  {migration.stem}")
    for warning in plan.warnings:
        lines.append(f"ПРЕДУПРЕЖДЕНИЕ: {warning}")
    for error in plan.errors:
        lines.append(f"ОШИБКА: {error}")
    lines.append(
        f"Итого: {len(migrations)} миграций в каталоге, "
        f"{len(applied)} применено, {len(plan.pending)} ожидает.",
    )
    return "\n".join(lines)


def format_dry_run(plan: Plan, db_label: str) -> str:
    """Собирает SQL-скрипт ожидающих миграций для ревью (``--dry-run``).

    Args:
        plan: результат планирования (используются только pending).
        db_label: описание целевой БД.

    Returns:
        Скрипт для stdout (перенаправляется в файл ревью).
    """
    lines = [
        "-- Скрипт изменений схемы БД телеметрии",
        "-- Сгенерирован: db_migrate.py --dry-run "
        f"{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
        f"-- Целевая БД: {db_label}",
        f"-- Ожидают применения: {len(plan.pending)}",
        "--",
        "-- ВНИМАНИЕ:",
        "--   * DDL в MySQL не транзакционный: при сбое посередине миграция",
        "--     не отмечается применённой — исправь текст и запусти",
        "--     db_migrate.py заново;",
        "--   * выполняй на остановленном приложении (пул телеметрии держит",
        "--     открытыми соединения с меняемой схемой).",
    ]
    if not plan.pending:
        lines.append("--")
        lines.append("-- Ожидающих миграций нет — схема актуальна.")
    for migration in plan.pending:
        lines.append("")
        lines.append(f"-- ==== {migration.stem} ({migration.path}) ====")
        lines.append(migration.sql_text.rstrip())
    return "\n".join(lines)


def format_diff(tables: list, columns: list, indexes: list,
                schema_a: str, schema_b: str) -> str:
    """Собирает отчёт сверки схем двух БД одного сервера (``--diff``).

    Сравниваются наборы таблиц, колонок (имя + тип + nullability) и
    индексов; таблица журнала ``schema_migrations`` исключается
    (служебная, создаётся раннером). Направление нейтрально: расхождения
    показываются в обе стороны.

    Args:
        tables: строки ``(TABLE_SCHEMA, TABLE_NAME)``.
        columns: строки ``(TABLE_SCHEMA, TABLE_NAME, COLUMN_NAME,
            COLUMN_TYPE, IS_NULLABLE)``.
        indexes: строки ``(TABLE_SCHEMA, TABLE_NAME, INDEX_NAME,
            COLUMN_NAME)``.
        schema_a: имя первой схемы (dev).
        schema_b: имя второй схемы (прод).

    Returns:
        Многострочный отчёт для stdout.
    """
    def _tables(schema: str) -> set[str]:
        return {name for sch, name in tables
                if sch == schema and name != _HISTORY_TABLE}

    tables_a = _tables(schema_a)
    tables_b = _tables(schema_b)

    columns_a: dict[tuple[str, str], tuple[str, str]] = {}
    columns_b: dict[tuple[str, str], tuple[str, str]] = {}
    for sch, table, column, col_type, nullable in columns:
        if table == _HISTORY_TABLE:
            continue
        target = columns_a if sch == schema_a else columns_b
        target[(table, column)] = (str(col_type), str(nullable))

    indexes_a: set[tuple[str, str, str]] = set()
    indexes_b: set[tuple[str, str, str]] = set()
    for sch, table, index_name, column in indexes:
        if table == _HISTORY_TABLE:
            continue
        item = (table, index_name, column)
        (indexes_a if sch == schema_a else indexes_b).add(item)

    lines = [
        f"Сравнение схем (один сервер): A={schema_a}  B={schema_b}",
        f"(служебная таблица {_HISTORY_TABLE} исключена из сравнения)",
        "",
    ]
    found = 0
    only_a_tables = sorted(tables_a - tables_b)
    only_b_tables = sorted(tables_b - tables_a)
    if only_a_tables:
        found += len(only_a_tables)
        lines.append(f"Таблицы только в A ({schema_a}): {len(only_a_tables)}")
        lines.extend(f"  - {name}" for name in only_a_tables)
    if only_b_tables:
        found += len(only_b_tables)
        lines.append(f"Таблицы только в B ({schema_b}): {len(only_b_tables)}")
        lines.extend(f"  - {name}" for name in only_b_tables)

    common_tables = tables_a & tables_b
    col_only_a: list[str] = []
    col_only_b: list[str] = []
    col_diff: list[str] = []
    for key in sorted(set(columns_a) | set(columns_b)):
        if key[0] not in common_tables:
            continue  # таблица уже учтена в списке только-в-A/только-в-B
        in_a = key in columns_a
        in_b = key in columns_b
        label = f"{key[0]}.{key[1]}"
        if in_a and not in_b:
            col_only_a.append(label)
        elif in_b and not in_a:
            col_only_b.append(label)
        elif columns_a[key] != columns_b[key]:
            col_diff.append(
                f"{label}: A {columns_a[key][0]}/{columns_a[key][1]} "
                f"≠ B {columns_b[key][0]}/{columns_b[key][1]}",
            )
    for title, items in (
            (f"Колонки только в A ({schema_a}) — нужна миграция на B",
             col_only_a),
            (f"Колонки только в B ({schema_b}) — дрейф (лишние на B?)",
             col_only_b),
            ("Колонки с другими типом/nullability", col_diff)):
        if items:
            found += len(items)
            lines.append(f"{title}: {len(items)}")
            lines.extend(f"  - {item}" for item in items)

    idx_only_a = sorted(indexes_a - indexes_b)
    idx_only_b = sorted(indexes_b - indexes_a)
    for title, items in (
            (f"Индексы только в A ({schema_a})", idx_only_a),
            (f"Индексы только в B ({schema_b})", idx_only_b)):
        if items:
            found += len(items)
            lines.append(f"{title}: {len(items)}")
            lines.extend(
                (f"  - {table}.{index}.{column}"
                 for table, index, column in items),
            )
    lines.append("")
    if found == 0:
        lines.append("Расхождений нет — схемы совпадают.")
    else:
        lines.append(f"Итого расхождений: {found}")
    return "\n".join(lines)


async def fetch_schema_objects(conn: aiomysql.Connection, schema_a: str,
                               schema_b: str) -> tuple[list, list, list]:
    """Читает таблицы/колонки/индексы двух схем с одного соединения.

    Args:
        conn: соединение с сервером (любая валидная БД).
        schema_a: первая схема (dev).
        schema_b: вторая схема (прод).

    Returns:
        Кортеж ``(tables, columns, indexes)`` — списки строк
        information_schema (порядок колонок — как в запросах).
    """
    async with conn.cursor() as cur:
        await cur.execute(
            "SELECT TABLE_SCHEMA, TABLE_NAME FROM information_schema.TABLES"
            " WHERE TABLE_SCHEMA IN (%s, %s)",
            (schema_a, schema_b),
        )
        tables = list(await cur.fetchall())
        await cur.execute(
            "SELECT TABLE_SCHEMA, TABLE_NAME, COLUMN_NAME, COLUMN_TYPE,"
            " IS_NULLABLE FROM information_schema.COLUMNS"
            " WHERE TABLE_SCHEMA IN (%s, %s)"
            " ORDER BY TABLE_NAME, COLUMN_NAME",
            (schema_a, schema_b),
        )
        columns = list(await cur.fetchall())
        await cur.execute(
            "SELECT TABLE_SCHEMA, TABLE_NAME, INDEX_NAME, COLUMN_NAME"
            " FROM information_schema.STATISTICS"
            " WHERE TABLE_SCHEMA IN (%s, %s)"
            " ORDER BY TABLE_NAME, INDEX_NAME, SEQ_IN_INDEX",
            (schema_a, schema_b),
        )
        indexes = list(await cur.fetchall())
    return tables, columns, indexes


# ----------------------------------------------------------------------
# Автогенерация миграции (--generate)
# ----------------------------------------------------------------------

def _check_ident(name: str) -> None:
    """Проверяет имя БД/таблицы на допустимые символы (подстановка в SQL).

    Имена интерполируются в текст запроса ``SHOW CREATE TABLE``, поэтому
    допускаются только символы MySQL-идентификатора без кавычек.

    Args:
        name: имя схемы или таблицы.

    Raises:
        ValueError: если имя пустое или содержит символы вне
            ``[A-Za-z0-9_$]``.
    """
    if not re.fullmatch(r"[A-Za-z0-9_$]+", name):
        raise ValueError(f"недопустимый идентификатор: {name!r}")


def _parse_create_table(
        show_create: str,
) -> tuple[dict[str, str], dict[str, str], str | None]:
    """Разбирает вывод ``SHOW CREATE TABLE`` на колонки/индексы/PK.

    Тело ``CREATE TABLE`` разбирается построчно: каждая строка
    нормализуется (пробелы схлопываются, хвостовая запятая отбрасывается).
    Строки ``CONSTRAINT`` (FOREIGN KEY) и спец-индексы ``FULLTEXT`` /
    ``SPATIAL`` не извлекаются — в схеме телеметрии их нет, сравнение не
    выполняется.

    Args:
        show_create: полный вывод ``SHOW CREATE TABLE`` (включая строку
            ``) ENGINE=...``).

    Returns:
        Кортеж ``(columns, indexes, primary)``:

        - ``columns``: имя колонки → полное определение (дословная
          строка с именем, например ``"`col` int NOT NULL"``);
        - ``indexes``: имя индекса → ``(уникальный, определение)`` —
          дословная часть после ``KEY``/``UNIQUE KEY``, например
          ``"`idx_x` (`a`,`b`)"``;
        - ``primary``: дословная строка ``PRIMARY KEY (...)`` или
          ``None``.
    """
    columns: dict[str, str] = {}
    indexes: dict[str, tuple[bool, str]] = {}
    primary: str | None = None
    for raw_line in show_create.splitlines():
        line = " ".join(raw_line.split()).rstrip(",").strip()
        if line.startswith("`"):
            match = _CREATE_IDENT_RE.match(line)
            if match is not None:
                columns[match.group(1).replace("``", "`")] = line
        elif line.startswith("PRIMARY KEY"):
            primary = line
        elif line.startswith("UNIQUE KEY"):
            body = line[len("UNIQUE KEY"):].strip()
            name_match = _CREATE_IDENT_RE.match(body)
            if name_match is not None:
                indexes[name_match.group(1)] = (True, body)
        elif line.startswith(("KEY ", "INDEX ")):
            body = line.split(" ", 1)[1].strip()
            name_match = _CREATE_IDENT_RE.match(body)
            if name_match is not None:
                indexes[name_match.group(1)] = (False, body)
    return columns, indexes, primary


def build_sync_plan(tables_a: set[str], tables_b: set[str],
                    creates_a: dict[str, str],
                    creates_b: dict[str, str]) -> SyncResult:
    """Сравнивает схемы и строит список аддитивных инструкций.

    Чистая функция (без обращения к БД): сравниваются наборы имён
    таблиц и дословные определения колонок/индексов из ``SHOW CREATE
    TABLE``. Служебная таблица ``schema_migrations`` исключается
    вызывающей стороной.

    Генерируются только аддитивные изменения: таблицы, отсутствующие в
    B (дословный DDL из A с ``IF NOT EXISTS``), колонки общих таблиц,
    отсутствующие в B, и индексы, отсутствующие в B. Всё остальное
    (изменённые определения, объекты только в B, PRIMARY KEY) — в
    ``manual``.

    Args:
        tables_a: имена таблиц схемы A (dev).
        tables_b: имена таблиц схемы B (прод).
        creates_a: ``SHOW CREATE TABLE`` из A по именам таблиц.
        creates_b: ``SHOW CREATE TABLE`` из B по именам таблиц.

    Returns:
        ``SyncResult``: инструкции в порядке применения (новые таблицы →
        новые колонки → новые индексы) и пункты ручного внимания.
    """
    statements: list[str] = []
    column_stmts: list[str] = []
    index_stmts: list[str] = []
    manual: list[str] = []
    n_tables = n_columns = n_indexes = 0

    for name in sorted(tables_a - tables_b):
        ddl = creates_a.get(name)
        if ddl is None:
            manual.append(
                f"таблица {name}: есть только в A, DDL недоступен — "
                f"создать вручную",
            )
            continue
        if not ddl.startswith("CREATE TABLE "):
            manual.append(
                f"таблица {name}: неожиданный формат SHOW CREATE TABLE — "
                f"создать вручную",
            )
            continue
        statements.append(ddl.replace(
            "CREATE TABLE ", "CREATE TABLE IF NOT EXISTS ", 1,
        ))
        n_tables += 1

    for name in sorted(tables_b - tables_a):
        manual.append(
            f"таблица {name}: есть только в B (дрейф) — решить вручную",
        )

    for name in sorted(tables_a & tables_b):
        ddl_a = creates_a.get(name)
        ddl_b = creates_b.get(name)
        if ddl_a is None or ddl_b is None:
            manual.append(
                f"таблица {name}: DDL недоступен с одной из сторон — "
                f"сравнение пропущено",
            )
            continue
        cols_a, idx_a, pk_a = _parse_create_table(ddl_a)
        cols_b, idx_b, pk_b = _parse_create_table(ddl_b)

        for column in sorted(cols_a.keys() - cols_b.keys()):
            column_stmts.append(
                f"ALTER TABLE `{name}` ADD COLUMN {cols_a[column]}",
            )
            n_columns += 1
        for column in sorted(cols_a.keys() & cols_b.keys()):
            if cols_a[column] != cols_b[column]:
                manual.append(
                    f"колонка {name}.{column}: определения различаются "
                    f"(A: «{cols_a[column]}» / B: «{cols_b[column]}») — "
                    f"изменение типа/DEFAULT не генерируется",
                )
        for column in sorted(cols_b.keys() - cols_a.keys()):
            manual.append(
                f"колонка {name}.{column}: есть только в B (дрейф)",
            )

        for idx_name in sorted(idx_a.keys() - idx_b.keys()):
            unique, definition = idx_a[idx_name]
            match = _INDEX_DEF_RE.match(definition)
            if match is None:
                manual.append(
                    f"индекс {name}.{idx_name}: определение не разобрано "
                    f"— создать вручную",
                )
                continue
            kind = "UNIQUE INDEX" if unique else "INDEX"
            stmt = (f"CREATE {kind} {match.group('name')} "
                    f"ON `{name}` ({match.group('cols')})")
            if match.group("opts") is not None:
                stmt += f" {match.group('opts')}"
            index_stmts.append(stmt)
            n_indexes += 1
        for idx_name in sorted(idx_a.keys() & idx_b.keys()):
            if idx_a[idx_name][1] != idx_b[idx_name][1]:
                manual.append(
                    f"индекс {name}.{idx_name}: определения различаются — "
                    f"перестроение не генерируется",
                )
        for idx_name in sorted(idx_b.keys() - idx_a.keys()):
            manual.append(
                f"индекс {name}.{idx_name}: есть только в B (дрейф)",
            )

        if (pk_a or "") != (pk_b or ""):
            manual.append(
                f"таблица {name}: PRIMARY KEY различается — не генерируется",
            )

    statements.extend(column_stmts)
    statements.extend(index_stmts)
    return SyncResult(
        statements=statements,
        manual=manual,
        n_new_tables=n_tables,
        n_new_columns=n_columns,
        n_new_indexes=n_indexes,
    )


async def fetch_create_tables(conn: aiomysql.Connection, schema: str,
                              tables: list[str]) -> dict[str, str]:
    """Читает ``SHOW CREATE TABLE`` перечня таблиц одной схемы.

    Args:
        conn: соединение с сервером.
        schema: имя схемы (БД).
        tables: имена таблиц.

    Returns:
        Словарь ``имя таблицы → текст CREATE TABLE``.

    Raises:
        ValueError: если имя схемы/таблицы содержит недопустимые
            символы либо ``SHOW CREATE TABLE`` вернул пустой результат.
    """
    _check_ident(schema)
    result: dict[str, str] = {}
    async with conn.cursor() as cur:
        for table in tables:
            _check_ident(table)
            await cur.execute(f"SHOW CREATE TABLE `{schema}`.`{table}`")
            rows = await cur.fetchall()
            if not rows:
                raise ValueError(
                    f"SHOW CREATE TABLE {schema}.{table}: пустой результат",
                )
            result[table] = str(rows[0][1])
    return result


def render_sync_migration(result: SyncResult, schema_a: str, schema_b: str,
                          version: int) -> str:
    """Собирает текст черновика миграции из результата сравнения схем.

    Args:
        result: результат ``build_sync_plan``.
        schema_a: имя схемы A (dev) — для шапки файла.
        schema_b: имя схемы B (прод) — для шапки файла.
        version: номер миграции (шапка и подсказка ``--mark-applied``).

    Returns:
        Полный текст файла ``VNNN__schema_sync.sql`` (каждая инструкция
        с завершающей ``;``).
    """
    today = datetime.now().strftime("%Y-%m-%d")
    lines = [
        f"-- V{version:03d}__schema_sync.sql",
        f"-- Черновик автогенерации: синхронизация {schema_a} (A, dev) → "
        f"{schema_b} (B, прод) от {today}.",
        "-- БД при генерации НЕ менялись; определения взяты дословно из",
        "-- SHOW CREATE TABLE. Порядок инструкций: новые таблицы → новые",
        "-- колонки → новые индексы.",
        f"-- Включено: таблиц: {result.n_new_tables}, колонок: "
        f"{result.n_new_columns}, индексов: {result.n_new_indexes}.",
        "--",
        "-- ⚠ Перед применением:",
        "--   1. вычитать черновик, лишние инструкции убрать;",
        "--   2. дописать UPDATE-бэкфиллы, если нужны (правила — в",
        "--      docstring db_migrate.py);",
        f"--   3. ревью: pipenv run python db_migrate.py --dry-run "
        f"--db {schema_b};",
        f"--   4. применение: pipenv run python db_migrate.py --db "
        f"{schema_b};",
        f"--   5. на dev (схема уже актуальна) зафиксировать версию:",
        f"--      pipenv run python db_migrate.py --mark-applied "
        f"{version:03d}.",
        "-- После применения файл не редактировать (checksum в",
        "-- schema_migrations).",
    ]
    if result.manual:
        lines.append("--")
        lines.append("-- ⚠ Требует ручного внимания (не сгенерировано — "
                     "сделать вручную при необходимости):")
        lines.extend(f"--   - {item}" for item in result.manual)
    for statement in result.statements:
        lines.append("")
        lines.append(f"{statement};")
    lines.append("")
    return "\n".join(lines)


def write_sync_migration(result: SyncResult, schema_a: str, schema_b: str,
                         migrations_dir: Path | None = None) -> Path:
    """Записывает черновик миграции со следующим номером в каталог.

    Args:
        result: результат ``build_sync_plan``.
        schema_a: имя схемы A (dev).
        schema_b: имя схемы B (прод).
        migrations_dir: каталог миграций (по умолчанию ``migrations/``).

    Returns:
        Путь к созданному файлу ``VNNN__schema_sync.sql``.

    Raises:
        FileExistsError: если файл с таким следующим номером уже есть.
        ValueError: при дублях номеров существующих миграций.
    """
    directory = migrations_dir or _MIGRATIONS_DIR
    directory.mkdir(parents=True, exist_ok=True)
    next_version = max((m.version for m in load_migrations(directory)),
                       default=0) + 1
    path = directory / f"V{next_version:03d}__schema_sync.sql"
    if path.exists():
        raise FileExistsError(f"файл миграции уже существует: {path}")
    path.write_text(
        render_sync_migration(result, schema_a, schema_b, next_version),
        encoding="utf-8",
    )
    return path


# ----------------------------------------------------------------------
# Сценарии режимов
# ----------------------------------------------------------------------

def _read_env_config() -> tuple[str, int, str, str, str] | None:
    """Читает ``DB_REPDIX_*`` из окружения; при отсутствии — ``None``.

    Returns:
        Кортеж ``(host, port, user, password, env_db)`` либо ``None``,
        если host/user не заданы или порт нечисловой (причина — в логе).
    """
    host = os.environ.get("DB_REPDIX_HOST", "").strip()
    user = os.environ.get("DB_REPDIX_USER", "").strip()
    if not host or not user:
        logger.error(
            "DB_REPDIX_HOST/DB_REPDIX_USER не настроены — подключение к БД "
            "телеметрии невозможно",
        )
        return None
    try:
        port = int(os.environ.get("DB_REPDIX_PORT", "").strip()
                   or _DEFAULT_PORT)
    except ValueError:
        logger.error("DB_REPDIX_PORT должен быть числом")
        return None
    env_db = (os.environ.get("DB_REPDIX_NAME", "").strip()
              or _DEFAULT_DB_NAME)
    password = os.environ.get("DB_REPDIX_PASSWORD", "")
    return host, port, user, password, env_db


async def _connect(host: str, port: int, user: str, password: str,
                   db: str) -> aiomysql.Connection | None:
    """Устанавливает соединение с БД телеметрии; при ошибке — ``None``."""
    try:
        return await aiomysql.connect(
            host=host,
            port=port,
            user=user,
            password=password,
            db=db,
            charset="utf8mb4",
            autocommit=True,
        )
    except Exception as exc:
        logger.error("Нет связи с MySQL %s:%s/%s: %s", host, port, db, exc)
        return None


async def _run(args: argparse.Namespace) -> int:
    """Выполняет выбранный режим; возвращает код возврата процесса.

    Args:
        args: разобранные аргументы командной строки.

    Returns:
        Код возврата (0 — успех, 1 — ошибка конфигурации/планирования/
        выполнения).
    """
    if args.new is not None:
        try:
            path = create_new_migration(args.new)
        except (FileExistsError, OSError) as exc:
            logger.error("Не удалось создать миграцию: %s", exc)
            return 1
        sys.stdout.write(f"{path}\n")
        logger.info("Создана заготовка миграции: %s", path)
        return 0

    config = _read_env_config()
    if config is None:
        return 1
    host, port, user, password, env_db = config

    if args.diff is not None:
        if args.diff == env_db:
            logger.error(
                "--diff: схемы для сравнения совпадают (%s) — нечего сверять "
                "(укажи имя другой БД: --diff <PROD_DB>)", env_db,
            )
            return 1
        conn = await _connect(host, port, user, password, env_db)
        if conn is None:
            return 1
        try:
            tables, columns, indexes = await fetch_schema_objects(
                conn, env_db, args.diff,
            )
        finally:
            conn.close()
        sys.stdout.write(
            format_diff(tables, columns, indexes, env_db, args.diff) + "\n",
        )
        return 0

    if args.generate is not None:
        if args.generate == env_db:
            logger.error(
                "--generate: схемы для сравнения совпадают (%s) — нечего "
                "генерировать (укажи имя другой БД: --generate <PROD_DB>)",
                env_db,
            )
            return 1
        conn = await _connect(host, port, user, password, env_db)
        if conn is None:
            return 1
        try:
            tables, _columns, _indexes = await fetch_schema_objects(
                conn, env_db, args.generate,
            )
            schema_a_tables = {name for sch, name in tables
                               if sch == env_db and name != _HISTORY_TABLE}
            schema_b_tables = {name for sch, name in tables
                               if sch == args.generate
                               and name != _HISTORY_TABLE}
            common = sorted(schema_a_tables & schema_b_tables)
            only_a = sorted(schema_a_tables - schema_b_tables)
            creates_a = await fetch_create_tables(
                conn, env_db, only_a + common,
            )
            creates_b = await fetch_create_tables(conn, args.generate, common)
        except Exception as exc:
            logger.error("Сравнение схем не удалось: %s", exc)
            return 1
        finally:
            conn.close()
        result = build_sync_plan(schema_a_tables, schema_b_tables,
                                 creates_a, creates_b)
        if not result.statements:
            logger.info(
                "Аддитивных различий нет — черновик миграции не создан "
                "(%s → %s)", env_db, args.generate,
            )
            for item in result.manual:
                logger.warning("Ручное внимание: %s", item)
            return 0
        try:
            path = write_sync_migration(result, env_db, args.generate)
        except (FileExistsError, ValueError, OSError) as exc:
            logger.error("Не удалось записать черновик миграции: %s", exc)
            return 1
        sys.stdout.write(f"{path}\n")
        logger.info(
            "Черновик создан: %s (таблиц: %d, колонок: %d, индексов: %d); "
            "вычитай и дополни бэкфиллами",
            path, result.n_new_tables, result.n_new_columns,
            result.n_new_indexes,
        )
        for item in result.manual:
            logger.warning("Ручное внимание: %s", item)
        return 0

    target_db = args.db or env_db
    conn = await _connect(host, port, user, password, target_db)
    if conn is None:
        return 1
    try:
        migrations = load_migrations()
        db_label = f"{target_db} ({host}:{port})"

        if args.mark_applied is not None:
            try:
                version = int(args.mark_applied)
            except ValueError:
                logger.error(
                    "--mark-applied: нужен номер миграции (целое число, "
                    "например 002)",
                )
                return 1
            await ensure_history_table(conn)
            applied = await fetch_applied(conn)
            if str(version) in applied:
                logger.error(
                    "Миграция V%03d уже отмечена применённой", version,
                )
                return 1
            migration = next(
                (m for m in migrations if m.version == version), None,
            )
            if migration is None:
                logger.warning(
                    "Файл миграции V%03d не найден — запись в журнал без "
                    "checksum и текста", version,
                )
                description, checksum, sql_text = "", "", ""
            else:
                description = migration.description
                checksum = migration.checksum
                sql_text = migration.sql_text
            await _insert_history(
                conn, version, description, checksum, sql_text,
            )
            logger.info(
                "Миграция V%03d отмечена применённой (SQL не выполнялся)",
                version,
            )
            return 0

        applied = await fetch_applied(conn)
        plan = build_plan(migrations, applied)

        if args.status:
            sys.stdout.write(
                format_status(migrations, applied, plan, db_label) + "\n",
            )
            return 1 if plan.errors else 0

        if args.dry_run:
            for warning in plan.warnings:
                logger.warning(warning)
            if plan.errors:
                for error in plan.errors:
                    logger.error(error)
                logger.error(
                    "Планирование содержит ошибки — скрипт не генерируется",
                )
                return 1
            sys.stdout.write(format_dry_run(plan, db_label) + "\n")
            return 0

        # Режим по умолчанию: применение ожидающих миграций.
        await ensure_history_table(conn)
        for warning in plan.warnings:
            logger.warning(warning)
        if plan.errors:
            for error in plan.errors:
                logger.error(error)
            logger.error(
                "Применение остановлено: устрани ошибки планирования "
                "(изменённые файлы/порядок номеров)",
            )
            return 1
        if not plan.pending:
            logger.info(
                "Целевая БД %s: ожидающих миграций нет — схема актуальна",
                target_db,
            )
            return 0
        logger.info(
            "Целевая БД: %s; ожидающих миграций: %d",
            db_label, len(plan.pending),
        )
        for migration in plan.pending:
            count = await apply_migration(conn, migration)
            await record_migration(conn, migration)
            logger.info(
                "%s: применена (%d инструкций)", migration.stem, count,
            )
        logger.info(
            "Готово: применено %d миграций (всего в каталоге %d)",
            len(plan.pending), len(migrations),
        )
        return 0
    finally:
        conn.close()


def main() -> None:
    """Точка входа: разбирает аргументы, грузит .env и запускает режим."""
    parser = argparse.ArgumentParser(
        description=(
            "Мини-раннер миграций схемы БД телеметрии (db_repdix / "
            "db_repdix_dev): применение, статус, SQL-скрипт для ревью, "
            "сверка схем dev и прода, автогенерация черновика миграции."
        ),
    )
    group = parser.add_mutually_exclusive_group()
    group.add_argument(
        "--status", action="store_true",
        help="показать применённые и ожидающие миграции (только чтение)",
    )
    group.add_argument(
        "--dry-run", action="store_true",
        help=(
            "напечатать SQL-скрипт ожидающих миграций (только чтение; "
            "для ревью: --dry-run --db db_repdix > release.sql)"
        ),
    )
    group.add_argument(
        "--diff", nargs="?", const=_DEFAULT_DB_NAME, metavar="PROD_DB",
        help=(
            "сравнить схемы: A=DB_REPDIX_NAME из .env (dev), B=PROD_DB "
            "(по умолчанию db_repdix); один сервер"
        ),
    )
    group.add_argument(
        "--generate", nargs="?", const=_DEFAULT_DB_NAME, metavar="PROD_DB",
        help=(
            "сравнить схемы (A=dev из .env, B=PROD_DB) и записать "
            "черновик миграции VNNN__schema_sync.sql с аддитивными "
            "изменениями (БД не меняются; черновик вычитать вручную)"
        ),
    )
    group.add_argument(
        "--new", metavar="ОПИСАНИЕ",
        help="создать файл-заготовку новой миграции VNNN__slug.sql",
    )
    group.add_argument(
        "--mark-applied", metavar="NNN",
        help=(
            "отметить миграцию применённой без выполнения SQL "
            "(для БД, где схема уже актуальна)"
        ),
    )
    parser.add_argument(
        "--db", metavar="NAME",
        help=(
            "целевая БД (по умолчанию DB_REPDIX_NAME из .env или "
            "db_repdix); для прода с dev-машины: --db db_repdix"
        ),
    )
    args = parser.parse_args()
    load_dotenv(override=False)
    logging.basicConfig(
        level=logging.INFO, format="%(levelname)s %(name)s: %(message)s",
    )
    try:
        rc = asyncio.run(_run(args))
    except KeyboardInterrupt:
        logger.warning("Прервано пользователем")
        rc = 1
    sys.exit(rc)


if __name__ == "__main__":
    main()
