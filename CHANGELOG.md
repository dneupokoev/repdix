# Changelog

## 2026-12-26

### Исправлено
- `env_sync.sh`: списки `SAFE_KEYS`/`PRIVATE_KEYS` заменены на ключи repdix (`TELEGRAM_TOKEN`, `DB_MAIN_HOST`,
  `DB_MAIN_PASSWORD`, `DB_REPDIX_HOST`, `DB_REPDIX_PASSWORD`, `LLM_TOOL_URL`, `LLM_TOOL_TOKEN`, `REDIS_HOST`,
  `REDIS_PASSWORD`,
  а также числовые/перечислимые настройки), поэтому проверка утечек снова сканирует реальные значения и проходит по
  отслеживаемым файлам и бандлу `for_docker/`; пути сканирования приведены к структуре проекта, `PROJECT_DIR` по
  умолчанию определяется от каталога скрипта.
- `env_sync.sh --write`: обновляет `.env.example` по существующему шаблону (комментарии сохраняются, безопасные
  значения остаются, недостающие ключи дописываются), синхронизирует `for_docker/.env.example` с корневым шаблоном
  и создаёт `for_docker/.env` копированием корневого `.env`, только если файла ещё нет (существующий prod-файл
  сохраняется).
- `README.md`: удалено известное ограничение §9.2 об унаследованных ключах `env_sync.sh`; добавлено описание
  проверки и `--write` в быстром старте и §8.2.

### Изменено
- Тексты `/help` (`config/help.md`) переписаны для пользователя: приветствие без технических терминов, примеры вопросов —
  естественные бизнес-запросы (продажи, выручка, лучший день недели, записи клиентов, точки роста) вместо инструкций
  про таблицы и схемы; убран абзац про несколько схем.
- Описания меню Telegram-команд и приветствия `/start` (`app/interfaces/telegram_adapter.py`), справка CLI
  (`app/interfaces/cli_adapter.py`) и описание `config/help.md` в `README.md` приведены к единому человеко-понятному стилю.

### Удалено
- `migrate_uid_schema.py` — разовая миграция `db_repdix` со старой схемы (`id AUTO_INCREMENT` +
  `turn_id`) на uid-схему отработала (все базы переведены); скрипт удалён из репозитория, при
  необходимости восстановим из истории git. Ссылки в `README.md`, `AGENTS.md`, `db_migrate.py`,
  docstring'ах `app/core/telemetry.py` и `tests/test_telemetry.py` переведены в прошедшее время;
  подсказка `_check_schema_current` (`app/core/telemetry.py`) сообщает о восстановлении скрипта
  из истории git.
- `migrate_faq_to_mysql.py` — разовый перенос FAQ-примеров из Redis (`repdix:faq`) в
  `db_repdix.faq_examples` отработал; код больше не читает ключ Redis (только упоминания в
  docstring'ах). Ссылки в `README.md`, `AGENTS.md` и `app/core/faq_store.py` переведены в
  прошедшее время.
- `docker_update.sh` — скрипт развёртывания (копировал бандл `for_docker/` + `app/` + `README.md` +
  `requirements.txt` в папку `docker/`): удалён, деплой выполняется напрямую из бандла `for_docker/`.
  Ссылки дочищены в `README.md` (быстрый старт, дерево файлов), `AGENTS.md`, `env_sync.sh` (SCAN_PATHS,
  шапка), `.env.example` / `for_docker/.env.example` (шапки), `for_docker/compose.yaml`,
  `for_docker/docker_build.sh`, `for_docker/.dockerignore` (комментарии) и `db_migrate.py` (docstring).
- `db_analysis_indexes.sql` — идемпотентные индексы аналитической БД `db_analysis`: удалён (индексы
  применены на проду); `README.md` §4.4 описывает ручное создание индексов (онлайн-DDL, проверка
  `EXPLAIN`).
- `tests/test_docker_update_runtime_config.py` — осиротевший тест удалённого `docker_update.sh`.

## 2026-12-25

### Добавлено
- Единая версия приложения `APP_VERSION` (`app/core/settings.py`, формат `YYMMDD.NN`) — отображается в Telegram (`/start`, `/settings`,
  `/help`) и в стартовом баннере CLI (`app/interfaces/telegram_adapter.py`, `app/interfaces/cli_adapter.py`, `app/core/engine.py`).
- Версия пишется в `audit.log` (метки старта/остановки `app/main.py`, ходы и SQL-аудит `app/core/engine.py`), в `logs/manual_sql.log`
  (`app/core/manual_sql_audit.py`) и в новые nullable-колонки `app_version VARCHAR(32) NULL` таблиц телеметрии `turns`, `turn_feedback`,
  `faq_actions`, `sql_errors` (`app/core/telemetry.py`, `app/core/faq_journal.py`, `app/core/feedback_store.py`, `app/core/sql_error_store.py`;
  NULL — история до введения колонки).
- Миграция `migrations/V002__app_version_columns.sql` — добавление колонок `app_version` в существующие таблицы телеметрии; тесты
  `tests/test_app_version.py`.
- Скрипт `db_analysis_indexes.sql` — идемпотентные онлайн-индексы для аналитических таблиц `db_analysis` (`pbi_appointments_nomenclature`:
  `center_name` + `appointment_date`, `appointment_date`, `month_label` + `center_name`, `appointment_year` + `appointment_month` + `center_name`,
  `year_week` + `center_name`; `pbi_not_recording_reasons_daily`: `reason_date`, `campaign_city`(64) + `reason_date`). До этого тяжёлые срезы по дате/центру
  шли полным сканом и упирались в лимит времени выполнения; README §4.4.

### Изменено
- Папка сборки переименована `docker/` → `for_docker/` по модели cmrtcast: `for_docker/` — бандл-исходник (`compose.yaml`, `docker_build.sh`, `.dockerignore`, `.env.example`, `dockerfiles/`, `.env`, `config/`), а `docker/` — генерируемая папка развёртывания.
- `docker_update.sh`: `DEST_DIR` — корень развёртывания; скрипт копирует содержимое бандлов `for_*` в `DEST_DIR/<имя>` (`for_docker/` → `docker/`), плюс `app/`, `README.md`, `requirements.txt`, с исключениями `EXCLUDE_NAMES` и `rsync`.
- `env_sync.sh`: `DOCKER_DIR` по умолчанию переведён на `for_docker/`, подсказки и сообщения обновлены.
- `for_docker/` и документация: обновлены комментарии путей в `compose.yaml`, `.dockerignore`, `docker_build.sh`, `dockerfiles/`, `.env.example`, а также `README.md`.

### Исправлено
- **Ограничения данных не применялись из-за потери выбора в UI и перезаписи `users.yaml` при релизе.**
  - `app/interfaces/telegram_adapter.py`: на экране выбора значений добавлена кнопка «💾 Сохранить»/«💾 Применить» (ранее выбор сохранялся только через возврат «Назад» на экран обзора и отдельное «Сохранить»; «Отмена» отбрасывала выбор). Кнопка «Назад» переименована в «◀ К полям», чтобы не выглядеть сохранением.
  - `app/core/user_manager.py`: `set_user_restrictions` пишет в лог факт сохранения/снятия ограничений (INFO) для диагностики прод-инцидентов.
  - `docker_update.sh`: runtime-файл `docker/config/users.yaml` (его пишет админ-панель бота) сохраняется при сборке и не перезаписывается шаблоном из `for_docker/`; остальные конфиги бандла обновляются как раньше.
  - Регрессионные тесты: `tests/test_engine_restrictions.py` (end-to-end scope из `users.yaml` в LLM-ветке и `/sql`), `tests/test_telegram_restrictions_ui.py` (сохранение/применение с экрана значений), `tests/test_docker_update_runtime_config.py` (сохранение runtime `users.yaml`).

## 2026-12-24

### Исправлено
- **Аудит проекта (код, тексты, документация):**
  - `app/core/restrictions_registry.py`: результаты точечных проверок
    `has_column` не кэшировались — `self._flags.get(db_name, {})` писал во
    временный словарь, и повторные проверки одной и той же колонки снова
    обращались к `information_schema`. Исправлено на `setdefault`.
  - `app/core/engine.py`: распознавание отказа LLM в итоговом ответе
    срабатывало только на «доступ запрещен» (без ё) — распространённое
    написание «доступ запрещён» через проверку не проходило. Маркеры
    собраны в `refusal_markers` с обоими написаниями. Регрессия:
    `tests/test_engine_refusal_marker.py` (5 тестов: оба написания,
    остальные маркеры и короткий отказ без замены).
  - `app/interfaces/telegram_adapter.py`: синхронная загрузка
    `config/roles.yaml` (`_load_roles`, без кэша) выполнялась внутри event
    loop в двух async-обработчиках (одобрение заявок, редактор ролей);
    вынесена в `asyncio.to_thread` — тот же приём, что у вызовов
    `UserManager`.
  - Документация: в примере README реальный Telegram ID заменён
    плейсхолдером `<admin_id>`; в `config/help.md` исправлена формулировка
    вводной фразы («вопросы на естественный язык» → «вопросы с естественного
    языка»); в README исправлены пропуск пробела (`None —fail-closed`) и
    команда запуска тестов (`pytest -v` → `pipenv run pytest -v`).

## 2026-12-23

### Добавлено
- **Универсальный слой ограничений доступа к данным** (`app/core/restrictions_config.py`,
  `app/core/restrictions_registry.py`, `app/core/restrictions_guard.py`,
  `app/core/engine.py`, `app/core/user_manager.py`, `app/main.py`,
  `config/restrictions.yaml.example`): ортогональный ролям механизм —
  ограничения действуют для **всех** пользователей, включая админов; поля
  ограничений (колонки БД), их описания и допустимые значения описаны в
  локальном конфиге `config/restrictions.yaml` (шаблон `restrictions.yaml.example`
  отслеживается git'ом, рабочий файл — в `.gitignore`), код и промпты не
  знают конкретных полей. Scope пользователя — `meta.restrictions`
  `{поле: [значения]}` в `users.yaml` (пусто/нет = полный доступ);
  `user_manager.approve_user(restrictions=)` (None не трогает, пустой dict
  снимает), `set_user_restrictions`, `get_restriction_scope`. Реестр
  (`restrictions_registry.py`) проверяет наличие колонок через
  `information_schema` (кэш + полный рефреш + точечные запросы, `None` при
  недоступности БД — fail-closed); гард (`restrictions_guard.py`) встраивает
  фильтр в SQL через AST sqlglot: подзапрос `(SELECT * FROM tbl WHERE col IN
  (...) AND ...) AS alias` на каждую таблицу со scope-колонками, покрывает
  JOIN/CTE/UNION/подзапросы, shadowing CTE и `exclude_tables` из конфига.
  Единая точка `_apply_restrictions_filter` в engine — **оба** пути SQL
  (LLM-ветка и ручной `/sql`) после auto-LIMIT до выполнения; при ошибке
  запрос блокируется (fail-closed), блок scope добавляется в системный
  промпт. При старте (`main.py::_warmup_restrictions`) — прогрев реестра и
  startup-lint scope пользователей с конфигом (WARNING о расхождениях).
  Тесты: `tests/test_restrictions_config.py`, `tests/test_restrictions_registry.py`,
  `tests/test_restrictions_guard.py`, `tests/test_engine_restrictions.py`,
  обновлён `tests/test_user_manager.py`.

### Добавлено
- **UI ограничений данных в Telegram-адаптере**
  (`app/interfaces/telegram_adapter.py`): шаг «🔒 Ограничения данных» в
  мастере одобрения заявки (`arole_restrictions` + вложенные `arole_r_*`:
  обзор полей с описаниями из конфига, выбор значений с пагинацией, сброс);
  `approve_user` получает `restrictions=` только после прохождения шага.
  Админ-панель `/users`: строка текущих ограничений в карточке и кнопка
  «Ограничения данных» (`adm_user_res_*`/`adm_res_*` — общий обработчик
  `_handle_res_choice` с мастером одобрения), сохранение в `users.yaml`.
  Уведомление админам и подтверждение одобрившему — опциональная строка
  ограничений (описания из `config/restrictions.yaml`, HTML-экранирование,
  кап 5 значений). Поля/описания/значения UI берёт только из конфига
  (`load_restrictions`), в коде не захардкожены; редактирование — только
  для env-админов. Тесты: `tests/test_telegram_restrictions_ui.py`
  (37 тестов: мастер одобрения, админ-панель, пагинация, сброс,
  совместимость FSM-состояний).

### Исправлено
- **Удаление пользователя в `/users` зацикливалось на подтверждении**
  (`app/interfaces/telegram_adapter.py`): ветка `adm_user_del_confirm_*`
  в диспетчере колбэков стояла после общего префикса `adm_user_del_` и
  была недостижима — подтверждение удаления повторно открывало экран
  удаления вместо выполнения. Ветка перенесена выше общего префикса.

### Добавлено
- **`/help` показывает только доступные пользователю команды** (`app/core/engine.py`,
  `config/help.md`): в help.md ограниченные команды помечены префиксами доступа
  `[admin]`/`[sql_executor]`/`[env-admin]`; `engine._filter_help_by_access` скрывает
  такие строки от пользователей без прав (админ видит всё, `sql_executor` — `/sql`
  без админских команд, обычный пользователь — только публичные), префиксы из
  выдачи снимаются. Без `user_manager` (отладка) — справка без фильтрации.
  Тесты: `tests/test_engine_help_access.py` (10 тестов: юнит-фильтр + интеграция
  `process_message("/help")` на реальном help.md).

### Добавлено
- **Уведомление админов об одобрении заявки** (`app/interfaces/telegram_adapter.py`):
  после одобрения заявки с ролями (кнопка «Применить» на экране выбора ролей,
  `arole_done`) все админы, кроме одобрившего, получают сообщение «кто кого
  одобрил и с какими ролями» (`_notify_admins_of_approval`; получатели —
  env-админы из `ADMIN_USERS` и пользователи с ролью `admin` в `users.yaml`;
  доставка fail-soft — ошибка у одного админа не мешает остальным).
  Тесты: `tests/test_telegram_approval_notify.py` (9 тестов: получатели,
  текст с HTML-экранированием, рассылка, интеграция `arole_done`).

### Изменено
- **Единая карта доступа к командам `COMMAND_ACCESS`** (`app/core/user_manager.py`,
  `app/core/engine.py`, `app/interfaces/telegram_adapter.py`, `config/help.md`):
  права на ограниченные команды собраны в один словарь «команда → кортеж ключей
  доступа» (OR-семантика — достаточно любого ключа: `admin` — `is_admin`,
  `env-admin` — `is_env_admin`, остальное — роль из `users.yaml`). Резолвер
  `command_allowed` используют и фильтр `/help` (`_filter_help_by_access`), и
  сами хэндлеры команд (`/sql`, `/faq`, `/feedback`, `/errors` — engine;
  `/users` — telegram-адаптер): разъезд между справкой и реальными проверками
  исключён. Маркеры `[admin]`/`[sql_executor]`/`[env-admin]` из help.md убраны —
  файл стал чистым текстом, фильтрация не зависит от оформления файла (одинаково
  работает и с устаревшими копиями). Выдача команде дополнительной роли —
  дописать ключ в кортеж; команд, которых нет в карте, — публичные. Fail-closed:
  без `user_manager` или при неизвестном ключе в карте доступ запрещён.
  Тесты: `tests/test_user_manager.py` (8 тестов `command_allowed`/карты),
  `tests/test_engine_help_access.py` (фильтр + интеграция, обновлены под
  схему без маркеров).
- **Промпты и не-секретные настройки вынесены в `app/core/settings.py`**
  (`app/core/engine.py`, `app/core/faq_store.py`): системный промпт,
  инструкции сжатия, контекстные инъекции (дата, резюме, память, последние
  SQL, FAQ-блок), описания инструментов, пороги гейтов контекста, оценка
  токенов, лимиты и словари подсказок собраны в Python-константы `PROMPTS`/
  `ENGINE`/`FAQ` одного модуля. Правка = правка файла и перезапуск процесса
  (горячего подхвата нет — сознательное решение). Секреты не переносились:
  токены/пароли остаются в `.env` (`${VAR}`-подстановка в `models.yaml`/
  `databases.yaml`). Константы в `engine.py`/`faq_store.py` сохранены как
  fallback-значения (отсутствующий ключ или неверный тип → default +
  WARNING); промпты — fail-fast (`KeyError` при отсутствии/пустом значении).
  Поведение бота не изменилось (значения совпадают с прежними литералами
  кода — реконструкция промптов байт-в-байт сверена). Тесты:
  `tests/test_settings.py` (15 тестов: getters/fallback, fail-fast,
  наличие всех читаемых кодом ключей `PROMPTS`, согласованность значений
  с fallback-константами кода).

### Исправлено
- **`/help` показывал недоступные пользователю команды при устаревшем help.md**
  (`app/core/engine.py`): фильтрация `_filter_help_by_access` зависела только от
  маркеров `[admin]`/`[sql_executor]`/`[env-admin]` в файле справки — в копиях
  help.md без маркеров (например, `docker/config/help.md` в контексте
  развёртывания) ограниченные команды (`/users`, `/sql`, `/faq`, `/feedback`,
  `/errors`) показывались всем. Фильтрация стала двухуровневой: добавлен
  авторитетный список ограниченных команд и требуемых прав
  (`_HELP_COMMAND_ACCESS`, регулярка упоминаний `_HELP_COMMAND_RE` строится из
  него) — строка, упоминающая ограниченную команду, скрывается у пользователя
  без прав даже без маркеров; маркеры по-прежнему поддерживаются и снимаются
  из выдачи. Поведение для help.md с маркерами не изменилось.
  Тесты: `tests/test_engine_help_access.py` (фильтрация help.md без маркеров:
  юнит-тесты + интеграция с подменой `_read_help_file`).
- **Аудит проекта (ошибки, тексты, соглашения):**
  - `app/core/engine.py`: в индекс меты для оценок 👍/👎 (`_remember_turn_meta`)
    пишется фактическое имя модели (`current_model_display`), как и в `turns.model`,
    а не алиас конфигурации; чтение `config/help.md`, `config/relations.yaml`
    и обращение к `UserManager` в горячем пути вынесены из event loop
    (`asyncio.to_thread`, sync-API сохранён асинхронными обёртками);
    комментарий цикла агента приведён к `AGENT_MAX_STEPS`;
  - `app/interfaces/telegram_adapter.py`: обращения к `UserManager` в async-обработчиках
    вынесены в `asyncio.to_thread`;
  - `app/core/uid_gen.py`: в docstring зафиксировано ограничение — пауза при
    переполнении инкремента вне лока (теоретическая гонка при >10**6 вызовов
    за 0,01 с); поведение не менялось;
  - `app/core/sql_complexity.py`: `RecursionError` при `sqlglot.parse_one`
    превращается в `SQLTooComplex` (fail-closed);
  - `app/core/user_manager.py`: hot-reload `users.yaml` срабатывает и при откате
    mtime (`!=` вместо `>`);
  - `app/core/db_manager.py`: уточнены docstring `get_db_type` и сообщение о
    неподдерживаемом типе (MariaDB — `type: mysql` + `is_mariadb: true`);
  - `app/core/technical_filter.py`: удалён неиспользуемый импорт `re`;
  - `app/core/settings.py`, `app/interfaces/telegram_adapter.py`: исправлены
    опечатки в комментарии и docstring.
  Тесты: `tests/test_sql_complexity.py`, `tests/test_feedback_store.py`,
  `tests/test_user_manager.py`.
- **Бот «терял» таблицы других схем в ходе диалога** (`app/core/engine.py`): после
  обсуждения темы A таблицы темы B исчезали из промпта модели — при совпадении
  хоть одной таблицы выводились только совпавшие, а детерминированная ветка
  «имя таблицы» искала только в схеме по умолчанию. Теперь:
  - блок «Доступные таблицы и поля» **всегда** содержит каталог всех имён
    таблиц, доступных пользователю, с группировкой по схемам (RBAC-фильтр);
    поля остаются динамическими (вопрос + последние 4 сообщения истории +
    последний SQL; ранее учитывались 3 последних SQL — это закрепляло прошлую
    тему диалога);
  - правила промпта переписаны: список таблиц полный, «нет в списке» = нет
    доступа (модель предлагает ближайшие доступные таблицы, а не утверждает,
    что таблицы «нет в базе»); добавлено правило поиска во всех схемах при
    смене темы;
  - детерминированная ветка поиска имени таблицы: принято qualified-имя
    `schema.table`, поиск по всем доступным схемам, RBAC-гейт (таблица
    существует, но доступа нет — отказ «⛔» вместо «не найдена» и без утечки
    структуры чужих таблиц), при ненахождении — предложение похожих доступных
    имён (`_suggest_similar_tables`);
  - базовый промпт перечисляет только схемы, доступные пользователю
    (RBAC-фильтр) — устранено противоречие с блоком таблиц;
  - блок последних SQL и подсказка по временным маркерам смягчены: контекст,
    а не ограничение темы.
  - Тесты: `tests/test_engine_schema_catalog.py`,
    `tests/test_engine_table_lookup.py` (11 тестов, регрессия сценария
    «выручка → ASR»).

## 2026-12-08

### Добавлено
- **Версионированные миграции схемы БД телеметрии: `db_migrate.py` + каталог
  `migrations/`.** Новые таблицы по-прежнему покрываются `CREATE TABLE IF
  NOT EXISTS` при `TelemetryStore.start()`, а изменения *существующих*
  таблиц (колонки/индексы через `ALTER`, SQL-бэкфиллы) получили
  controlled-путь между `db_repdix_dev` и боевой `db_repdix`: раньше они
  выполнялись руками, и прод отставал от dev без списка «что ещё не
  наложено». Теперь миграции — нумерованные SQL-файлы
  `migrations/VNNN__описание.sql` (Flyway-совместимые имена; заготовка —
  `db_migrate.py --new "описание"`), которые корневой скрипт `db_migrate.py`
  применяет по порядку, фиксируя историю в таблице `schema_migrations`
  (версия, описание, SHA-256 файла на момент применения, метка времени,
  полный текст миграции — аудит). Режимы: применение (по умолчанию),
  `--status`, `--dry-run` (SQL-скрипт ожидающих миграций на ревью прода),
  `--diff` (сверка схем dev и прода на одном сервере), `--mark-applied N`
  (для БД, где схема уже актуальна), `--db NAME` (переопределение целевой
  БД: применение на прод с dev-машины — `--db db_repdix`). Правила:
  только аддитивные, forward-only; применённые файлы не редактируются
  (checksum); DDL в MySQL не транзакционный — при сбое миграция не
  отмечается применённой. Baseline `V001__baseline.sql` — идемпотентный
  снимок текущих пяти таблиц телеметрии (на живых БД no-op). Бэкфиллы с
  Python-логикой остаются отдельными разовыми скриптами
  (`backfill_question_norm.py`).
  - `db_migrate.py` (новый корневой скрипт: сплиттер SQL-инструкций,
    планирование с проверкой checksum/порядка, режимы
    apply/status/dry-run/diff/new/mark-applied);
  - `migrations/V001__baseline.sql` (baseline: `turns`, `faq_examples`,
    `turn_feedback`, `faq_actions`, `sql_errors` — снимок DDL из
    `app/core/telemetry.py`);
  - `tests/test_db_migrate.py` (сплиттер, загрузка/планирование/checksum,
    применение через мок-соединение, отчёты status/dry-run/diff,
    end-to-end режимы `_run`, структура baseline);
  - `README.md` (§4.3), локальный `AGENTS.md`.
- **Автогенерация черновика миграции из сравнения схем: `db_migrate.py
  --generate [PROD_DB]`.** Ручное написание `ALTER` для аддитивных
  изменений заменено полуавтоматическим циклом: сравнение dev (A) и
  прода (B) на одном сервере (список таблиц — `information_schema`,
  определения — `SHOW CREATE TABLE`) и запись черновика
  `migrations/VNNN__schema_sync.sql`. Генерируются только аддитивные
  инструкции: новые таблицы (DDL dev с `IF NOT EXISTS`), новые колонки
  общих таблиц (определения дословно из `SHOW CREATE TABLE`), новые
  индексы (`CREATE [UNIQUE] INDEX`). БД при генерации не меняются; при
  недоступности DDL — ошибка (fail-closed). Не генерируемое (смены
  типов/DEFAULT, объекты только в B, PRIMARY KEY, деструктив) попадает
  в список «требует ручного внимания» в шапке черновика; UPDATE-
  бэкфиллы дописываются руками, черновик вычитывается перед применением
  (на dev версия фиксируется `--mark-applied`).
  - `db_migrate.py` (`build_sync_plan`, `_parse_create_table`,
    `fetch_create_tables`, `render_sync_migration`,
    `write_sync_migration`, режим `--generate` в `_run`);
  - `tests/test_db_migrate.py` (разбор `SHOW CREATE TABLE`, сравнение
    схем, рендер/нумерация черновика, валидация идентификаторов,
    end-to-end `_run --generate`);
  - `README.md` (§4.3), локальный `AGENTS.md`.

### Изменено
- **`env_sync.sh` упрощён: поддержка реликтов убрана — откат d150891.**
  `RELIC_MARKER`, `file_relic_keys`, `file_keys_minus_relics` удалены,
  сверка наборов ключей `.env`/`docker/.env` снова прямая (`file_keys`);
  поведение — как до d150891. Фильтрация больше не нужна: реликтовые
  ключи удалены из самих env-файлов (см. «Удалено» ниже). В d150891
  полезных правок, не связанных с реликтами, не было — откат полный.
  - `env_sync.sh`.
- **`.env` и `docker/.env` приведены к единой структуре.** Секции, порядок
  ключей внутри секций и тексты комментариев идентичны в обоих файлах
  (9 секций: основные настройки → Telegram → БД → LLM → Redis → SQL →
  Agent Loop и диалог → ограничения вывода (UX) → логирование); в
  `docker/.env` сохранено примечание о том, что это источник истины для
  деплоя, а значения — у каждого файла свои (расходятся намеренно ровно
  три ключа: `TELEGRAM_TOKEN`, `DB_REPDIX_NAME`, `REDIS_PASSWORD`).
  Файлы в `.gitignore` — правки локальные, в историю попадёт только факт
  унификации.
- **Прод-контекст сборки `docker/` актуализирован.** Артефакт `docker/app/`
  отставал на 10 дней (без `telemetry.py`, `uid_gen.py`, `faq_*.py`,
  `feedback_store.py`, `sql_error_store.py`) — сборка без обновления
  контекста утащила бы в прод старый код. Контекст пересобран
  `docker_update.sh` (сверено: `docker/app` побайтово == `app/`). Попутно:
  - `docker_update.sh` вычищен под repdix: убрано создание
    `static/`/`templates/` (наследие другого проекта); добавлены
    `set -euo pipefail`, `--help`/проверка аргументов; проверки
    вынесены в начало и стали пофайловыми (`compose.yaml`,
    `.dockerignore`, `dockerfiles/{app,redis}.dockerfile`,
    `dockerfiles/redis.conf`) + WARNING при отсутствии `docker/.env`;
    шаг chown удалён; чистка `__pycache__`/`*.pyc` оставлена и
    ограничена `app/` — рантайм-каталоги `logs/`, `data/`, `redis/`
    и `config/` не трогаются; копирование `README.md` в контекст
    сохранено (описание проекта нужно и в образе); добавлена
    справочная проверка состояния миграций БД телеметрии
    (`db_migrate.py --status`: read-only, сборку не блокирует, при
    недоступности БД — WARNING; миграции в контекст `docker/` не
    входят и применяются вручную из репозитория); в итоговом выводе
    — памятка по прод-миграциям: проверка/ревью/применение через
    `--db db_repdix`, примечание про идемпотентный baseline и
    `--mark-applied`;
  - `docker/.dockerignore` (новый): секреты (`.env*`), `config/`,
    `app_old/`, рантайм-каталоги и кэши исключены из build-контекста —
    не улетают демону при сборке, контекст не раздувается;
  - `docker/dockerfiles/app.dockerfile`: убраны `gcc`/`libpq-dev`
    (PostgreSQL/SQLite удалены из проекта, все зависимости — чистый
    Python), комментарий приведён в соответствие; `COPY README.md`
    сохранён;
  - `docker/docker_build.sh`: включён `DOCKER_BUILDKIT=0` (был
    закомментирован, активная строка противоречила шапке скрипта и
    `compose.yaml`: BuildKit игнорирует `network: host`, и `pip install`
    не достучится до github.com);
  - `README.md` (§ «Как попробовать за 5 минут»): исправлен quick-start —
    добавлен шаг `docker_update.sh` и оговорка, что `docker/config/` и
    `docker/dockerfiles/` в git не входят (из чистого клона
    `docker compose up --build` падал бы).

### Удалено
- **Реликтовые ключи `.env` и `docker/.env`: `SHOW_MODEL_IN_RESPONSE`,
  `LLM_ANALYSIS_URL`, `LLM_ANALYSIS_TOKEN`, `LLM_ANALYSIS_MODEL`,
  `PG_LOCAL_PASSWORD`.** Текущий код их не читает (проверено поиском по
  `app/`, корневым скриптам, `config/*.yaml`, `docker/compose.yaml`):
  «модель-аналитик» удалена из проекта — её функциональность покрыта
  `LLM_TOOL_*`; PostgreSQL удалён из проекта; `SHOW_MODEL_IN_RESPONSE`
  встречался только в старом артефакте сборки `docker/app_old/`. Из
  `.env` удалён блок «Не используется кодом — оставлено намеренно»
  целиком (заголовок-маркер + 5 ключей с комментариями), из
  `docker/.env` — разрозненные вхождения тех же ключей. Оба файла в
  `.gitignore` — правки локальные; в шаблонах `.env.example` /
  `docker/.env.example` реликтов никогда не было.

## 2026-12-07

### Добавлено
- **Журнал ошибок и таймаутов SQL-запросов (`db_repdix.sql_errors`) и команда
  `/errors [дней]`.** Прерывания по таймауту (серверный `MAX_EXECUTION_TIME`/
  `max_statement_time`, клиентский `wait_for`) и прочие ошибки `execute_query`
  раньше жили только в `audit.log` (ротируется) и в tool-сообщениях LLM: в
  запросной телеметрии их не было вовсе, и на вопрос «сколько таймаутов и
  где» приходилось грепать лог вручную. Теперь две `except`-ветки движка
  (agent loop и ручной `/sql`) пишут падения в append-only таблицу `sql_errors`
  (тот же пул телеметрии, `uid` из `uid_gen`): контекст — `turn_uid`,
  пользователь, шаг, целевая БД, источник (`llm`/`manual`), упавший SQL, тип
  ошибки (`timeout`/`db_error`/`other`) и длительность до прерывания. Запись
  fail-open (`log_sql_error`: ошибка БД → WARNING, основной сценарий не
  роняется). DDL аддитивный — вошёл в схемы `start()`, ALTER живых таблиц не
  требуется. Админ-отчёт `/errors [дней]` (read-only, без LLM) — счётчики по
  типам/БД/моделям и последние события с `turn_uid` для сверки с ходами.
  - `app/core/sql_error_store.py` (новый модуль: `log_sql_error`,
    `classify_sql_error`/`is_timeout_error`, `fetch_error_report`,
    `build_error_report`);
  - `app/core/telemetry.py` (`_SCHEMA_SQL_ERRORS` в `_SCHEMAS`, создаётся при
    `start()`);
  - `app/core/engine.py` (запись из `except`-веток agent loop и `/sql`,
    маршрутизация `/errors`, `_errors_report`);
  - `app/interfaces/telegram_adapter.py` (`/errors` в `SERVICE_COMMANDS`);
  - `config/help.md`, `README.md` (справка и описание модуля/команды);
  - `tests/test_sql_error_store.py` (запись/классификация/отчёт/DDL/
    интеграция с engine), `tests/test_telemetry.py` (расширение проверки
    DDL `start()` пятой таблицей).

### Изменено
- **`env_sync.sh` исключает реликтовый блок `.env` из сверки наборов ключей.** Блок
  «Не используется кодом — оставлено намеренно» (5 ключей: `SHOW_MODEL_IN_RESPONSE`,
  `LLM_ANALYSIS_URL/TOKEN/MODEL`, `PG_LOCAL_PASSWORD`) намеренно остаётся в `.env`, но в шаблонах
  не требуется — скрипт падал в FAIL «шаблон неполон» на этих ключах. Теперь набор реликтовых
  ключей извлекается из `.env` по маркеру-заголовку секции (`RELIC_MARKER`, посекционный
  awk-разбор — `file_relic_keys`) и вычитается из списков ключей обоих файлов при сверке
  (`file_keys_minus_relics`): `.env.example` покрывает все 40 не-реликтовых ключей (OK), FAIL по
  реликтам исчез без удаления самих ключей. Исключение симметрично: реликты в `docker/.env`
  (там маркерного блока нет) также исключаются из проверки «посторонние ключи» — иначе
  фильтрация только по `.env` дала бы новый WARNING. Поведение `--write` при существующем
  шаблоне согласовано (дописываются только не-реликтовые недостающие ключи). Списки
  `SAFE_KEYS`/`PRIVATE_KEYS` (унаследованы от другого проекта, фактически сканируют 0 ключей)
  не менялись — отдельная задача зафиксирована в README §9.2.
  - `env_sync.sh` (`RELIC_MARKER`, `file_relic_keys`, `file_keys_minus_relics`; комментарий
    назначения в шапке скрипта дополнен).
- **Мягкий кап числа строк вопросов группы в отчёте /faq (`_ITEMS_LIMIT`)**. Патологическая группа
  (тысячи одинаковых вопросов — результат зацикленного скрипта или ошибки) раздувала отчёт в тысячи
  строк → десятки частей `_split_long_text` → риск rate-limit Telegram и нечитаемый отчёт. Теперь в
  сообщении выводится не более `_ITEMS_LIMIT` (15) вопросов группы, остальные помечаются отметкой
  «…и ещё K» (K — точное число скрытых). Кап действует **только при формировании сообщения**:
  `rank_groups` сохраняет в данных группы полный список `items` (данные не теряются), счётчики
  журнала действий (`faq_actions`) и распределение размеров групп считаются по полным данным.
  Обоснование значения 15: читаемость (~18 строк на группу — отчёт топ-10 групп умещается примерно
  в 3-4 сообщения); типичный размер группы (1-5 ходов — практически все реальные группы умещаются
  в кап целиком); лимиты Telegram (сообщение ограничено 4096 символами, нарезку при превышении
  выполняет существующий `_split_long_text` адаптера — её поведение не изменилось).
  - `app/core/faq_report.py` (`_ITEMS_LIMIT`, `build_report`; → `261207.08`),
    `tests/test_faq_report.py` — 3 новых теста: кап вывода с точным K и скрытием хвоста; полные
    `items` в данных группы (формирование отчёта данные не изменяет); счётчики журнала и
    распределение размеров — по полным данным (→ `261207.10`).
- **Стартовая диагностика схемы `db_repdix` покрывает колонки нормализации** (по итогам ревью).
  `_check_schema_current` обнаруживал только отсутствие `uid` (старая схема `id AUTO_INCREMENT`);
  база, восстановленная из старого бэкапа uid-схемы, не имеет `question_norm`/`question_norm_ver`,
  и INSERT падал бы на каждом ходе — телеметрия деградировала бы тихо (писатель fail-soft даёт лишь
  WARNING на запись). Теперь при `start()` дополнительно проверяется наличие колонок нормализации
  (`information_schema`): при отсутствии ERROR явно перечисляет, каких колонок не хватает, и даёт
  точный `ALTER TABLE turns ADD COLUMN ...` (+ индекс `idx_turns_question_norm`, если отсутствует
  `question_norm`) и напоминание про `backfill_question_norm.py`. Решение не блокировать старт
  оставлено намеренно: телеметрия fail-soft по контракту, падение бота из-за схемы телеметрии
  хуже деградации наблюдаемости; состояние не тихое — явный ERROR при старте + WARNING писателя.
  - `app/core/telemetry.py` (`_check_schema_current`, `_SCHEMA_REQUIRED_COLUMNS`,
    `_MIGRATION_CHECK_COLUMNS`, `_ADD_COLUMN_HINTS`; → `261207.15`),
    `tests/test_telemetry.py` — 3 новых теста: нет `uid` → подсказка миграции (без второго ERROR);
    нет колонок нормализации → ERROR с именами колонок, `ALTER TABLE` и бэкфиллом; актуальная схема
    → тишина (→ `261207.14`).
- **Подавление повторяющихся WARNING писателя телеметрии при одинаковых ошибках INSERT** (доработка по
  итогам проверки пункта выше). Обоснование warn-only опиралось на то, что WARNING писателя
  поднимается на каждом упавшем INSERT — но при всплеске ходов (или батчевом прогоне) это
  сотни-тысячи WARNING подряд, которые забивают лог и утопляют сам сигнал (обратный эффект). Теперь
  ошибки `_write_loop` проходят через лимитер `_WriteErrorLimiter`: первая ошибка серии — подробный
  WARNING как раньше; повторы той же ошибки (тип + текст) подавляются, раз
  `_WRITE_ERROR_WINDOW_SEC` (300 с) пишется сводный WARNING «та же ошибка повторилась N раз за
  последние M мин»; после успешной записи состояние сбрасывается — следующая серия снова начинается
  с подробного WARNING, другая ошибка считается новой серией. Fail-soft контракт не изменён:
  ошибка INSERT по-прежнему не роняет писатель и не блокирует горячий путь `log_turn` (лимитер
  вызывается только в ветке except писателя, часы внедряемы для тестов). `_check_schema_current`
  не менялась.
  - `app/core/telemetry.py` (`_WriteErrorLimiter`, `_WRITE_ERROR_WINDOW_SEC`; → `261207.16`),
    `tests/test_telemetry.py` — 5 новых тестов: серия одинаковых ошибок → один подробный WARNING +
    сводка по истечении окна (с числом и длительностью); сброс после успешной записи и при смене
    ошибки; интеграционно через `_write_loop`: 10 одинаковых ошибок → один WARNING, серия с
    успешной записью посередине → два подробных WARNING (→ `261207.15`).
- **Сводка дедупликации WARNING писателя несёт накопительный контекст серии** (доработка по итогам
  проверки дедупликации выше). Оконная формулировка «повторилась N раз за последние M мин» теряла
  масштаб: оператор не видел, длится ли серия 5 минут или 5 часов, а при редкой ошибке (раз в
  6 минут) каждая сводка выглядела как «1 раз» — шум, а не сигнал. Формулировка сводки уточнена:
  «та же ошибка повторилась: N раз за последние M мин, всего за серию — K раз, серия длится D»
  (N — повторы с последнего лога, K — накопительно с первой ошибки серии, D — длительность серии
  от первой ошибки; числительные — `_plural`, длительность — `_format_duration` с порогом часов).
  Накопительный контекст виден при любом числе повторов за окно, включая одиночный. Сброс после
  успешной записи и при смене ключа — как раньше (накопительный счётчик и время начала серии
  обнуляются). Fail-soft контракт, горячий путь `log_turn` и `_check_schema_current` не изменены;
  часы остаются внедряемыми (`clock`).
  - `app/core/telemetry.py` (`_WriteErrorLimiter.note/reset`, `_plural`, `_format_duration`;
    → `261207.17`), `tests/test_telemetry.py` — обновлены 2 теста и добавлены 3: серия из
    нескольких окон (накопительный счётчик и длительность во второй сводке), редкая ошибка
    (1 повтор за окно — сводка с накопительным контекстом), сброс (счётчик и длительность
    начинаются заново), формы числительных и формат длительности (→ `261207.16`).
- **Схема `db_repdix` переведена на uid-ключи (refactor):** во всех трёх таблицах (`turns`, `faq_examples`,
  `turn_feedback`) суррогатный `id AUTO_INCREMENT` заменён на `uid BIGINT UNSIGNED` — PRIMARY KEY из
  `app/core/uid_gen.py`. `turns.uid` одновременно является идентификатором хода (заменяет `turn_id VARCHAR(32)`:
  сквозная связь `audit.log` ↔ телеметрия ↔ оценки); `turn_feedback.turn_uid` — ссылка на `turns.uid`
  (UNIQUE `(turn_uid, user_id)`; `NULL` — осиротевшие оценки, комментарии сохраняются). Живые данные перенесены
  разовым скриптом `migrate_uid_schema.py` (копия `*_new` с uid из метки времени строки → атомарный
  `RENAME TABLE`; старые таблицы сохранены как `*_old`, `--dry-run` для отчёта); при `TelemetryStore.start()` —
  только диагностика устаревшей схемы (`_check_schema_current`: ERROR + подсказка), без `ALTER TABLE`.
  - `app/core/telemetry.py` (DDL трёх таблиц, `_check_schema_current`, `_prepare` с фолбэк-генерацией uid;
    → `261207.08`), `app/core/engine.py` (`state.current_turn_uid`, audit JSON `turn_uid`,
    `_turn_meta_index: OrderedDict[int, dict]`; → `261207.11`), `app/core/feedback_store.py`
    (`save_rating(turn_uid=...)`, `save_comment`/`fetch_turn_meta` по `turns.uid`; → `261207.02`),
    `app/core/faq_store.py` (ключи записей — `uid`, INSERT с `uid_gen`; → `261207.03`),
    `app/core/session.py` (`current_turn_uid: int`; → `261207.05`),
    `app/interfaces/telegram_adapter.py` (callback'и `rate_{user}_{turn_uid}_{up|down}`, FSM
    `feedback_turn_uid: int`; → `261207.05`).
  - `migrate_uid_schema.py` (новый, `261207.01`): миграция живых данных с `*_old`-бэкапом, идемпотентна.
  - `tests/test_telemetry.py` (→ `261207.07`), `tests/test_feedback_store.py` (→ `261207.02`),
    `tests/test_faq_store.py` (→ `261207.03`), `tests/test_faq_report.py` (→ `261207.04`) — под новый контракт;
    `README.md` — §§3.1, 3.2, 10 (uid-схема, `turn_uid`, скрипт миграции).

### Исправлено
- **В `turns.model` писался алиас конфигурации вместо имени реальной модели.** Телеметрия записывала ключ из `config/models.yaml`
  (`tool_calling_model`), а не фактическое имя модели, отправляемое в API (`model_name`), — по строкам хода было не разобрать,
  какая именно модель работала. Теперь движок резолвит алиас в фактическое имя (`LLMClient.get_model_display`: карта
  алиас → `model_name` строится при загрузке конфига и обновляется hot-reload вместе с `context_length`); для командных ходов
  и при нерезолвимом имени пишется алиас (`algorithm (command)` — fail-soft, ход не роняется). Новое поле
  `SessionState.current_model_display` сбрасывается в начале каждого хода (`process_message`), заполняется на LLM-ветке
  и в `/compact`; `_log_audit` пишет в телеметрию `current_model_display or last_model_used`. COMMENT колонки
  `turns.model` в DDL обновлён (для уже существующих баз — через `ALTER TABLE ... MODIFY COLUMN`, метаданные).
  - `app/core/llm_client.py` (`_model_display_names`, `get_model_display`; → `261207.02`),
    `app/core/session.py` (`current_model_display`; → `261207.06`),
    `app/core/engine.py` (`_display_model`, сброс/заполнение в ходах, `_log_audit`; → `261207.12`),
    `app/core/telemetry.py` (DDL COMMENT `turns.model`; → `261207.09`);
    `tests/test_llm_client.py`, `tests/test_telemetry.py` — новые тесты резолва и записи;
    `README.md` — описание строки `turns` (§3).
- **Двойная инъекция и деградация резюме.** Резюме живёт только в `state.summary`: auto-compact и `/compact` больше не кладут system-сообщение с резюме в
  историю (раньше текст ехал в промпт дважды, а при следующем сжатии сжимался заново — «резюме резюме»). При повторном сжатии прежнее резюме обновляется, а
  не сжимается повторно; устаревшие `system`-сообщения в истории (легаси-дампы Redis) не отправляются в промпт.
  - `app/core/engine.py` — гейт, `_compact_history`, `/compact`; `dv_file_version` → `261207.01`.
- **Расхождение оценок токенов.** Гейт 60/80% и `/tokens` считают токены единой оценкой (`_estimate_tokens`, chars // 3; `/tokens` раньше делил на 4, а гейт
  считал всю историю). Гейт считает только срез, реально уходящий в промпт (хвост `MAX_HISTORY` без system), с фиксированной надбавкой за изображение
  (~1200 токенов); `/tokens` дополнительно показывает размер последнего промпта.
  - `app/core/engine.py` — константы `_CHARS_PER_TOKEN`/`_IMAGE_TOKENS_ESTIMATE`, гейт, `/tokens`; `app/core/session.py` — `last_prompt_tokens`;
    `dv_file_version` → `261207.01`.
- **`{timeout}` в `init_statements` не подставлялся** (README обещал подстановку `SQL_QUERY_TIMEOUT`).
  - `app/core/db_manager.py` — подстановка при построении `init_stmts`; `dv_file_version` → `261207.01`.
- **Дефолт `STATUS_MIN_INTERVAL_SEC` 19 → 10** — приведение к README (значение 19 попало в код посторонним коммитом `acc5bea` без основания).
  - `app/interfaces/telegram_adapter.py`; `dv_file_version` → `261207.01`.

### Добавлено
- **Автотесты ручного бэкфилла `turns.question_norm`** (по итогам ревью). Идемпотентность и
  сходимость `backfill_question_norm.py` держались только на SQL и комментариях — регрессия в
  `WHERE` молча сломала бы сходимость. Новые тесты фиксируют контракт: устаревшие строки получают
  ключ `question_norm_key` и текущую версию (ключ пересчитывается, а не наследуется); строки с
  актуальной версией не трогаются; пустой вопрос → ключ NULL + текущая версия и повторным прогоном
  пропускается; повторный полный прогон — ни одного UPDATE, данные не меняются (no-op); `--dry-run`
  без записи; `--batch-size` обрабатывает все строки; телеметрия выключена → код возврата 1.
  - `tests/test_backfill_question_norm.py` (новый, 6 тестов; `TelemetryStore` скрипта заменён
    in-memory таблицей `turns`, `.env` не читается).
- **Наблюдаемость матчинга входящего вопроса: контекст матча для журнала.** Логика матчинга не менялась:
  только лексический overlap coefficient с порогом 0.5 (эмбеддинги не добавлялись — на малой выборке overlap
  точнее и интерпретируемее), источник инжекта в промпт тот же (`find_similar_faq`). Ядро оценки вынесено в
  общее приватное `_scored_matches` (`app/core/faq_store.py`, → `261207.04`): и подбор для инжекта, и новый
  `describe_faq_matches` используют его — поведение подбора идентично (те же пары, тот же порядок, тот же порог).
  `describe_faq_matches` отдаёт те же пары с полным контекстом матча для журнала `faq_actions`
  (`match_miss`/`match_false_positive`): `entry` (кандидат: question/uid), `overlap`, `threshold`,
  нормализованные ключи входящего вопроса и кандидата — через существующий `question_norm_key`
  (`faq_report.py`, без дублирования нормализации). Точек вызова в текущем UX нет: подтверждений матчинга
  не существует, подбор используется только для инъекции примеров в промпт — хелпер готов к подключению
  разметки; перечень недостающих точек обновлён в docstring `faq_journal.py` (→ `261207.02`). Нюанс: пары
  ниже порога в подбор не попадают — точке `match_miss` понадобится уметь оценивать произвольную пару.
  `tests/test_faq_store.py` (→ `261207.04`) — тесты пар/порядка/контекста и краевых случаев.
- **Отчёт `/faq` как инструмент наблюдения.** Помимо топ-N групп отчёт содержит: счётчики журнала действий за
  период (`faq_actions` GROUP BY action — одобрения/объединения/разъединения/промахи матчинга/ложные срабатывания;
  `fetch_action_counts`, fail-soft: ошибка чтения → отметка «данные недоступны», отчёт не роняется); распределение
  размеров групп по всем группам периода (одиночные/2/3+, с числом вопросов в каждой категории) и для каждой
  показанной группы полный список исходных вопросов с идентификаторами хода (`turns.uid`) — наблюдение, хватает ли
  нормализации (какие варианты свалились в одну группу). Вопросы визуально обрезаются (`_QUESTION_LIMIT` = 60
  символов), но список не сокращается — данные не теряются; при переполнении сообщения используется существующая
  разбивка адаптера `_split_long_text` (новых команд/экранов не введено). Метка «доля approve без ручной правки
  представителя» явно помечена как недоступная: ручной правки представителя в текущем UX нет, сигнал не собирается.
  Логика группировки не менялась (`rank_groups` лишь дополняет каждую группу списком `items`: question/uid/ts, от
  свежих к старым); `fetch_question_rows` читает также `turns.uid`.
  (`app/core/faq_report.py`, → `261207.07`; `app/core/engine.py`, → `261207.19`: `_faq_report` запрашивает счётчики
  журнала и передаёт их в `build_report`); `tests/test_faq_report.py` (→ `261207.09`) — тесты счётчиков,
  распределения, списков вопросов и fail-soft журнала.
- **Журнал действий по /faq и разметка матчинга: таблица `db_repdix.faq_actions`.** Метки «какие пары
  люди считают похожими» — единственный сигнал, который нельзя восстановить задним числом: они рождаются
  только в момент действия админа. Четвёртая таблица схемы `db_repdix` (создаётся `TelemetryStore.start()`;
  DDL — `app/core/telemetry.py`, → `261207.14`): `approve` (одобрение группы), `merge`/`split` (ручное
  объединение/разъединение групп), `match_miss` (промах лексического матчинга: overlap ниже порога, но
  вопрос тот же), `match_false_positive` (ложное срабатывание: overlap выше порога, но вопрос другой);
  контекст — текст вопроса + `question_norm`, номер группы, `turn_uid`, для матчинга — кандидат
  (`candidate_question`/`candidate_uid`) и значения `overlap`/`threshold`, произвольный `details` (JSON).
  Запись — хелпер `log_faq_action` (`app/core/faq_journal.py`, → `261207.01`): fail-open для аналитики
  (ошибка БД — WARNING + False, основной сценарий не роняется). Встроено в `/faq approve`
  (`app/core/engine.py`, → `261207.18`): успешное одобрение (добавление/обновление) пишется в журнал.
  Логика группировки и overlap не менялись; новых экранов/кнопок не добавлялось. Точки вызова для ручных
  merge/split и подтверждений матчинга в текущем UX отсутствуют — хелпер готов, вызовы подключатся при
  появлении команд (перечислены в docstring `faq_journal.py`). На живых БД (`db_repdix`, `db_repdix_dev`)
  таблица создана, запись проверена smoke-тестом.
- **Версионирование нормализации и дешёвая агрегация по нормализованному тексту.** Правила `normalize_question`
  зафиксированы версией `NORMALIZATION_VERSION` (`app/core/faq_report.py`, → `261207.06`; версия выводится в заголовке
  отчёта `/faq`). При записи хода движок сохраняет рядом с вопросом стабильный ключ `question_norm`
  (sha256-хеш нормализованного текста, `question_norm_key` — та же функция нормализации, без дублирования) и версию
  `question_norm_ver` (`app/core/engine.py`, → `261207.17`); телеметрия пишет колонки `turns.question_norm` (CHAR(64),
  индекс `idx_turns_question_norm`) и `turns.question_norm_ver` (SMALLINT UNSIGNED) (`app/core/telemetry.py`, →
  `261207.13`). Читатели (`rank_groups`/`build_report`) не изменились: нормализация по-прежнему считается на лету.
  Старые строки запись не блокируют (NULL-колонки): их догоняет ручной идемпотентный батчевый скрипт
  `backfill_question_norm.py` (корень репозитория, `--batch-size`/`--dry-run`; после повышения версии повторный
  запуск пересчитывает строки по новым правилам); автоматического бэкфилла при старте нет, `faq_examples` не
  затрагивается. На живых БД (`db_repdix`, `db_repdix_dev`) выполнен
  `ALTER TABLE turns ADD COLUMN question_norm ... AFTER question` + индекс (на dev забэкфиллено 7 строк, повторный
  прогон — no-op; у прода истории нет).
- **Идентификатор бота в телеметрии: колонка `turns.bot_id` (VARCHAR(64) NULL).** При нескольких Telegram-ботах, пишущих
  в общую БД `db_repdix`, хода было неотличимо, какому боту пользователь написал. Адаптер при `start()` получает
  `@username` бота через `getMe()` (fail-soft: при временном сбое сети повтор не чаще раза в 60 с на последующих
  сообщениях, до успеха `bot_id` NULL) и проставляет его в
  `ChatMessage.bot_id` (`app/interfaces/base.py`, → `261207.03`; `app/interfaces/telegram_adapter.py`, → `261207.08`);
  движок прокидывает в `audit.log` и запись хода (`app/core/engine.py`, → `261207.16`), телеметрия — в `turns.bot_id`
  между `platform` и `model` (`app/core/telemetry.py`, → `261207.12`). Две оси источника вместо одной: `platform` — тип
  канала (низкая кардинальность, не разрастается), `bot_id` — инстанс внутри канала (для CLI NULL). На живых БД
  (`db_repdix`, `db_repdix_dev`) выполнен `ALTER TABLE turns ADD COLUMN bot_id ... AFTER platform` (у истории NULL).
- **Источник хода в телеметрии: колонка `turns.platform` (VARCHAR(16) NULL).** Раньше CLI-адаптер с числовым `CLI_USER_ID` был
  неотличим от Telegram в аналитике. Адаптеры явно указывают платформу в `ChatMessage.platform` (`app/interfaces/base.py`,
  → `261207.02`; `telegram`/`cli`; по умолчанию `unknown` — синтетические сообщения в тестах), движок прокидывает её в
  `audit.log` и запись хода (`app/core/engine.py`, → `261207.15`), телеметрия пишет в `turns.platform` между `chat_id` и
  `model` (`app/core/telemetry.py`, → `261207.11`). Тип `user_id`/`chat_id` оставлен BIGINT осознанно: ядро уже
  платформенно-независимо (строковые ID в `ChatMessage`), при появлении мессенджера со строковыми ID правка локальна
  (ALTER + снятие числового guard), а не «всё переписывать». На живых БД (`db_repdix`, `db_repdix_dev`) выполнен
  `ALTER TABLE turns ADD COLUMN platform ... AFTER chat_id` (NULL у истории); `migrate_uid_schema.py` перенесённым
  строкам NULL оставляет.
- **Переносимый генератор 18-значных uid (`app/core/uid_gen.py`, новый, `261207.01`):** целое число = unix-время в 1/100
  секунды (12 цифр, заворот по модулю 10**12) + инкремент в оперативной памяти (6 цифр: начинается с 0 при каждом запуске
  процесса, при переполнении обнуляется с паузой 1/100 с). Синхронный вызов (`generate(_sync=True)` → int) и асинхронный
  (`await generate()` в работающем loop → Task). Один файл, только стандартная библиотека — легко переносится в другие
  проекты (аналог `libdixpy/uuid_bigint_incr.py` с исправленными дефектами: единый `threading.Lock` на синхронный и
  асинхронный пути, пауза переполнения через `asyncio.sleep` без блокировки event loop, отсутствие привязки к первому
  event loop, защита от отката часов (NTP)). С `turn_id` не связан (там `uuid4().hex[:8]` — другой контракт).
  - `tests/test_uid_gen.py` (новые, 13 тестов): формат, уникальность/монотонность серии, переполнение инкремента,
    смешанные вызовы из потоков и корутин, откат часов, независимость экземпляров.
- **Оценка ответов бота пользователями (👍/👎 + комментарий):** под итоговым аналитическим ответом LLM-ветки появляются Inline-кнопки «👍 / 👎»
  (Telegram); после оценки клавиатура заменяется на «✅ Оценено» + «💬 Комментарий» — комментарий вводится FSM-сообщением (отмена: `/stop` или любая
  команда). Оценки хранятся в новой таблице `db_repdix.turn_feedback` (`app/core/feedback_store.py`): `save_rating` — UPSERT по `(turn_id, user_id)`
  (повторная оценка перезаписывает `rating`, комментарий сохраняется), `save_comment` — комментарий к существующей оценке; `model`/`question_preview`
  дублируются в строку оценки («краткое саммари») — аналитика качества и разрез по моделям без JOIN. Оценка только автором вопроса (мета хода — из
  in-memory индекса engine `_turn_meta_index`, фолбэк — таблица `turns`); все операции fail-soft. DDL `turn_feedback` и колонка `turns.turn_id`
  (`KEY idx_turns_turn_id`) создаются при `TelemetryStore.start()`; для существующих баз — идемпотентная миграция (`information_schema.COLUMNS` +
  `ALTER TABLE`), `turn_id` теперь пишется в `turns` (ключ связи хода с `audit.log` и оценками). Админ-отчёт `/feedback [дней]` (по умолчанию 30):
  всего оценок, доля плохих, разрез по моделям с флагом «⚠» (доля 👎 ≥25% при выборке ≥3), последние 👎 с комментариями.
  - `app/core/feedback_store.py` (новый, `261207.01`), `app/core/telemetry.py` (DDL + миграция `turn_id`; → `261207.07`),
    `app/core/engine.py` (кнопки, `rate_turn`/`save_feedback_comment`/`_feedback_report`, `/feedback`; → `261207.10`),
    `app/interfaces/telegram_adapter.py` (callback'и `rate_*`/`rated_*`/`fb_comment_*`, `FeedbackState`, отмена комментария по `/stop`; → `261207.04`),
    `config/help.md`, `README.md`, `tests/test_feedback_store.py` (новый, 31 тест), `tests/test_telemetry.py` (новый контракт `turns.turn_id`).
- **Курируемые FAQ-примеры перенесены из Redis в MySQL (`db_repdix.faq_examples`):** ключ `repdix:faq`
  заменён таблицей в той же БД, что и телеметрия — курируемые данные больше не гибнут от политики вытеснения памяти Redis
  (после переноса в Redis остаются только TTL-кэши сессий). `TelemetryStore.start()` создаёт теперь **обе** таблицы схемы
  (`_SCHEMAS`: `turns` + `faq_examples`, с `COMMENT`-описаниями колонок). CRUD — `app/core/faq_store.py`:
  `load_faq_entries(pool)`/`save_faq_entries(pool, entries)` (запись — одна транзакция DELETE + INSERT, при сбое rollback;
  ключи записей сохранены от Redis-версии + `id`); чистые `make_faq_entry`/`find_similar_faq` без изменений.
  `/faq approve/list/drop` и инъекция в промпт работают через `telemetry.pool` вместо `cache_manager`; `/faq list` при
  выключенной телеметрии явно сообщает об этом. Разовый импорт из Redis — `migrate_faq_to_mysql.py` (идемпотентный:
  дедуп по `normalize_question`, ключ Redis удаляется только после успешной записи в БД). На стороне деплоя (вне git):
  `docker/dockerfiles/redis.conf` — `maxmemory-policy` `allkeys-lru` → `volatile-lru`.
  - `app/core/faq_store.py` (переписан, `261207.02`), `app/core/telemetry.py` (`_SCHEMAS`: DDL `faq_examples`; → `261207.06`),
    `app/core/engine.py` (FAQ → `telemetry.pool`; → `261207.07`), `app/core/faq_report.py` (docstring; → `261207.04`),
    `migrate_faq_to_mysql.py` (новый), `tests/test_faq_store.py` (мок-пул aiomysql),
    `tests/test_faq_report.py` (in-memory `faq_examples`), `tests/test_telemetry.py` (две DDL в `start()`).
- **Внутренняя телеметрия перенесена на MySQL (схема `db_repdix`):** таблица `turns` живёт в отдельной БД repdix (сервер телеметрии/настроек/логов),
  подключение — отдельный пул aiomysql из env `DB_REPDIX_HOST/USER/PASSWORD/PORT/NAME` (образец — как у `DB_MAIN_*`; `TELEMETRY_DB_PATH` и
  `data/telemetry.db` убраны). DDL (`CREATE TABLE IF NOT EXISTS`) создаётся кодом при `start()`; `user_id`/`chat_id` — BIGINT (конвертация
  `str → int` на границе записи, нечисловой ID — ход пропускается с WARNING), `ts` — DATETIME(6) (ISO-строка → datetime при записи, обратно —
  при чтении, контракт строк отчётов не меняется), текстовые поля обрезаются до размеров колонок; `turn_id` не персистится (write-only, связь с
  `audit.log` — по `ts` + `user_id`). Публичный API `TelemetryStore` сохранён (`start`/`close`/`log_turn`/`enabled`), добавлено свойство `pool`
  для чтений `/faq`: `fetch_question_rows(pool, days)` теперь асинхронная (убран `asyncio.to_thread`), гейт `/faq` — по `telemetry.enabled`.
  Fail-soft сохранён: без конфигурации/подключения телеметрия выключена с WARNING, бот работает. Запись — очередь + фоновый асинхронный писатель.
  Таблица и колонки снабжены `COMMENT`-описаниями (документация схемы в самой БД, видна в DBeaver / `SHOW CREATE TABLE`).
  В таблице хранятся **полные тексты вопроса и ответа** (`question`/`answer`, MEDIUMTEXT, общий кап `_TEXT_LIMIT`) — таблица самодостаточна для
  внешних приложений (DBeaver и т.п.); превью вопроса (≤500 симв.) и `audit.log` сохранены как есть.
  - `app/core/telemetry.py` (переписан, `261207.05`), `app/core/faq_report.py` (асинхронное чтение, `261207.03`), `app/core/engine.py` (→ `261207.06`),
    `app/main.py` (→ `261207.02`), `.env.example` (блок `DB_REPDIX_*`, удалён `TELEMETRY_DB_PATH`),
    `tests/test_telemetry.py` и `tests/test_faq_report.py` (перенесены на моки aiomysql, без живых БД и сети).
- **Внутренняя телеметрия ходов диалога в SQLite** (`app/core/telemetry.py`, таблица `turns`, WAL): кто (user_id/chat_id), когда, какая модель, превью
  вопроса, статус ответа, шаги/SQL, длительность и токены — сумма `usage` по всем вызовам LLM за ход (`_accumulate_usage` в engine). Запись через очередь и
  фоновый писатель (`asyncio.to_thread`, event loop не блокируется), единый хук — `_log_audit` (покрывает LLM-ветку, команды и ошибки); fail-soft: ошибка
  телеметрии — WARNING, бот не падает. Запуск — `main.py`, сброс очереди при `_shutdown`. Путь — env `TELEMETRY_DB_PATH` (по умолчанию `data/telemetry.db`,
  volume уже примонтирован в compose). Это внутренняя телеметрия, а не целевая аналитическая БД (целевые БД — только MySQL/MariaDB).
  - `app/core/telemetry.py` (новый, `261207.01`), `app/core/engine.py` и `app/core/session.py` (→ `261207.02`), `app/main.py` (→ `261207.01`).
- **Команда `/faq [дней]` — отчёт по частым вопросам (этап 2, только админ):** `app/core/faq_report.py` читает таблицу `turns` из телеметрии
  (`asyncio.to_thread`, read-only, без LLM), нормализует вопросы (`normalize_question`: нижний регистр, числа/даты → `#`, пунктуация удалена) и группирует:
  «кто работал на прошлой неделе» и «кто работал 05.10.2026»-типа варианты с числами/регистром попадают в одну группу. `build_report` печатает топ-10 групп:
  частота, средние шаги/длительность/токены, дата последнего появления. Аргумент — глубина периода (1–365 дней, по умолчанию 30). Команды (`/...`) и пустые
  вопросы в отчёт не попадают. `/faq` добавлен в `SERVICE_COMMANDS` telegram-адаптера и в `config/help.md`.
  - `app/core/faq_report.py` (новый, `261207.01`), `app/core/engine.py` (ветка `/faq`, `_faq_report`; → `261207.03`),
    `app/interfaces/telegram_adapter.py` (→ `261207.02`), `config/help.md`.
- **Курируемые FAQ-примеры «вопрос → проверенный SQL» в Redis (этап 3):** новый модуль `app/core/faq_store.py` — ключ `repdix:faq`
  (JSON-список, **без TTL**: примеры живут до явного удаления); `load_faq_entries`/`save_faq_entries` — fail-soft (битый JSON/ошибка
  Redis — пустой список/`False`, бот работает), `find_similar_faq` — подбор похожих по overlap coefficient нормализованных токенов
  (порог 0.5, лимит 3). Подкоманды `/faq` (только админ): `approve <№ группы из последнего отчёта>` берёт в телеметрии самый свежий ход
  группы с выполненным SQL и сохраняет пару (повторный approve той же группы — обновление, дедуп по нормализованному вопросу); `list` —
  нумерованный список примеров; `drop <№>` — удаление. При сборке промпта engine инъектирует в системный промпт до 3 самых похожих примеров
  (кэш записей в памяти процесса, TTL 60 с, инвалидация на approve/drop). SQL хода пишутся в телеметрию: колонка `sqls` (JSON-список,
  авто-миграция ALTER TABLE при старте), накопление в `state.current_turn_sqls` (кап 10) на LLM-пути; `cache_manager.set` получил
  `ttl=None` (без истечения).
  - `app/core/faq_store.py` (новый, `261207.01`), `app/core/engine.py` (подкоманды `/faq`, инъекция в промпт, `sqls` в `_log_audit`;
    → `261207.04`), `app/core/telemetry.py` (колонка `sqls` + миграция; → `261207.02`), `app/core/faq_report.py` (`rank_groups`,
    `parse_turn_sqls`, выборка `sqls`; → `261207.02`), `app/core/session.py` (`current_turn_sqls`; → `261207.03`),
    `app/core/cache_manager.py` (`ttl=None`; → `261207.01`), `config/help.md`.
- **Тесты:** `tests/test_faq_report.py` — 13 тестов (нормализация, фильтры выборки и total, группировка/сортировка/топ-N/NULL-метрики, отказ не-админу,
  отчёт админу, разбор аргументов, отсутствующий файл телеметрии).
- **Тесты:** `tests/test_telemetry.py` — 10 тестов (схема/WAL, запись и сброс на диск, fail-soft, идемпотентный start/restart, переполнение очереди, env-путь,
  `_accumulate_usage`, дублирование сводки в `_log_audit`, сброс токенов новым ходом).
- **Инструкции в tool-сообщениях LLM-ветки (README 3.2):** ошибка выполнения → «прочитай текст ошибки и исправь SQL, не меняя тему»; таймаут → «упрости
  запрос (меньше JOIN, уже WHERE) и повтори»; отказ `validate_sql` → «Исправь SQL и повтори». Тексты причин (`reason`/`rbac_msg`) не изменяются.
  - `app/core/engine.py`.
- **`MAX_HISTORY` из env** (по умолчанию 10, минимум 2) — кап истории диалога; значение используется гейтом и сборкой промпта.
  - `app/core/engine.py`.
- **Тесты:** `tests/test_engine_context.py` — 16 тестов (единая оценка токенов, auto-compact без system-сообщения, слияние прежнего резюме, `/compact`
  успех/ошибка, легаси-system в промпт не едет, `MAX_HISTORY`, надбавка за изображение, инструкции tool-сообщений); тест подстановки `{timeout}` в
  `tests/test_db_manager_mysql_timeout.py`.
- `.env.example` — `MAX_HISTORY`, `STATUS_MIN_INTERVAL_SEC`.

### Изменено
- **`/compact` унифицирован с auto-compact** (общая `_compact_history` с промптом «не более 4 предложений»): при успехе история обнуляется, резюме хранится
  в `state.summary` и Redis; при ошибке LLM — сообщение «Не удалось сжать историю», история не изменена.
- `README.md` — актуализация под код: единая оценка токенов и размер истории (`MAX_HISTORY`), поведение auto-compact/`/compact`, фото (vision) и надбавка в
  оценке, атрибуция `strip_sql_comments` (engine + validator), перечитывание конфигов (`relations.yaml`/`help.md` — при каждом запросе), пометка
  `templates.yaml` как не читаемого кодом, числа тестов (29 файлов, 218 тестов).

### Удалено
- **`config/templates.yaml` — мёртвый конфиг удалён.** Файл отслеживался git'ом и описывался как «детерминированные шаблоны с ответом без LLM», но кодом не
  читался нигде (функциональность не реализована; см. также запись «Изменено» выше и `docs/modules/app/core/engine.md`). Удаление согласовано с README §9
  (ранее — TODO «реализовать или удалить»).
  - `config/templates.yaml`; ссылки убраны из `README.md` (дерево, §9.1) и `docs/modules/app/core/engine.md`.
- **Убран подвал «_Ответ от модели: …_» из ответов бота; переменная `SHOW_MODEL_IN_RESPONSE` удалена.** При включённой переменной
  к каждому ответу добавлялся суффикс с внутренним алиасом из `config/models.yaml` (`tool_calling_model`) — пользователю он ничего не
  говорил, а модель хода уже фиксируется в телеметрии (`turns.model` — реальное имя, см. «Исправлено» выше) и `audit.log`; текущая модель
  доступна командами `/model`/`/models`, разрез по моделям — в `/feedback`. Удалены 32 дублирующихся блока вывода модели
  (`app/core/engine.py`, → `261207.13`); переменная убрана из `README.md` (§8), `.env.example` и `docker/.env.example`; если переменная
  осталась в `.env` окружений — кодом больше не читается.
  - `tests/test_faq_report.py` (→ `261207.05`), `tests/test_engine_context.py` — убрана установка флага в фикстурах движка.
- **Колонка `turns.question_preview` удалена из схемы `db_repdix`.** Превью вопроса было полностью выводимо из `turns.question`
  (`LEFT(question, 500)`), для коротких вопросов — точным дублем; группировка `/faq` по усечённому префиксу могла склеивать разные
  длинные вопросы с общим началом. Читатели переведены на `question`: отчёт `/faq` выбирает и группирует по полному тексту
  (`app/core/faq_report.py`, → `261207.05`), `fetch_turn_meta` берёт превью для строки оценки через `LEFT(question, 500)`
  (`app/core/feedback_store.py`, → `261207.03`); движок больше не пишет превью в телеметрию (`app/core/engine.py`, → `261207.14`),
  DDL/INSERT/_prepare — `app/core/telemetry.py` (→ `261207.10`). Колонка `turn_feedback.question_preview` (снимок саммари в строке
  оценки) сохранена; в `audit.log` поле `question_preview` сводки хода тоже осталось. На живых БД (`db_repdix`, `db_repdix_dev`)
  выполнен `ALTER TABLE turns DROP COLUMN question_preview` после бэкапа колонки в `data/`; `migrate_uid_schema.py` (→ `261207.02`)
  больше не переносит её.
  - `tests/test_telemetry.py` (→ `261207.09`), `tests/test_faq_report.py` (→ `261207.06`), `tests/test_feedback_store.py`
    (→ `261207.04`) — под новую схему; `README.md` (§3, описание `turns`).

## 2026-11-03

### Добавлено
- **Метка старта/остановки и ротация file-логов.** При запуске в лог пишется
  `REPDIX START | version=... | started_at=... | pid=...`, при завершении —
  `REPDIX STOP | version=... | stopped_at=...`, чтобы после обновления/пересоздания
  контейнера было видно, какая версия поднялась. `audit.log` и `security.log`
  пишутся через `RotatingFileHandler` (размеры/бэкапы из
  `LOG_MAX_BYTES`/`LOG_BACKUP_COUNT` и `SECURITY_LOG_MAX_BYTES`/`SECURITY_LOG_BACKUP_COUNT`),
  а `load_dotenv` вызывается до `_setup_logging`, чтобы эти параметры из `.env`
  применялись.
  - `app/main.py` — `_log_startup_banner()`, `_env_int()`, ротация в `_setup_logging()`,
    метка `REPDIX STOP` в `_shutdown()`; `dv_file_version` → `261103.01`.
- **Аудит: сквозной `turn_id`.** Каждый входящий запрос получает идентификатор хода
  (`state.current_turn_id`), который связывает запись `question/answer` и все записи
  `sql_llm`/`sql_manual` в `audit.log`.
  - `app/core/engine.py` — `process_message()` генерирует `current_turn_id` и сбрасывает
    `current_turn_step` / `current_turn_sql_count` / `current_turn_started_at`
    для каждого сообщения (включая команды).
  - `app/core/engine.py` — `_log_audit()` пишет `turn_id`, `turn`, `status`
    (`ok`/`failed`/`truncated`), `sql_count`, `steps_used`, `duration_sec`.
  - `app/core/engine.py` — `_log_sql_audit()` принимает `state`/`user_id`/`chat_id`/`tool`
    и пишет `turn_id`, `step`, `user_id`, `chat_id`, `tool`
    (`execute_sql` / `manual_sql`).
  - `app/core/engine.py` — новый `_log_turn_summary()` (запись `type: turn_summary`)
    пишется один раз в конце LLM-хода; для служебных команд не пишется.
- `README.md` — раздел «Архитектура» (3.1, 3.2) дополнен описанием сквозного аудита по `turn_id`.

### Изменено
- **Нарезка длинных сообщений Telegram (`_split_long_text`).** Приоритет границ
  разреза расширен: перевод строки → граница предложения (`. `, `! `, `? ` во
  второй половине окна) → пробел → жёсткая нарезка. Незакрытые безопасные теги
  (`<b>`, `<i>`, `<code>`, `<pre>`, `<a>`) закрываются в конце части и заново
  открываются в начале следующей (для `<a>` сохраняется `href`) — каждая часть
  остаётся валидным HTML.
  - `app/interfaces/telegram_adapter.py` — обновлена `_split_long_text()`,
    добавлен хелпер `_track_open_tags()`; `dv_file_version` → `261030.03`.
- `README.md` — разделы 3 и 3.1 (Telegram-адаптер) актуализированы под новое
  поведение нарезки.

## 2026-10-30

### Изменено
- **Удалена поддержка PostgreSQL и SQLite.** Проект теперь работает только с MySQL/MariaDB.
  - `app/core/db_manager.py` — удалены ветки `postgresql`/`sqlite` (импорты `asyncpg`/`aiosqlite`, `connect`, `execute_query`, `get_schemas`, `_fetch_tables`, `get_table_schema`, `close`).
  - `app/core/sql_complexity.py` — `_DIALECT_ALIASES` оставлен только `mysql`/`mariadb`; неизвестный диалект → `ValueError`.
  - `app/core/engine.py` — `_get_default_schema`, `_quote_ident`, `_build_base_prompt` упрощены до MySQL/MariaDB.
  - `Pipfile` — удалены зависимости `asyncpg`, `aiosqlite`.
- **`README.md`** — разделы 1, 2, 3, 4, 8.4, 10 актуализированы под MySQL/MariaDB; убраны упоминания PostgreSQL/SQLite.

### Удалено
- `tests/test_db_manager_pg_pool_sizes.py` — проверял PostgreSQL-пул, которого больше нет.

### Исправлено
- `tests/test_engine_active_check.py::test_summary_in_system_prompt` — добавлен мок `get_db_type` после ужесточения `_build_base_prompt`.

## 2026-10-29

### Добавлено
- **Multi-schema:** поддержка нескольких схем в одной MySQL-БД (`databases.yaml` → `schemas: auto` / список, `exclude_schemas`). `get_table_list()` возвращает fully-qualified имена, `get_table_schema(db, table, schema)`.
- Кэш схемы БД (`SCHEMA_CACHE_TTL_SEC`, по умолчанию 3600).
- `description` в `databases.yaml` — отображается в `/db`, `/settings`, ошибке «БД не найдена».
- `rbac_guard.get_allowed_tables()` и `get_allowed_schemas()` — RBAC по нескольким схемам.
- `/settings` — «Доступные схемы», «Схема по умолчанию», «Доступные БД» с описаниями.
- `tests/test_db_manager_schemas.py`, `tests/test_rbac_guard_multi_schema.py`.

### Изменено
- `db_manager.get_table_list()` — breaking change: fully-qualified имена.
- `engine._extract_table_from_sql()` — возвращает `(schema, table)`.
- `engine._format_sql_result()` — принимает `schema`.
- `engine._build_base_prompt()` — принимает `schemas` и `default_schema`.
- `technical_filter.is_technical_qualified()` — проверяет все части имени.

### Исправлено
- `test_format.py` — переведён на async API.
- `test_delete_in_comment_is_known_false_positive` → `test_delete_in_comment_is_ignored`.

## 2026-10-30 (ранее в этот день)

### Добавлено
- `db_manager.py` — проверка `SHOW GRANTS FOR CURRENT_USER()` при старте MySQL-пула: WARNING в `security.log` при правах на запись (`INSERT`/`UPDATE`/`DELETE`/`CREATE`/`DROP`/`ALTER`/`ALL PRIVILEGES`) или админских привилегиях (`FILE`/`SUPER`/`PROCESS`/`RELOAD`/`SHUTDOWN`/`EXECUTE`). Запуск не блокируется — см. README 4.1.
- `session.py` — фоновая очистка просроченных сессий (`start_cleanup_task`/`stop_cleanup_task`), интеграция в `main.py`.
- `tests/test_session_cleanup.py` — покрытие фоновой очистки TTL.

### Изменено
- `engine.py` — кэш `text_columns` в `_format_sql_result` (меньше запросов к `information_schema`).

### Исправлено
- `db_manager.py` — `fetchmany` вместо `fetchall` (`SQL_FETCH_LIMIT=1000`); `engine.py` — auto-LIMIT для `/sql`.
- `_extract_table_from_sql` и `_extract_last_table_from_history` переведены на `sqlglot` (кавычки, CTE, подзапросы) — `app/core/engine.py`.
- `db_manager.get_schemas(auto)` при сбое возвращает `[]` вместо fallback-схемы — LLM не получает ложную картину.
- `rbac_guard`: неквалифицированные колонки при нескольких таблицах проверяются по всем таблицам (было `any`, стало `all`).
- `validator`: `DANGEROUS_PATTERNS` ищутся только вне строковых литералов (ложные отказы на `'SET GLOBAL x'`).
- `engine`: неудача `expand_select_star` пишется в `audit.log`, а не в `security.log`.
- `engine.py`: не подставлять в `sql` результат `validate_sql`, если это не SQL (защита от изменения контракта).
- `sql_complexity.py`: `RecursionError` в `_max_subquery_depth` превращается в `SQLTooComplex` (fail-closed).
- `db_manager.py`: `_check_mysql_grants` ловит `FILE`/`SUPER`/`PROCESS`/`RELOAD`/`SHUTDOWN`/`EXECUTE`.
- `main.py`: `load_dotenv` вызывается до `_setup_logging` (`LOG_MAX_BYTES` из `.env` применяется).
