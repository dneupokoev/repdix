# tests/test_db_migrate.py
from __future__ import annotations

dv_file_version = '261208.02'
"""Тесты мини-раннера миграций схемы БД телеметрии (``db_migrate.py``)
и baseline-миграции ``migrations/V001__baseline.sql``.

Покрытие (живые БД и сеть не используются — ``aiomysql.connect``
подменён моком-перехватчиком, журнал ``execute`` и очередь результатов
курсора — паттерн ``tests/test_sql_error_store.py``):

- ``split_statements``: резка SQL на инструкции по ``;`` вне литералов;
  кавычки (escape ``\\'``, удвоение ``''``), backtick-идентификаторы,
  комментарии ``--``/``#``/``/* */``, пустой текст;
- ``slugify`` / ``create_new_migration``: транслитерация кириллицы,
  следующий номер, шаблон файла, ограничение длины;
- ``load_migrations``: сортировка по номеру, игнорирование посторонних
  файлов, дубли номеров — ошибка, checksum файла, отсутствующий каталог;
- ``build_plan``: ожидающие/применённые, расхождение checksum (файл
  изменён после применения), out-of-order, запись журнала без файла,
  mark-applied без checksum;
- ``fetch_applied``: чтение журнала, отсутствующая таблица (код 1146) —
  пустой результат, прочие ошибки БД — наружу;
- ``apply_migration`` / ``record_migration``: порядок инструкций, сбой
  с контекстом (номер инструкции, SQL), пустой файл, состав INSERT
  истории;
- ``format_status`` / ``format_dry_run`` / ``format_diff``: состав
  отчётов (применённые/ожидающие, скрипт для ревью, сверка схем с
  исключением служебной таблицы);
- ``fetch_schema_objects``: три выборки information_schema одним
  соединением;
- автогенерация (``--generate``): разбор ``SHOW CREATE TABLE``
  (колонки/индексы/PK), ``build_sync_plan`` (новые таблицы/колонки/
  индексы — генерируются; изменения определений, дрейф, PK — ручной
  список), ``render_sync_migration``/``write_sync_migration`` (шапка,
  нумерация), ``fetch_create_tables`` (валидация идентификаторов),
  ``_run``: запись черновика, no-op при отсутствии различий, отказ при
  совпадении имён БД;
- ``_run`` end-to-end: применение (журнал: DDL журнала + инструкции +
  INSERT истории), no-op при пустом ожидании, сбой (исключение,
  соединение закрыто, истории нет), ``--status``/``--dry-run`` только
  чтение, ``--new`` без подключения к БД, ``--diff`` (сверка и отказ при
  одинаковых именах), ``--mark-applied`` (запись и отказ при повторе),
  не настроенные ``DB_REPDIX_*`` — код 1 без попытки подключения;
- baseline: пять инструкций ``CREATE TABLE IF NOT EXISTS`` с именами
  таблиц схемы телеметрии (структурная проверка; содержимое DDL —
  исторический снимок и после применения не редактируется).
"""

import argparse
import hashlib
from datetime import datetime
from pathlib import Path

import aiomysql
import pytest

import db_migrate
from db_migrate import (
    AppliedRecord,
    Plan,
    SyncResult,
    apply_migration,
    build_plan,
    build_sync_plan,
    create_new_migration,
    fetch_applied,
    fetch_create_tables,
    fetch_schema_objects,
    format_diff,
    format_dry_run,
    format_status,
    load_migrations,
    record_migration,
    render_sync_migration,
    slugify,
    split_statements,
    write_sync_migration,
)

# ----------------------------------------------------------------------
# Мок соединения (журнал execute + очередь результатов fetchall)
# ----------------------------------------------------------------------

class _FakeCursor:
    """Мок курсора: execute логирует в conn, fetchall — из очереди conn."""

    def __init__(self, conn: "FakeConn") -> None:
        self._conn = conn

    async def __aenter__(self) -> "_FakeCursor":
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False

    async def execute(self, sql: str, params: tuple | None = None) -> None:
        self._conn.journal.append((" ".join(sql.split()), params))
        if self._conn.exec_error is not None:
            raise self._conn.exec_error
        if (self._conn.fail_on is not None
                and len(self._conn.journal) in self._conn.fail_on):
            raise aiomysql.Error(1060, "Duplicate column name 'a'")

    async def fetchall(self) -> list:
        return self._conn._results.pop(0) if self._conn._results else []


class FakeConn:
    """Мок соединения: journal execute, очередь результатов, режимы сбоев.

    ``fail_on`` — номера (1-based) вызовов ``execute``, на которых
    поднимается ``aiomysql.Error`` (имитация ошибки DDL).
    """

    def __init__(self, results: list | None = None,
                 fail_on: set[int] | None = None,
                 exec_error: Exception | None = None) -> None:
        self.journal: list[tuple[str, tuple | None]] = []
        self._results = list(results or [])
        self.fail_on = fail_on
        self.exec_error = exec_error
        self.closed = False

    def cursor(self) -> _FakeCursor:
        return _FakeCursor(self)

    def close(self) -> None:
        self.closed = True

    def sqls(self) -> list[str]:
        return [sql for sql, _ in self.journal]


class _ConnectSpy:
    """Замена ``aiomysql.connect``: возвращает заготовленный FakeConn."""

    def __init__(self, conn: FakeConn) -> None:
        self.conn = conn
        self.calls: list[dict] = []

    async def __call__(self, **kwargs: object) -> FakeConn:
        self.calls.append(dict(kwargs))
        return self.conn


def _args(**overrides: object) -> argparse.Namespace:
    """Namespace с полным набором полей аргументов _run."""
    base: dict = {
        "new": None, "diff": None, "generate": None, "mark_applied": None,
        "db": None, "status": False, "dry_run": False,
    }
    base.update(overrides)
    return argparse.Namespace(**base)


def _migration(version: int, sql: str = "SELECT 1;",
               checksum: str | None = None) -> db_migrate.Migration:
    """Migration с вычисленным checksum содержимого sql."""
    raw = sql.encode("utf-8")
    stem = f"V{version:03d}__x"
    return db_migrate.Migration(
        version=version,
        stem=stem,
        path=Path(f"/tmp/{stem}.sql"),
        description="x",
        sql_text=sql,
        checksum=(checksum if checksum is not None
                  else hashlib.sha256(raw).hexdigest()),
    )


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch) -> None:
    """DB_REPDIX_* окружения dev-БД (иначе pipenv подхватит .env)."""
    monkeypatch.setenv("DB_REPDIX_HOST", "db.example.com")
    monkeypatch.setenv("DB_REPDIX_USER", "repdix")
    monkeypatch.setenv("DB_REPDIX_PASSWORD", "secret")
    monkeypatch.setenv("DB_REPDIX_NAME", "db_repdix_dev")
    monkeypatch.setenv("DB_REPDIX_PORT", "3306")


# ----------------------------------------------------------------------
# split_statements
# ----------------------------------------------------------------------

def test_split_statements_basic():
    assert split_statements("SELECT 1; SELECT 2;") == [
        "SELECT 1", "SELECT 2",
    ]


def test_split_statements_semicolon_in_string():
    stmts = split_statements("INSERT INTO t VALUES ('a;b'); SELECT 2")
    assert stmts == ["INSERT INTO t VALUES ('a;b')", "SELECT 2"]


def test_split_statements_escaped_quote():
    # SQL-текст: SELECT 'a\'b;c' ; SELECT 2  (escape-кавычка и ; в строке)
    stmts = split_statements("SELECT 'a\\'b;c' ; SELECT 2")
    assert stmts == ["SELECT 'a\\'b;c'", "SELECT 2"]


def test_split_statements_doubled_quote():
    stmts = split_statements("SELECT 'a''b;c' ; SELECT 2")
    assert stmts == ["SELECT 'a''b;c'", "SELECT 2"]


def test_split_statements_backtick():
    stmts = split_statements("SELECT `a;b` FROM t; SELECT 2")
    assert stmts == ["SELECT `a;b` FROM t", "SELECT 2"]


def test_split_statements_comments():
    sql = (
        "-- заголовок с ; точкой\n"
        "SELECT 1; # хеш-комментарий ; тут\n"
        "/* блок ;\n   много ; */\n"
        "SELECT 2;\n"
        "-- хвостовой комментарий"
    )
    assert split_statements(sql) == ["SELECT 1", "SELECT 2"]


def test_split_statements_double_dash_without_space():
    # '--' без пробела после — не комментарий (правило MySQL)
    assert split_statements("SELECT 1--x; SELECT 2") == [
        "SELECT 1--x", "SELECT 2",
    ]


def test_split_statements_empty():
    assert split_statements("") == []
    assert split_statements("   \n  ") == []
    assert split_statements("-- только комментарий") == []


# ----------------------------------------------------------------------
# slugify / create_new_migration / load_migrations
# ----------------------------------------------------------------------

def test_slugify_latin():
    assert slugify("Add Column X") == "add_column_x"


def test_slugify_cyrillic():
    assert slugify("добавить колонку question_norm") == (
        "dobavit_kolonku_question_norm"
    )


def test_slugify_punctuation_and_empty():
    assert slugify("  weird///name!!  ") == "weird_name"
    assert slugify("") == "migration"
    assert slugify("%%%") == "migration"


def test_slugify_length_cap():
    assert len(slugify("x" * 200)) <= 64


def test_create_new_migration_sequence(tmp_path: Path):
    first = create_new_migration("добавить колонку", tmp_path)
    assert first.name == "V001__dobavit_kolonku.sql"
    text = first.read_text(encoding="utf-8")
    assert "V001__dobavit_kolonku.sql" in text
    assert "ALTER TABLE" in text
    second = create_new_migration("add index turns_ts", tmp_path)
    assert second.name == "V002__add_index_turns_ts.sql"
    assert [m.version for m in load_migrations(tmp_path)] == [1, 2]


def test_load_migrations_sort_and_ignore(tmp_path: Path):
    (tmp_path / "V002__second.sql").write_text("SELECT 2;", encoding="utf-8")
    (tmp_path / "V001__first.sql").write_text("SELECT 1;", encoding="utf-8")
    (tmp_path / "README.md").write_text("# тут не миграция", encoding="utf-8")
    (tmp_path / "Vbad.sql").write_text("SELECT;", encoding="utf-8")
    (tmp_path / "draft.sql").write_text("SELECT;", encoding="utf-8")
    migrations = load_migrations(tmp_path)
    assert [m.version for m in migrations] == [1, 2]
    assert migrations[0].stem == "V001__first"
    assert migrations[0].checksum == hashlib.sha256(b"SELECT 1;").hexdigest()


def test_load_migrations_duplicate_versions(tmp_path: Path):
    (tmp_path / "V1__x.sql").write_text("SELECT 1;", encoding="utf-8")
    (tmp_path / "V001__y.sql").write_text("SELECT 2;", encoding="utf-8")
    with pytest.raises(ValueError, match="дубликаты"):
        load_migrations(tmp_path)


def test_load_migrations_missing_dir(tmp_path: Path):
    assert load_migrations(tmp_path / "nope") == []


# ----------------------------------------------------------------------
# build_plan
# ----------------------------------------------------------------------

def test_build_plan_pending():
    m1, m2 = _migration(1), _migration(2)
    applied = {"1": AppliedRecord(checksum=m1.checksum,
                                  applied_at=datetime(2026, 12, 8, 10, 0))}
    plan = build_plan([m1, m2], applied)
    assert [m.version for m in plan.pending] == [2]
    assert plan.errors == []
    assert plan.warnings == []


def test_build_plan_checksum_mismatch():
    m1 = _migration(1)
    applied = {"1": AppliedRecord(checksum="0" * 64, applied_at=None)}
    plan = build_plan([m1], applied)
    assert plan.pending == []
    assert len(plan.errors) == 1
    assert "изменён после применения" in plan.errors[0]


def test_build_plan_mark_applied_no_checksum():
    m1 = _migration(1)
    applied = {"1": AppliedRecord(checksum="", applied_at=None)}
    plan = build_plan([m1], applied)
    assert plan.pending == []
    assert plan.errors == []


def test_build_plan_out_of_order():
    m3 = _migration(3)
    applied = {"5": AppliedRecord(checksum="", applied_at=None)}
    plan = build_plan([m3], applied)
    assert plan.pending == []
    assert len(plan.errors) == 1
    assert "нарушен порядок" in plan.errors[0]


def test_build_plan_missing_file_and_bad_key():
    # Журнал: V001 применена, но файл утерян (предупреждение), и
    # некорректный ключ (предупреждение); каталог: V002/V003 — обе
    # ожидают (версия 1 не нарушает порядок: она не больше их номеров).
    m2, m3 = _migration(2), _migration(3)
    applied = {
        "1": AppliedRecord(checksum="ab" * 32, applied_at=None),
        "abc": AppliedRecord(checksum="", applied_at=None),
    }
    plan = build_plan([m2, m3], applied)
    assert len(plan.warnings) == 2
    assert [m.version for m in plan.pending] == [2, 3]
    assert plan.errors == []


# ----------------------------------------------------------------------
# fetch_applied / apply_migration / record_migration
# ----------------------------------------------------------------------

@pytest.mark.asyncio
async def test_fetch_applied_rows():
    ts = datetime(2026, 12, 8, 10, 0)
    conn = FakeConn(results=[
        [("1", "aa" * 32, ts), ("2", "", None)],
    ])
    applied = await fetch_applied(conn)
    assert applied["1"].checksum == "aa" * 32
    assert applied["1"].applied_at == ts
    assert applied["2"].checksum == ""
    assert applied["2"].applied_at is None
    assert conn.sqls()[0].startswith(
        "SELECT version, checksum, applied_at FROM schema_migrations",
    )


@pytest.mark.asyncio
async def test_fetch_applied_missing_table():
    conn = FakeConn(exec_error=aiomysql.Error(
        1146, "Table 'db.schema_migrations' doesn't exist",
    ))
    assert await fetch_applied(conn) == {}


@pytest.mark.asyncio
async def test_fetch_applied_other_error():
    conn = FakeConn(exec_error=aiomysql.Error(1045, "Access denied"))
    with pytest.raises(aiomysql.Error):
        await fetch_applied(conn)


@pytest.mark.asyncio
async def test_apply_migration_executes_in_order():
    conn = FakeConn()
    mig = _migration(2, sql=(
        "ALTER TABLE t1 ADD COLUMN a INT; ALTER TABLE t1 ADD COLUMN b INT;"
    ))
    assert await apply_migration(conn, mig) == 2
    assert conn.sqls() == [
        "ALTER TABLE t1 ADD COLUMN a INT",
        "ALTER TABLE t1 ADD COLUMN b INT",
    ]


@pytest.mark.asyncio
async def test_apply_migration_failure_raises_with_context():
    conn = FakeConn(fail_on={2})
    mig = _migration(2, sql=(
        "ALTER TABLE t1 ADD COLUMN a INT; ALTER TABLE t1 ADD COLUMN b INT;"
    ))
    with pytest.raises(RuntimeError) as excinfo:
        await apply_migration(conn, mig)
    message = str(excinfo.value)
    assert "инструкции 2/2" in message
    assert "ALTER TABLE t1 ADD COLUMN b INT" in message
    assert "Duplicate column" in message


@pytest.mark.asyncio
async def test_apply_migration_empty():
    conn = FakeConn()
    mig = _migration(2, sql="-- только комментарий\n")
    assert await apply_migration(conn, mig) == 0
    assert conn.sqls() == []


@pytest.mark.asyncio
async def test_record_migration_insert():
    conn = FakeConn()
    mig = _migration(3, sql="SELECT 3;", checksum="d" * 64)
    await record_migration(conn, mig)
    sql, params = conn.journal[0]
    assert sql.startswith("INSERT INTO schema_migrations")
    assert params[0] == "3"
    assert params[1] == "x"
    assert params[2] == "d" * 64
    assert isinstance(params[3], datetime)
    assert params[4] == "SELECT 3;"


# ----------------------------------------------------------------------
# Отчёты
# ----------------------------------------------------------------------

def test_format_status_content():
    m1, m2 = _migration(1), _migration(2)
    applied = {"1": AppliedRecord(checksum=m1.checksum,
                                  applied_at=datetime(2026, 12, 8, 10, 0))}
    plan = build_plan([m1, m2], applied)
    text = format_status([m1, m2], applied, plan, "db_dev (h:3306)")
    assert "Целевая БД: db_dev (h:3306)" in text
    assert "Применено миграций: 1" in text
    assert "V001__x" in text
    assert "Ожидают применения: 1" in text
    assert "V002__x" in text
    assert "Итого: 2 миграций" in text


def test_format_status_empty_journal():
    text = format_status([], {}, Plan([], [], []), "db (h)")
    assert "Журнал schema_migrations пуст" in text


def test_format_dry_run_content():
    m2 = _migration(2, sql="ALTER TABLE t1 ADD COLUMN a INT;")
    text = format_dry_run(Plan([m2], [], []), "db_repdix (h:3306)")
    assert "-- Целевая БД: db_repdix (h:3306)" in text
    assert "-- Ожидают применения: 1" in text
    assert "V002__x" in text
    assert "ALTER TABLE t1 ADD COLUMN a INT;" in text


def test_format_dry_run_no_pending():
    text = format_dry_run(Plan([], [], []), "db (h)")
    assert "схема актуальна" in text


def test_format_diff_no_drift():
    tables = [("dev", "turns"), ("prod", "turns")]
    columns = [
        ("dev", "turns", "uid", "bigint unsigned", "NO"),
        ("prod", "turns", "uid", "bigint unsigned", "NO"),
    ]
    indexes = [
        ("dev", "turns", "PRIMARY", "uid"),
        ("prod", "turns", "PRIMARY", "uid"),
    ]
    text = format_diff(tables, columns, indexes, "dev", "prod")
    assert "Сравнение схем" in text
    assert "Расхождений нет" in text


def test_format_diff_drift():
    # schema_migrations только в dev — должен быть исключён из сравнения
    tables = [
        ("dev", "turns"), ("dev", "new_table"), ("dev", "schema_migrations"),
        ("prod", "turns"),
    ]
    columns = [
        ("dev", "turns", "uid", "bigint unsigned", "NO"),
        ("prod", "turns", "uid", "bigint unsigned", "NO"),
        ("dev", "turns", "question_norm", "char(64)", "YES"),
        ("prod", "turns", "answer", "mediumtext", "YES"),
        ("dev", "turns", "model", "varchar(128)", "YES"),
        ("prod", "turns", "model", "varchar(64)", "YES"),
    ]
    indexes = [
        ("dev", "turns", "PRIMARY", "uid"),
        ("prod", "turns", "PRIMARY", "uid"),
        ("prod", "turns", "idx_extra", "answer"),
    ]
    text = format_diff(tables, columns, indexes, "dev", "prod")
    assert "Таблицы только в A (dev): 1" in text
    assert "- new_table" in text
    assert "- schema_migrations" not in text
    assert "Колонки только в A (dev)" in text
    assert "turns.question_norm" in text
    assert "Колонки только в B (prod)" in text
    assert "turns.answer" in text
    assert "varchar(128)" in text
    assert "varchar(64)" in text
    assert "idx_extra" in text
    assert "Итого расхождений:" in text


@pytest.mark.asyncio
async def test_fetch_schema_objects_queries():
    conn = FakeConn(results=[
        [("dev", "turns")],
        [("dev", "turns", "uid", "bigint unsigned", "NO")],
        [("dev", "turns", "PRIMARY", "uid")],
    ])
    tables, columns, indexes = await fetch_schema_objects(conn, "dev", "prod")
    assert tables == [("dev", "turns")]
    assert columns == [("dev", "turns", "uid", "bigint unsigned", "NO")]
    assert indexes == [("dev", "turns", "PRIMARY", "uid")]
    assert len(conn.sqls()) == 3
    assert all("information_schema" in sql for sql in conn.sqls())
    assert conn.journal[0][1] == ("dev", "prod")


# ----------------------------------------------------------------------
# Автогенерация миграции (--generate): разбор DDL и сравнение схем
# ----------------------------------------------------------------------

_DDL_TURNS_DEV = (
    "CREATE TABLE `turns` (\n"
    "  `uid` bigint unsigned NOT NULL,\n"
    "  `question` mediumtext NOT NULL,\n"
    "  `question_norm` char(64) DEFAULT NULL,\n"
    "  `new_col` varchar(64) DEFAULT NULL COMMENT 'новая',\n"
    "  PRIMARY KEY (`uid`),\n"
    "  KEY `idx_turns_question_norm` (`question_norm`)\n"
    ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci"
)

_DDL_TURNS_PROD = (
    "CREATE TABLE `turns` (\n"
    "  `uid` bigint unsigned NOT NULL,\n"
    "  `question` mediumtext NOT NULL,\n"
    "  PRIMARY KEY (`uid`)\n"
    ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci"
)


def test_parse_create_table_columns_indexes_pk():
    ddl = (
        "CREATE TABLE `t` (\n"
        "  `id` bigint unsigned NOT NULL,\n"
        "  `name` varchar(64) DEFAULT NULL,\n"
        "  PRIMARY KEY (`id`),\n"
        "  UNIQUE KEY `uq_name` (`name`),\n"
        "  KEY `idx_name_id` (`name`,`id`),\n"
        "  CONSTRAINT `fk_x` FOREIGN KEY (`id`) REFERENCES `o` (`id`)\n"
        ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4"
    )
    columns, indexes, primary = db_migrate._parse_create_table(ddl)
    assert columns == {
        "id": "`id` bigint unsigned NOT NULL",
        "name": "`name` varchar(64) DEFAULT NULL",
    }
    assert indexes["uq_name"] == (True, "`uq_name` (`name`)")
    assert indexes["idx_name_id"] == (False, "`idx_name_id` (`name`,`id`)")
    assert primary == "PRIMARY KEY (`id`)"
    # FOREIGN KEY (CONSTRAINT) не извлекается
    assert len(indexes) == 2


def test_build_sync_plan_new_table_column_index():
    result = build_sync_plan(
        tables_a={"turns", "brand_new"},
        tables_b={"turns"},
        creates_a={
            "turns": _DDL_TURNS_DEV,
            "brand_new": "CREATE TABLE `brand_new` (\n"
                         "  `id` int NOT NULL,\n"
                         "  PRIMARY KEY (`id`)\n"
                         ") ENGINE=InnoDB",
        },
        creates_b={"turns": _DDL_TURNS_PROD},
    )
    assert result.n_new_tables == 1
    assert result.n_new_columns == 2
    assert result.n_new_indexes == 1
    assert result.statements[0].startswith(
        "CREATE TABLE IF NOT EXISTS `brand_new`",
    )
    assert (
        "ALTER TABLE `turns` ADD COLUMN `question_norm` "
        "char(64) DEFAULT NULL"
    ) in result.statements
    assert (
        "ALTER TABLE `turns` ADD COLUMN `new_col` varchar(64) "
        "DEFAULT NULL COMMENT 'новая'"
    ) in result.statements
    assert (
        "CREATE INDEX `idx_turns_question_norm` ON `turns` "
        "(`question_norm`)"
    ) in result.statements
    # Порядок: новые таблицы → новые колонки → новые индексы
    assert result.statements[-1].startswith("CREATE INDEX")
    assert result.manual == []


def test_build_sync_plan_unique_index():
    ddl_a = (
        "CREATE TABLE `t` (\n"
        "  `a` int NOT NULL,\n"
        "  `b` int NOT NULL,\n"
        "  PRIMARY KEY (`a`),\n"
        "  UNIQUE KEY `uq_b` (`b`)\n"
        ") ENGINE=InnoDB"
    )
    ddl_b = (
        "CREATE TABLE `t` (\n"
        "  `a` int NOT NULL,\n"
        "  `b` int NOT NULL,\n"
        "  PRIMARY KEY (`a`)\n"
        ") ENGINE=InnoDB"
    )
    result = build_sync_plan({"t"}, {"t"}, {"t": ddl_a}, {"t": ddl_b})
    assert result.statements == ["CREATE UNIQUE INDEX `uq_b` ON `t` (`b`)"]
    assert result.manual == []
    assert result.n_new_indexes == 1


def test_build_sync_plan_manual_items():
    ddl_a = (
        "CREATE TABLE `t` (\n"
        "  `a` int NOT NULL,\n"
        "  `changed` int NOT NULL,\n"
        "  PRIMARY KEY (`a`),\n"
        "  KEY `idx_a` (`a`)\n"
        ") ENGINE=InnoDB"
    )
    ddl_b = (
        "CREATE TABLE `t` (\n"
        "  `a` bigint NOT NULL,\n"
        "  `changed` varchar(8) NOT NULL,\n"
        "  `only_b` int DEFAULT NULL,\n"
        "  PRIMARY KEY (`a`),\n"
        "  KEY `idx_b` (`only_b`)\n"
        ") ENGINE=InnoDB"
    )
    result = build_sync_plan(
        {"t", "drift_table"}, {"t", "drift_table_b"},
        {"t": ddl_a}, {"t": ddl_b},
    )
    joined = "\n".join(result.manual)
    assert "таблица drift_table_b: есть только в B" in joined
    assert "колонка t.changed: определения различаются" in joined
    assert "колонка t.only_b: есть только в B" in joined
    assert "индекс t.idx_b: есть только в B" in joined
    assert "индекс t.idx_a" not in joined  # генерируется, не ручной список
    assert any(s.startswith("CREATE INDEX `idx_a`") for s in result.statements)


def test_build_sync_plan_no_diff():
    same = (
        "CREATE TABLE `t` (\n"
        "  `a` int NOT NULL,\n"
        "  PRIMARY KEY (`a`)\n"
        ") ENGINE=InnoDB"
    )
    result = build_sync_plan({"t"}, {"t"}, {"t": same}, {"t": same})
    assert result.statements == []
    assert result.manual == []
    assert (result.n_new_tables, result.n_new_columns,
            result.n_new_indexes) == (0, 0, 0)


def test_build_sync_plan_missing_ddl():
    ddl_b = (
        "CREATE TABLE `t` (\n"
        "  `a` int NOT NULL,\n"
        "  PRIMARY KEY (`a`)\n"
        ") ENGINE=InnoDB"
    )
    # Таблица есть только в A, но её DDL недоступен → ручной список
    result = build_sync_plan({"t"}, set(), {}, {"t": ddl_b})
    assert result.statements == []
    assert any("DDL недоступен" in item for item in result.manual)
    # Общая таблица без DDL с одной стороны → сравнение пропущено
    result2 = build_sync_plan({"t"}, {"t"}, {}, {"t": ddl_b})
    assert any("сравнение пропущено" in item for item in result2.manual)


def test_render_sync_migration_content():
    result = SyncResult(
        statements=["ALTER TABLE `t` ADD COLUMN `c` int"],
        manual=["колонка t.x: есть только в B"],
        n_new_columns=1,
    )
    text = render_sync_migration(result, "dev_db", "prod_db", 3)
    assert "-- V003__schema_sync.sql" in text
    assert "dev_db (A, dev)" in text
    assert "prod_db (B, прод)" in text
    assert "--mark-applied 003" in text
    assert "--dry-run --db prod_db" in text
    assert "--   - колонка t.x: есть только в B" in text
    assert "ALTER TABLE `t` ADD COLUMN `c` int;" in text
    assert text.endswith(";\n")


def test_write_sync_migration_numbering(tmp_path: Path):
    (tmp_path / "V001__baseline.sql").write_text(
        "SELECT 1;", encoding="utf-8",
    )
    result = SyncResult(statements=["SELECT 2"], manual=[])
    path = write_sync_migration(result, "dev_db", "prod_db", tmp_path)
    assert path.name == "V002__schema_sync.sql"
    assert "SELECT 2;" in path.read_text(encoding="utf-8")
    # Файл загружается загрузчиком миграций; следующий номер — V003
    assert [m.version for m in load_migrations(tmp_path)] == [1, 2]
    path2 = write_sync_migration(
        SyncResult(statements=["SELECT 3"], manual=[]),
        "dev_db", "prod_db", tmp_path,
    )
    assert path2.name == "V003__schema_sync.sql"


@pytest.mark.asyncio
async def test_fetch_create_tables():
    conn = FakeConn(results=[
        [("t", "CREATE TABLE `t` (`a` int)")],
        [("u", "CREATE TABLE `u` (`b` int)")],
    ])
    result = await fetch_create_tables(conn, "dev_db", ["t", "u"])
    assert result == {
        "t": "CREATE TABLE `t` (`a` int)",
        "u": "CREATE TABLE `u` (`b` int)",
    }
    assert conn.sqls() == [
        "SHOW CREATE TABLE `dev_db`.`t`",
        "SHOW CREATE TABLE `dev_db`.`u`",
    ]


@pytest.mark.asyncio
async def test_fetch_create_tables_rejects_bad_ident():
    conn = FakeConn()
    with pytest.raises(ValueError):
        await fetch_create_tables(conn, "dev_db", ["t`; DROP TABLE x"])
    with pytest.raises(ValueError):
        await fetch_create_tables(conn, "bad-schema", ["t"])
    assert conn.sqls() == []  # невалидные имена — без запросов к БД


# ----------------------------------------------------------------------
# _run end-to-end (мок aiomysql.connect)
# ----------------------------------------------------------------------

@pytest.mark.asyncio
async def test_run_apply_mode(monkeypatch, tmp_path, env):
    v1_sql = "CREATE TABLE IF NOT EXISTS t1 (id INT PRIMARY KEY);"
    (tmp_path / "V001__first.sql").write_text(v1_sql, encoding="utf-8")
    (tmp_path / "V002__second.sql").write_text(
        "ALTER TABLE t1 ADD COLUMN a INT; ALTER TABLE t1 ADD COLUMN b INT;",
        encoding="utf-8",
    )
    monkeypatch.setattr(db_migrate, "_MIGRATIONS_DIR", tmp_path)
    conn = FakeConn(results=[[
        ("1", hashlib.sha256(v1_sql.encode("utf-8")).hexdigest(),
         datetime(2026, 12, 8, 10, 0)),
    ]])
    spy = _ConnectSpy(conn)
    monkeypatch.setattr(db_migrate.aiomysql, "connect", spy)
    rc = await db_migrate._run(_args())
    assert rc == 0
    assert spy.calls[0]["db"] == "db_repdix_dev"
    sqls = conn.sqls()
    # Порядок режима применения: сначала чтение журнала (отсутствующая
    # таблица терпима — fetch_applied глотает код 1146), затем создание
    # таблицы журнала и только потом инструкции миграции.
    assert sqls[0].startswith("SELECT version, checksum, applied_at")
    assert sqls[1].startswith("CREATE TABLE IF NOT EXISTS schema_migrations")
    assert "ALTER TABLE t1 ADD COLUMN a INT" in sqls
    assert "ALTER TABLE t1 ADD COLUMN b INT" in sqls
    inserts = [params for sql, params in conn.journal
               if sql.startswith("INSERT INTO schema_migrations")]
    assert len(inserts) == 1
    assert inserts[0][0] == "2"
    assert conn.closed is True


@pytest.mark.asyncio
async def test_run_apply_no_pending(monkeypatch, tmp_path, env):
    v1_sql = "CREATE TABLE IF NOT EXISTS t1 (id INT PRIMARY KEY);"
    (tmp_path / "V001__first.sql").write_text(v1_sql, encoding="utf-8")
    monkeypatch.setattr(db_migrate, "_MIGRATIONS_DIR", tmp_path)
    conn = FakeConn(results=[[
        ("1", hashlib.sha256(v1_sql.encode("utf-8")).hexdigest(), None),
    ]])
    spy = _ConnectSpy(conn)
    monkeypatch.setattr(db_migrate.aiomysql, "connect", spy)
    rc = await db_migrate._run(_args())
    assert rc == 0
    # Только чтение журнала: ни DDL, ни INSERT истории.
    assert len(conn.sqls()) == 2
    assert conn.closed is True


@pytest.mark.asyncio
async def test_run_apply_failure_no_record(monkeypatch, tmp_path, env):
    (tmp_path / "V001__first.sql").write_text(
        "ALTER TABLE t1 ADD COLUMN a INT; ALTER TABLE t1 ADD COLUMN b INT;",
        encoding="utf-8",
    )
    monkeypatch.setattr(db_migrate, "_MIGRATIONS_DIR", tmp_path)
    # Журнал пуст; сбой на 3-м execute (первая инструкция миграции:
    # 1 — CREATE журнала, 2 — SELECT журнала, 3 — ALTER).
    conn = FakeConn(fail_on={3})
    spy = _ConnectSpy(conn)
    monkeypatch.setattr(db_migrate.aiomysql, "connect", spy)
    with pytest.raises(RuntimeError, match="сбой на инструкции 1/2"):
        await db_migrate._run(_args())
    assert not any(sql.startswith("INSERT INTO schema_migrations")
                   for sql in conn.sqls())
    assert conn.closed is True


@pytest.mark.asyncio
async def test_run_status_read_only(monkeypatch, tmp_path, env, capsys):
    v1_sql = "CREATE TABLE IF NOT EXISTS t1 (id INT PRIMARY KEY);"
    (tmp_path / "V001__first.sql").write_text(v1_sql, encoding="utf-8")
    (tmp_path / "V002__second.sql").write_text("SELECT 2;", encoding="utf-8")
    monkeypatch.setattr(db_migrate, "_MIGRATIONS_DIR", tmp_path)
    conn = FakeConn(results=[[
        ("1", hashlib.sha256(v1_sql.encode("utf-8")).hexdigest(),
         datetime(2026, 12, 8, 10, 0)),
    ]])
    spy = _ConnectSpy(conn)
    monkeypatch.setattr(db_migrate.aiomysql, "connect", spy)
    rc = await db_migrate._run(_args(status=True))
    assert rc == 0
    out = capsys.readouterr().out
    assert "Ожидают применения: 1" in out
    assert "V002__second" in out
    # Только чтение: ни CREATE, ни INSERT.
    assert all(sql.startswith("SELECT") for sql in conn.sqls())


@pytest.mark.asyncio
async def test_run_dry_run_emits_sql(monkeypatch, tmp_path, env, capsys):
    (tmp_path / "V002__second.sql").write_text(
        "ALTER TABLE t1 ADD COLUMN a INT;", encoding="utf-8",
    )
    monkeypatch.setattr(db_migrate, "_MIGRATIONS_DIR", tmp_path)
    conn = FakeConn(results=[[]])  # журнал пуст
    spy = _ConnectSpy(conn)
    monkeypatch.setattr(db_migrate.aiomysql, "connect", spy)
    rc = await db_migrate._run(_args(dry_run=True, db="db_repdix"))
    assert rc == 0
    assert spy.calls[0]["db"] == "db_repdix"
    out = capsys.readouterr().out
    assert "-- Ожидают применения: 1" in out
    assert "ALTER TABLE t1 ADD COLUMN a INT;" in out
    # Только чтение.
    assert all(sql.startswith("SELECT") for sql in conn.sqls())


@pytest.mark.asyncio
async def test_run_new_without_db(monkeypatch, tmp_path, env, capsys):
    monkeypatch.setattr(db_migrate, "_MIGRATIONS_DIR", tmp_path)
    spy = _ConnectSpy(FakeConn())
    monkeypatch.setattr(db_migrate.aiomysql, "connect", spy)
    rc = await db_migrate._run(_args(new="добавить колонку"))
    assert rc == 0
    assert spy.calls == []  # режим --new не ходит в БД
    assert (tmp_path / "V001__dobavit_kolonku.sql").exists()
    assert "V001__dobavit_kolonku.sql" in capsys.readouterr().out


@pytest.mark.asyncio
async def test_run_diff(monkeypatch, env, capsys):
    conn = FakeConn(results=[
        [("db_repdix_dev", "turns"), ("db_repdix", "turns")],
        [],
        [],
    ])
    spy = _ConnectSpy(conn)
    monkeypatch.setattr(db_migrate.aiomysql, "connect", spy)
    rc = await db_migrate._run(_args(diff="db_repdix"))
    assert rc == 0
    assert spy.calls[0]["db"] == "db_repdix_dev"
    out = capsys.readouterr().out
    assert "Сравнение схем" in out
    assert "Расхождений нет" in out
    assert conn.journal[0][1] == ("db_repdix_dev", "db_repdix")
    assert conn.closed is True


@pytest.mark.asyncio
async def test_run_diff_same_name(env):
    rc = await db_migrate._run(_args(diff="db_repdix_dev"))
    assert rc == 1


@pytest.mark.asyncio
async def test_run_mark_applied(monkeypatch, tmp_path, env):
    monkeypatch.setattr(db_migrate, "_MIGRATIONS_DIR", tmp_path)  # пусто
    conn = FakeConn(results=[[]])  # журнал пуст
    spy = _ConnectSpy(conn)
    monkeypatch.setattr(db_migrate.aiomysql, "connect", spy)
    rc = await db_migrate._run(_args(mark_applied="3"))
    assert rc == 0
    sqls = conn.sqls()
    assert sqls[0].startswith("CREATE TABLE IF NOT EXISTS schema_migrations")
    inserts = [params for sql, params in conn.journal
               if sql.startswith("INSERT INTO schema_migrations")]
    assert len(inserts) == 1
    assert inserts[0][0] == "3"
    assert inserts[0][2] == ""  # файла нет — checksum пустой


@pytest.mark.asyncio
async def test_run_mark_applied_already(monkeypatch, tmp_path, env):
    monkeypatch.setattr(db_migrate, "_MIGRATIONS_DIR", tmp_path)
    conn = FakeConn(results=[[("3", "", None)]])
    spy = _ConnectSpy(conn)
    monkeypatch.setattr(db_migrate.aiomysql, "connect", spy)
    rc = await db_migrate._run(_args(mark_applied="003"))
    assert rc == 1


@pytest.mark.asyncio
async def test_run_missing_env(monkeypatch):
    monkeypatch.delenv("DB_REPDIX_HOST", raising=False)
    spy = _ConnectSpy(FakeConn())
    monkeypatch.setattr(db_migrate.aiomysql, "connect", spy)
    assert await db_migrate._run(_args()) == 1
    assert spy.calls == []  # без конфигурации — без попытки подключения


@pytest.mark.asyncio
async def test_run_generate_writes_draft(monkeypatch, tmp_path, env):
    monkeypatch.setattr(db_migrate, "_MIGRATIONS_DIR", tmp_path)
    new_ddl = (
        "CREATE TABLE `brand_new` (\n"
        "  `id` int NOT NULL,\n"
        "  PRIMARY KEY (`id`)\n"
        ") ENGINE=InnoDB"
    )
    conn = FakeConn(results=[
        # fetch_schema_objects: tables, columns, indexes
        [("db_repdix_dev", "turns"), ("db_repdix_dev", "brand_new"),
         ("db_repdix", "turns"), ("db_repdix_dev", "schema_migrations"),
         ("db_repdix", "schema_migrations")],
        [],
        [],
        # fetch_create_tables(A): только в A (brand_new) + общие (turns)
        [("brand_new", new_ddl)],
        [("turns", _DDL_TURNS_DEV)],
        # fetch_create_tables(B): общие (turns)
        [("turns", _DDL_TURNS_PROD)],
    ])
    spy = _ConnectSpy(conn)
    monkeypatch.setattr(db_migrate.aiomysql, "connect", spy)
    rc = await db_migrate._run(_args(generate="db_repdix"))
    assert rc == 0
    path = tmp_path / "V001__schema_sync.sql"
    assert path.exists()
    text = path.read_text(encoding="utf-8")
    assert "CREATE TABLE IF NOT EXISTS `brand_new`" in text
    assert (
        "ALTER TABLE `turns` ADD COLUMN `question_norm` "
        "char(64) DEFAULT NULL;"
    ) in text
    assert (
        "CREATE INDEX `idx_turns_question_norm` ON `turns` "
        "(`question_norm`);"
    ) in text
    assert spy.calls[0]["db"] == "db_repdix_dev"  # чтение со стороны dev
    assert any(
        "SHOW CREATE TABLE `db_repdix`.`turns`" in sql
        for sql in conn.sqls()
    )
    assert conn.closed is True


@pytest.mark.asyncio
async def test_run_generate_no_diff_no_file(monkeypatch, tmp_path, env):
    monkeypatch.setattr(db_migrate, "_MIGRATIONS_DIR", tmp_path)
    same = (
        "CREATE TABLE `turns` (\n"
        "  `uid` bigint unsigned NOT NULL,\n"
        "  PRIMARY KEY (`uid`)\n"
        ") ENGINE=InnoDB"
    )
    conn = FakeConn(results=[
        [("db_repdix_dev", "turns"), ("db_repdix", "turns")],
        [],
        [],
        [("turns", same)],
        [("turns", same)],
    ])
    spy = _ConnectSpy(conn)
    monkeypatch.setattr(db_migrate.aiomysql, "connect", spy)
    rc = await db_migrate._run(_args(generate="db_repdix"))
    assert rc == 0
    assert list(tmp_path.glob("V*__schema_sync.sql")) == []
    assert conn.closed is True


@pytest.mark.asyncio
async def test_run_generate_same_name_rejected(monkeypatch, env):
    # env: DB_REPDIX_NAME=db_repdix_dev → сравнение схемы с собой
    # отклоняется без попытки подключения
    spy = _ConnectSpy(FakeConn())
    monkeypatch.setattr(db_migrate.aiomysql, "connect", spy)
    rc = await db_migrate._run(_args(generate="db_repdix_dev"))
    assert rc == 1
    assert spy.calls == []


# ----------------------------------------------------------------------
# Baseline-миграция в реальном каталоге проекта
# ----------------------------------------------------------------------

def test_baseline_file_structure():
    migrations = load_migrations()  # реальный каталог migrations/
    baseline = next(m for m in migrations if m.version == 1)
    assert baseline.stem == "V001__baseline"
    statements = split_statements(baseline.sql_text)
    assert len(statements) == 5
    names = set()
    for stmt in statements:
        assert stmt.startswith("CREATE TABLE IF NOT EXISTS ")
        names.add(stmt.split()[5])
    assert names == {
        "turns", "faq_examples", "turn_feedback", "faq_actions",
        "sql_errors",
    }
