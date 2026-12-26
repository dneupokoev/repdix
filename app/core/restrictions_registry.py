# app/core/restrictions_registry.py
dv_file_version = '261224.01'
"""Реестр таблиц с колонками-ограничениями (динамический, information_schema).

Зачем: фильтр ограничений данных (restrictions_guard) не привязан к
захардкоженному списку таблиц — он проверяет наличие в information_schema
колонок из scope ограничений пользователя (meta.restrictions) и оборачивает
только те таблицы, где такие колонки есть. Реестр кэширует ответы
«есть ли колонка» для троек (schema, table, column):

- полный рефреш одним запросом к information_schema.columns по всем полям
  из конфига (стартовое обращение + периодически по TTL
  ``restrictions_registry_ttl_sec``);
- при промахе кэша — точечный запрос по одной таблице/колонке (окна утечки
  нет: «неизвестно» ≠ «нет колонки»);
- проверка невозможна (ошибка БД, пустая схема/таблица/колонка) —
  возвращается None: вызывающий обязан отклонить запрос (fail-closed),
  а не пропускать.

Список полей для полного рефреша берётся из fields_getter (загрузчик
конфига restrictions_config). Точечные запросы работают с любым именем
колонки, поэтому реестр функционирует и при отсутствии файла конфига
(уже выданные scope пользователей продолжают применяться).

Хранение: в памяти процесса, отдельно на каждую БД (db_name). Реестр не
хранит данные — только метаданные схемы.
"""

import asyncio
import logging
import time
from collections.abc import Callable

logger = logging.getLogger(__name__)

# Полный рефреш: все тройки (schema, table, column) по настроенным полям.
_REFRESH_SQL = (
    "SELECT table_schema, table_name, column_name "
    "FROM information_schema.columns "
    "WHERE column_name IN ({placeholders})"
)

# Точечная проверка одной таблицы/колонки.
_POINT_SQL = (
    "SELECT 1 FROM information_schema.columns "
    "WHERE column_name = %s AND table_schema = %s AND table_name = %s "
    "LIMIT 1"
)


class RestrictionsRegistry:
    """Кэш «есть ли у таблицы колонка» по information_schema."""

    def __init__(
        self,
        db_manager,
        ttl_sec: int = 900,
        fields_getter: Callable[[], list[str]] | None = None,
    ) -> None:
        """Сохранить зависимости и настройки кэша.

        Args:
            db_manager: DBManager (источник пулов и execute_query).
            ttl_sec: TTL полного рефреша в секундах (не меньше 1).
            fields_getter: вызываемый объект, возвращающий список полей
                ограничений из конфига (restrictions_config.load_restrictions).
                Используется только полным рефрешем; None или пустой список —
                рефреш пропускается, точечные проверки работают как обычно.
        """
        self._db_manager = db_manager
        self._ttl_sec = max(1, int(ttl_sec))
        self._fields_getter = fields_getter
        # db_name → {(schema, table, column): bool}; ключи в нижнем регистре.
        self._flags: dict[str, dict[tuple[str, str, str], bool]] = {}
        # db_name → monotonic-время последнего полного рефреша.
        self._refreshed_at: dict[str, float] = {}
        # db_name → lock рефреша (protect от лавины одновременных refresh).
        self._locks: dict[str, asyncio.Lock] = {}

    # ------------------------------------------------------------------
    # Внутреннее
    # ------------------------------------------------------------------
    def _lock_for(self, db_name: str) -> asyncio.Lock:
        """Лок рефреша для БД (создаётся лениво)."""
        lock = self._locks.get(db_name)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[db_name] = lock
        return lock

    def _is_stale(self, db_name: str) -> bool:
        """Пора ли выполнять полный рефреш для БД."""
        refreshed_at = self._refreshed_at.get(db_name)
        if refreshed_at is None:
            return True
        return (time.monotonic() - refreshed_at) > self._ttl_sec

    def _configured_fields(self) -> list[str]:
        """Поля-ограничения из конфига (ошибка getter'а → пустой список)."""
        if self._fields_getter is None:
            return []
        try:
            fields = self._fields_getter()
        except Exception as e:
            logger.warning(
                "RestrictionsRegistry: fields_getter не сработал: %s", e,
            )
            return []
        return [str(f).strip() for f in (fields or []) if str(f).strip()]

    @staticmethod
    def _row_value(row: dict, key: str) -> str:
        """Значение колонки запроса из строки SSDictCursor (регистронезависимо)."""
        for k, v in row.items():
            if str(k).lower() == key:
                return str(v)
        return ""

    # ------------------------------------------------------------------
    # Публичный API
    # ------------------------------------------------------------------
    async def refresh(self, db_name: str) -> None:
        """Полный рефреш реестра БД по information_schema.

        При ошибке запроса старые данные сохраняются (ERROR в лог):
        устаревший реестр лучше пустого — точечные проверки продолжают
        работать, а новые таблицы всё равно обнаруживаются при промахе.
        """
        lock = self._lock_for(db_name)
        if lock.locked():
            # Рефреш уже идёт — второй вызов не ждёт и не дублирует запрос.
            return
        async with lock:
            fields = self._configured_fields()
            if not fields:
                # Преполнять нечем (конфиг пуст/отсутствует) — точечные
                # проверки отработают как обычно.
                self._refreshed_at[db_name] = time.monotonic()
                return
            placeholders = ", ".join(["%s"] * len(fields))
            sql = _REFRESH_SQL.format(placeholders=placeholders)
            try:
                rows = await self._db_manager.execute_query(
                    db_name, sql, tuple(fields),
                )
            except Exception as e:
                logger.error(
                    "RestrictionsRegistry.refresh(%s) failed: %s — использую старые данные",
                    db_name, e,
                )
                return

            flags: dict[tuple[str, str, str], bool] = {}
            for row in rows or []:
                schema = self._row_value(row, "table_schema").lower()
                table = self._row_value(row, "table_name").lower()
                column = self._row_value(row, "column_name").lower()
                if schema and table and column:
                    flags[(schema, table, column)] = True
            self._flags[db_name] = flags
            self._refreshed_at[db_name] = time.monotonic()
            logger.info(
                "RestrictionsRegistry.refresh(%s): троек (schema, table, "
                "column) — %d, поля: %s",
                db_name, len(flags), ", ".join(fields),
            )

    async def has_column(
        self, db_name: str, schema: str, table: str, column: str,
    ) -> bool | None:
        """Есть ли у таблицы указанная колонка.

        Args:
            db_name: Имя БД из конфигурации (ключ кэша и пула).
            schema: Схема таблицы (нижний регистр не важен).
            table: Имя таблицы.
            column: Имя колонки (поле ограничений).

        Returns:
            True/False — достоверный ответ (кэш или точечный запрос);
            None — проверить невозможно (пустые схема/таблица/колонка или
            ошибка БД): вызывающий обязан отклонить запрос (fail-closed).
        """
        if not schema or not table or not column:
            logger.error(
                "RestrictionsRegistry.has_column: пустая схема/таблица/колонка "
                "(db=%r, schema=%r, table=%r, column=%r) — проверка невозможна",
                db_name, schema, table, column,
            )
            return None

        key = (
            schema.strip().lower(),
            table.strip().lower(),
            column.strip().lower(),
        )

        # Периодический рефреш по TTL (неблокирующий: если рефреш уже
        # идёт — работаем по текущим данным).
        if self._is_stale(db_name):
            await self.refresh(db_name)

        # setdefault, а не get: без записи в _flags результат точечной
        # проверки ушёл бы во временный словарь и не кэшировался бы.
        flags = self._flags.setdefault(db_name, {})
        if key in flags:
            return flags[key]

        # Промах кэша — точечный запрос (без окна «неизвестно = пропуск»).
        try:
            rows = await self._db_manager.execute_query(
                db_name, _POINT_SQL, (key[2], key[0], key[1]),
            )
        except Exception as e:
            logger.error(
                "RestrictionsRegistry: точечная проверка %s.%s.%s failed: %s",
                key[0], key[1], key[2], e,
            )
            return None

        has = bool(rows)
        flags[key] = has
        return has
