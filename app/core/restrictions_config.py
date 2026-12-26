# app/core/restrictions_config.py
dv_file_version = '261225.03'
"""Локальный конфиг ограничений доступа (config/restrictions.yaml).

Единый источник истины о том, КАКИЕ поля данных можно ограничивать и
какие значения допустимы. Файл локальный (в .gitignore — в git не
попадает), в репозитории отслеживается только шаблон
``config/restrictions.yaml.example``.

Состав конфига:
- ``restrictions`` — список полей-ограничений (колонок БД): имя поля,
  описание (показывается в UI бота при выдаче прав) и допустимые
  значения (клавиатура выбора в боте);
- ``exclude_tables`` — таблицы-исключения из фильтрации
  (qualified «schema.table», нижний регистр) — страховка от false
  positive, если таблица с колонкой-ограничением не должна фильтроваться.

Загрузка с кэшем по mtime файла (горячий подхват без рестарта, как
config/models.yaml в llm_client). Файл отсутствует или не читается —
пустой конфиг: в UI бота поля-ограничения не показываются; уже выданные
meta.restrictions пользователей движок применяет (реестр проверяет
колонки в information_schema точечно, конфиг для этого не обязателен).
"""

import logging
import os
import threading

import yaml

logger = logging.getLogger(__name__)

# Путь к конфигу по умолчанию (относительный — от CWD проекта).
DEFAULT_CONFIG_PATH = "config/restrictions.yaml"


class RestrictionField:
    """Одно поле-ограничение: колонка БД + описание + допустимые значения.

    Attributes:
        field: Имя колонки в таблицах БД (точное, как в information_schema).
        description: Человекочитаемое описание — показывается в UI бота
            при выдаче/редактировании прав.
        values: Допустимые значения поля (клавиатура выбора в боте);
            пустой кортеж — у поля нет предустановленных значений.
    """

    __slots__ = ("field", "description", "values")

    def __init__(
        self,
        field: str,
        description: str = "",
        values: tuple[str, ...] = (),
    ) -> None:
        """Сохранить параметры поля-ограничения."""
        self.field = field
        self.description = description
        self.values = values

    def __repr__(self) -> str:  # pragma: no cover
        """Отладочное представление (значения не выводим — они длинные)."""
        return (
            f"RestrictionField(field={self.field!r}, "
            f"description={self.description!r}, values={len(self.values)})"
        )


class RestrictionsConfig:
    """Сводка ограничений: поля-ограничения + таблицы-исключения.

    Attributes:
        fields: Поля-ограничения в порядке объявления в конфиге.
        exclude_tables: Множество qualified-имён «schema.table»
            (нижний регистр), исключаемых из фильтрации.
    """

    __slots__ = ("fields", "exclude_tables")

    def __init__(
        self,
        fields: tuple[RestrictionField, ...] = (),
        exclude_tables: frozenset[str] = frozenset(),
    ) -> None:
        """Сохранить параметры конфига."""
        self.fields = fields
        self.exclude_tables = exclude_tables

    @property
    def is_empty(self) -> bool:
        """True — в конфиге нет ни одного поля-ограничения."""
        return not self.fields

    def field_names(self) -> list[str]:
        """Имена всех полей-ограничений (порядок из конфига)."""
        return [f.field for f in self.fields]

    def field_by_name(self, name: str) -> RestrictionField | None:
        """Поле-ограничение по имени колонки (None — не описано в конфиге)."""
        for f in self.fields:
            if f.field == name:
                return f
        return None


# ----------------------------------------------------------------------
# Кэш по mtime (поткокобезопасно: блокировка на перечитывание)
# ----------------------------------------------------------------------
_cache_lock = threading.Lock()
_cache_path: str = ""
_cache_mtime: float = -1.0
_cache_config: RestrictionsConfig | None = None


def _parse(data: object) -> RestrictionsConfig:
    """Разобрать YAML-структуру в RestrictionsConfig (пропуская мусор).

    Args:
        data: Результат yaml.safe_load (может быть чем угодно).

    Returns:
        Корректно разобранный конфиг; некорректные записи пропускаются
        с WARNING (одно битое поле не должно ломать остальные).
    """
    fields: list[RestrictionField] = []
    seen: set[str] = set()

    raw_fields = (data or {}).get("restrictions") if isinstance(data, dict) else None
    if raw_fields is None:
        raw_fields = []
    if not isinstance(raw_fields, list):
        logger.error("restrictions.yaml: ключ 'restrictions' должен быть списком")
        raw_fields = []

    for item in raw_fields:
        if not isinstance(item, dict):
            logger.warning("restrictions.yaml: запись ограничений не является картой — пропуск")
            continue
        name = str(item.get("field") or "").strip()
        if not name:
            logger.warning("restrictions.yaml: запись без поля 'field' — пропуск")
            continue
        if name in seen:
            logger.warning("restrictions.yaml: дубликат поля %r — пропуск", name)
            continue
        description = str(item.get("description") or "").strip()
        raw_values = item.get("values")
        values: tuple[str, ...] = ()
        if isinstance(raw_values, list):
            values = tuple(
                str(v).strip() for v in raw_values if str(v).strip()
            )
        seen.add(name)
        fields.append(
            RestrictionField(field=name, description=description, values=values)
        )

    exclude: set[str] = set()
    raw_exclude = (data or {}).get("exclude_tables") if isinstance(data, dict) else None
    if isinstance(raw_exclude, list):
        exclude = {
            str(t).strip().lower() for t in raw_exclude if str(t).strip()
        }
    elif raw_exclude is not None:
        logger.error("restrictions.yaml: ключ 'exclude_tables' должен быть списком")

    return RestrictionsConfig(
        fields=tuple(fields),
        exclude_tables=frozenset(exclude),
    )


def load_restrictions(path: str = DEFAULT_CONFIG_PATH) -> RestrictionsConfig:
    """Загрузить конфиг ограничений (или взять из кэша по mtime).

    Args:
        path: Путь к YAML-файлу (относительный — от CWD проекта).

    Returns:
        RestrictionsConfig. Пустой конфиг при отсутствии файла или
        ошибке чтения/парсинга (ERROR/WARNING в лог); предыдущий кэш
        при ошибке НЕ используется — битый конфиг должен быть виден
        как «полей нет», а не как «старые поля».
    """
    global _cache_path, _cache_mtime, _cache_config

    try:
        mtime = os.stat(path).st_mtime
    except OSError:
        # Файла нет — это штатный сценарий (ограничения не настраивались):
        # кэш не заполняем, на каждый вызов — пустой конфиг.
        return RestrictionsConfig()

    with _cache_lock:
        if (
            _cache_config is not None
            and _cache_path == path
            and _cache_mtime == mtime
        ):
            return _cache_config
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = yaml.safe_load(f)
        except OSError as e:
            logger.error("Не удалось прочитать %s: %s", path, e)
            return RestrictionsConfig()
        except yaml.YAMLError as e:
            logger.error("Ошибка парсинга %s: %s", path, e)
            return RestrictionsConfig()

        config = _parse(data)
        _cache_path = path
        _cache_mtime = mtime
        _cache_config = config
        logger.info(
            "restrictions.yaml загружен: полей — %d, исключений — %d",
            len(config.fields), len(config.exclude_tables),
        )
        return config
