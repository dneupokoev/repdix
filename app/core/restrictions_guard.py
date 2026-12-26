# app/core/restrictions_guard.py
dv_file_version = '261225.03'
"""Встраивание фильтра ограничений данных в SQL через sqlglot AST.

Каждая ссылка на таблицу, у которой по реестру (restrictions_registry)
есть хотя бы одна колонка из scope ограничений пользователя
(meta.restrictions), оборачивается в подзапрос с фильтром:

    FROM sch.tbl AS m  →  (SELECT * FROM sch.tbl
                           WHERE col1 IN (...) AND col2 IN (...)) AS m

Поля ограничений описаны в локальном конфиге config/restrictions.yaml
(загрузчик restrictions_config); код и промпты не знают конкретных имён
полей и значений.

Свойства:
- покрывает все формы ссылок: JOIN, CTE, UNION, подзапросы, алиасы
  (алиас таблицы сохраняется, поэтому внешние квалифицированные
  ссылки вида ``m.col`` продолжают работать);
- имена CTE, совпадающие с именами реальных таблиц, пропускаются
  (shadowing): обёртка над CTE-ссылкой сломала бы запрос;
- короткие имена резолвятся в default_schema — та же семантика, что в
  rbac_guard (table.db может быть exp.Identifier или str);
- fail-closed: ошибка парсинга или inability реестра проверить таблицу —
  RestrictionsScopeError, запрос НЕ выполняется;
- пустой scope — no-op (полный доступ к данным).

Таблицы-исключения из фильтра — ``exclude_tables`` в config/restrictions.yaml
(qualified «schema.table», нижний регистр); передаются аргументом.
"""

import logging

import sqlglot
from sqlglot import exp, parse_one

logger = logging.getLogger(__name__)


class RestrictionsScopeError(Exception):
    """Фильтр ограничений данных применить нельзя — запрос блокируется."""


def _cte_names(parsed: exp.Expression) -> set[str]:
    """Имена всех CTE оператора (нижний регистр) — для пропуска shadowing."""
    return {
        (cte.alias_or_name or "").strip().lower()
        for cte in parsed.find_all(exp.CTE)
        if cte.alias_or_name
    }


def _table_schema(table: exp.Table, default_schema: str) -> str:
    """Схема ссылки на таблицу (та же семантика, что в rbac_guard).

    table.db может быть exp.Identifier или str; при отсутствии схемы
    возвращается default_schema (нижний регистр, может быть пустой).
    """
    raw_db = table.db
    if isinstance(raw_db, exp.Identifier):
        schema_name = (raw_db.name or "").lower()
    elif isinstance(raw_db, str):
        schema_name = raw_db.lower()
    else:
        schema_name = ""
    return schema_name or (default_schema or "").strip().lower()


def _normalize_scope(scope: object) -> dict[str, list[str]]:
    """Очистить scope ограничений: {поле: непустой список значений}.

    Args:
        scope: dict {field: [values]} из user_manager (или что угодно).

    Returns:
        Dict с очищенными строковыми полями и значениями; мусорные записи
        (пустое имя, не-список значений, список после очистки пуст)
        отброшены. Пустой результат — фильтровать нечем.
    """
    cleaned: dict[str, list[str]] = {}
    if not isinstance(scope, dict):
        return cleaned
    for field, values in scope.items():
        name = str(field).strip()
        if not name or not isinstance(values, (list, tuple)):
            continue
        vals = [str(v).strip() for v in values if str(v).strip()]
        if vals:
            cleaned[name] = vals
    return cleaned


def _wrap_table(
    table: exp.Table, conditions: list[tuple[str, list[str]]],
) -> None:
    """Заменяет ссылку на таблицу в AST подзапросом с фильтрами ограничений.

    Алиас исходной таблицы (или её имя, если алиаса нет) сохраняется на
    подзапросе — внешние ссылки ``alias.col`` остаются валидными. Значения
    подставляются строковыми литералами (экранирование sqlglot).

    Args:
        table: Узел exp.Table в AST (заменяется на месте).
        conditions: Список пар (колонка, разрешённые значения).
    """
    alias = table.alias_or_name
    inner = exp.Select(expressions=[exp.Star()]).from_(table.copy())
    for field, values in conditions:
        condition = exp.In(
            this=exp.Column(this=exp.to_identifier(field)),
            expressions=[exp.Literal.string(v) for v in values],
        )
        inner = inner.where(condition)
    table.replace(inner.subquery(alias))


async def apply_restrictions_filter(
    sql: str,
    *,
    scope: dict[str, list[str]],
    db_name: str,
    default_schema: str,
    registry,
    exclude_tables: frozenset[str] = frozenset(),
    dialect: str = "mysql",
) -> str:
    """Оборачивает таблицы с колонками-ограничениями в фильтр по scope.

    Для каждой ссылки на таблицу определяются колонки, присутствующие в
    её схеме (по реестру), и среди них — те, что заданы в scope: обёртка
    строится только по пересечению. Колонка, которой у таблицы нет, в
    фильтр не входит (таблица с другими колонками не блокируется).

    Args:
        sql: SQL-запрос (после валидатора/RBAC/сложности/LIMIT).
        scope: Ограничения пользователя {поле: [разрешённые значения]};
            пустой dict — no-op (полный доступ к данным).
        db_name: Имя БД из конфигурации (ключ реестра и пула).
        default_schema: Схема по умолчанию для коротких имён таблиц.
        registry: RestrictionsRegistry (проверка наличия колонок).
        exclude_tables: Множество qualified-имён «schema.table»
            (нижний регистр), исключаемых из фильтрации.
        dialect: Диалект sqlglot (по умолчанию mysql).

    Returns:
        Переписанный SQL (исходный, если фильтровать нечего).

    Raises:
        RestrictionsScopeError: SQL не парсится или реестр не смог
            проверить хотя бы одну таблицу — вызывающий обязан отклонить
            запрос (fail-closed), а не выполнять его без фильтра.
    """
    fields = _normalize_scope(scope)
    if not fields:
        # Ограничение не задано — доступен весь дата (no-op).
        return sql

    try:
        parsed = parse_one(sql, dialect=dialect)
    except Exception as e:
        raise RestrictionsScopeError(
            f"не удалось разобрать SQL для фильтра ограничений данных: {e}"
        ) from e
    if parsed is None:
        raise RestrictionsScopeError(
            "не удалось разобрать SQL для фильтра ограничений данных"
        )

    cte_names = _cte_names(parsed)
    excluded = {
        str(t).strip().lower() for t in exclude_tables if str(t).strip()
    }

    wrapped = 0
    for table in list(parsed.find_all(exp.Table)):
        tbl_name = (table.name or "").strip().lower()
        if not tbl_name:
            continue

        # Ссылка на CTE без схемы — не реальная таблица: не трогаем
        # (имя CTE может совпадать с именем фильтруемой таблицы).
        if not table.db and tbl_name in cte_names:
            continue

        schema_name = _table_schema(table, default_schema)
        qualified = f"{schema_name}.{tbl_name}" if schema_name else tbl_name
        if qualified in excluded or tbl_name in excluded:
            continue

        # Пересечение колонок таблицы и полей ограничений (порядок
        # фиксирован — детерминированный результат переписывания).
        conditions: list[tuple[str, list[str]]] = []
        for field in sorted(fields):
            has_column = await registry.has_column(
                db_name, schema_name, tbl_name, field,
            )
            if has_column is None:
                # Fail-closed: проверка невозможна — запрос не выполняем.
                raise RestrictionsScopeError(
                    f"не удалось проверить таблицу '{qualified}' на наличие "
                    f"колонки-ограничения '{field}' (реестр ограничений "
                    "недоступен). Запрос заблокирован; обратитесь "
                    "к администратору."
                )
            if has_column:
                conditions.append((field, fields[field]))

        if not conditions:
            continue

        _wrap_table(table, conditions)
        wrapped += 1

    if wrapped == 0:
        return sql

    logger.info(
        "Фильтр ограничений данных применён к %d таблиц(е/ам); поля: %s",
        wrapped, ", ".join(sorted(fields)),
    )
    return parsed.sql(dialect=dialect)
