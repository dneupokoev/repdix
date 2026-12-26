<p align="center">
  <img src="repdix.png" alt="repdix banner" width="100%">
</p>

# 📘 Проект: repdix (Reporting & Data eXplorer)

**💡 AI-аналитик** — Telegram-бот-оркестратор аналитики: переводит вопросы на естественном языке в SQL и возвращает глубокий аналитический ответ.

<div align="center">

[![Stars](https://img.shields.io/github/stars/dneupokoev/repdix?style=social)](https://github.com/dneupokoev/repdix)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://opensource.org/licenses/MIT)

**Нравится проект? Поставьте ⭐️, чтобы поддержать разработку!**  
Это помогает другим разработчикам находить полезные инструменты.

</div>

## 🎯 1. Цель проекта

Создать универсального Telegram-бота-оркестратора с системой модерации доступа, который принимает вопросы на естественном языке, переводит их в SQL-запросы
через LLM, выполняет их в базе данных (MySQL/MariaDB) и возвращает пользователю **глубокий аналитический ответ**.

Бот работает в режиме **AI-агента**: он умеет самостоятельно строить цепочки SQL-запросов (Agent Loop), находить скрытые закономерности (например, «почему упали
продажи»), показывать процесс своих рассуждений в реальном времени (Chain of Thought) и прерывать выполнение по команде `/stop`.

## 🚀 Как попробовать за 5 минут

1. Клонируйте репозиторий: `git clone https://github.com/dneupokoev/repdix.git`
2. Настройте `.env` и `config/*.yaml` (примеры в репо). Проверить ключи и отсутствие утечек: `./env_sync.sh`; перегенерировать обезличенный шаблон и синхронизировать его с `for_docker/` (а при отсутствии создать `for_docker/.env`): `./env_sync.sh --write`. Файлы сборки лежат в `for_docker/`; прод-специфичные `for_docker/.env`, `for_docker/config/` и `for_docker/dockerfiles/` в git **не входят** — существующий `for_docker/.env` скрипт не перезаписывает
3. Развёртывание: скопируйте бандл `for_docker/` в папку развёртывания; рядом с `compose.yaml` должны лежать `app/`, `README.md` и `requirements.txt` (список зависимостей из Pipfile — `pipenv lock -r`): из них собирается образ (`app.dockerfile`). Прод-окружение — `for_docker/.env` и `for_docker/config/`
4. Запустите: `./docker_build.sh` из папки бандла (или `docker compose -f /путь/к/бандлу/compose.yaml up -d --build`)
5. Отправьте боту вопрос: *"Покажи топ-5 клиентов по выручке за март"*

👉 Архитектура и описание модулей — в §3 этого README; пофайльные описания живут в docstring'ах кода

## 🛠️ 2. Технологический стек

- **Язык:** Python 3.12.
- **Менеджер зависимостей:** Pipenv.
- **Асинхронность:** `asyncio`, `asyncio.Task` (для фоновых задач и отмены).
- **Telegram:** `aiogram` (v3.x) + `FSMContext` (для интервью при регистрации и редактирования памяти).
- **LLM:** `openai` (AsyncOpenAI). Основная модель — **DeepSeek V4.1 Flash** (через OpenCode Zen) или локальные аналоги.
- **Базы данных:** `aiomysql` (MySQL/MariaDB).
- **Кэширование:** `redis.asyncio`.
- **Конфигурация:** `python-dotenv` и `PyYAML`.
- **Парсер SQL:** `sqlglot` (диалект `mysql` — для RBAC-разбора и проверки сложности).

## 🏗️ 3. Архитектура (Порты и Адаптеры)

Ядро ничего не знает о Telegram. Общение идёт через абстрактные интерфейсы.

```text
repdix/
├── app/
│   ├── __init__.py
│   ├── main.py                 # точка входа: логирование, инициализация сервисов,
│   │                           # загрузка .env до выбора адаптера, предсказуемый выбор
│   │                           # адаптера (telegram/cli), диагностика выбора, graceful shutdown,
│   │                           # чёткие метки старта/стопа (REPDIX START/STOP)
│   ├── core/                   # бизнес-логика (независима от мессенджера)
│   │   ├── __init__.py
│   │   ├── cache_manager.py    # Redis (история диалогов, память, session:{user_id});
│   │   │                       # клиент без retry_on_timeout; fail-fast при открытом
│   │   │                       # Redis на не-loopback хосте без пароля (CVE-2025-21605)
│   │   ├── db_manager.py       # пулы соединений (MySQL/MariaDB), таймауты, read-only,
│   │   │                       # init_statements, метаданные, multi-schema,
│   │   │                       # lock_wait_timeout для MySQL/MariaDB,
│   │   │                       # выполнение запросов без SQL-комментариев;
│   │   │                       # CLIENT.MULTI_STATEMENTS — только при ';' в init_cmd;
│   │   │                       # проверка SHOW GRANTS при старте MySQL-пула
│   │   ├── engine.py           # ядро: Agent Loop, tool_calls, RBAC, формирование промпта
│   │   │                       # (включая правило обрамления идентификаторов MySQL),
│   │   │                       # динамическая схема БД, авто-сжатие истории,
│   │   │                       # авто-развёртывание SELECT *, безопасное чтение
│   │   │                       # user_id/current_db через getattr,
│   │   │                       # вызов check_complexity перед выполнением SQL,
│   │   │                       # _extract_table_from_sql / _extract_last_table_from_history
│   │   │                       # на sqlglot; проверка is_active и роли sql_executor
│   │   │                       # для /sql; автодополнение ответа при finish_reason="length";
│   │   │                       # сквозная идентификация запросов через turn_uid
│   │   ├── faq_journal.py      # журнал действий по /faq и разметка матчинга
│   │   │                       # (MySQL db_repdix.faq_actions, fail-open)
│   │   ├── faq_report.py       # отчёт по частым вопросам из телеметрии (/faq,
│   │   │                       # нормализация + группировка, read-only, без LLM)
│   │   ├── faq_store.py        # курируемые FAQ-примеры «вопрос → проверенный SQL»
│   │   │                       # в MySQL (db_repdix.faq_examples) + подбор похожих
│   │   ├── feedback_store.py   # оценки ответов 👍/👎 с комментариями (MySQL
│   │   │                       # db_repdix.turn_feedback): UPSERT оценки,
│   │   │                       # комментарий, агрегаты отчёта /feedback
│   │   ├── llm_client.py       # клиент LLM (hot-reload models.yaml, temperature,
│   │   │                       # max_tokens, fallback tools/tool_choice, orphaned clients)
│   │   ├── manual_sql_audit.py # аудит ручных /sql-вызовов в logs/manual_sql.log
│   │   ├── rbac_guard.py       # проверка прав доступа к таблицам и полям (sqlglot AST),
│   │   │                       # правила schema.*, защита от P2SQL, expand_select_star,
│   │   │                       # COUNT(*) не блокируется
│   │   ├── restrictions_config.py # загрузчик config/restrictions.yaml (локальный,
│   │   │                       # в .gitignore): поля-ограничения, описания и допустимые
│   │   │                       # значения; кэш по mtime (горячий подхват);
│   │   │                       # шаблон — config/restrictions.yaml.example
│   │   ├── restrictions_guard.py # встраивание фильтра ограничений данных в SQL
│   │   │                       # (sqlglot AST): подзапрос field IN (...) на каждую
│   │   │                       # таблицу со scope-колонками; fail-closed
│   │   ├── restrictions_registry.py # реестр «есть ли колонка» по information_schema
│   │   │                       # (кэш по TTL restrictions_registry_ttl_sec, полный
│   │   │                       # рефреш + точечные запросы); None — fail-closed
│   │   ├── session.py          # SessionState (история, lock, current_task, last_sqls,
│   │   │                       # summary, long_term_facts, current_turn_uid/step/sql_count)
│   │   │                       # + SessionStore с TTL и фоновой очисткой
│   │   ├── settings.py         # промпты LLM и не-секретные настройки (PROMPTS/ENGINE/FAQ);
│   │   │                       # правка файла + перезапуск процесса (без hot-reload)
│   │   ├── sql_complexity.py   # проверка сложности SQL на уровне AST (JOIN, декартово
│   │   │                       # произведение, глубина подзапросов, UNION); пороги из env;
│   │   │                       # RecursionError → SQLTooComplex (fail-closed)
│   │   ├── sql_error_store.py  # журнал падения SQL-запросов: таймауты и ошибки выполнения
│   │   │                       # (MySQL db_repdix.sql_errors, fail-open) + отчёт /errors
│   │   ├── technical_filter.py # фильтрация технических таблиц/колонок (TECHNICAL_PREFIXES)
│   │   ├── telemetry.py        # внутренняя телеметрия ходов в MySQL (схема db_repdix,
│   │   │                       # env DB_REPDIX_*: очередь + фоновый писатель, fail-soft,
│   │   │                       # SQL хода, DDL при start())
│   │   ├── uid_gen.py          # переносимый генератор 18-значных uid (unix-время в
│   │   │                       # 1/100 с — 12 цифр + инкремент в памяти — 6 цифр);
│   │   │                       # один файл, только stdlib — легко переносится в другие
│   │   │                       # проекты; синхронный generate(_sync=True) / асинхронный
│   │   │                       # await generate(); защита от отката часов (NTP);
│   │   │                       # PRIMARY KEY таблиц db_repdix (uid ходов, оценок, FAQ)
│   │   ├── user_manager.py     # управление доступом (hot-reload users.yaml),
│   │   │                       # add/approve/reject/delete, защита env-админов,
│   │   │                       # атомарная запись с fsync; очистка roles при блокировке
│   │   └── validator.py        # SQL-валидатор (только SELECT/WITH, forbidden keywords,
│   │                           # fail-closed, комментарии без пробела после --,
│   │                           # DANGEROUS_PATTERNS только вне литералов)
│   └── interfaces/             # адаптеры мессенджеров
│       ├── __init__.py
│       ├── base.py             # ChatMessage (с колбэком статуса), ChatResponse
│       │                       # (с reply_markup), BaseChatInterface
│       ├── telegram_adapter.py # Telegram (aiogram), FSM-регистрация, HTML-разметка
│       │                       # (модель выдаёт HTML по системному промпту, без
│       │                       # конвертации Markdown), балансировка незакрытых тегов
│       │                       # (_balance_html_tags), санитайзер HTML, кнопки
│       │                       # управления памятью, /stop, модерация, админ-панель
│       │                       # /users (только env-админы), нарезка по переводам
│       │                       # строк/пробелам без разрыва HTML-тегов, троттлинг
│       │                       # статусов (STATUS_MIN_INTERVAL_SEC)
│       └── cli_adapter.py      # Консольный интерфейс (отладка, CLI_USER_ID)
├── config/
│   ├── databases.yaml          # шаблоны подключений к целевым БД (${VAR} из .env)
│   ├── models.yaml             # шаблоны моделей LLM (temperature, context_length,
│   │                           # max_tokens, supports_tools)
│   ├── relations.yaml          # описание связей (для JOIN; локальный, НЕ КОММИТИТЬ)
│   ├── relations.yaml.example  # пример relations.yaml (отслеживается git)
│   ├── users.yaml              # список пользователей, ролей и статусов (НЕ КОММИТИТЬ)
│   ├── roles.yaml              # описание ролей и прав (RBAC), включая sql_executor
│   │                           # (локальный, НЕ КОММИТИТЬ)
│   ├── restrictions.yaml       # ограничения доступа к данным: поля/описания/значения
│   │                           # (локальный, НЕ КОММИТИТЬ; шаблон — restrictions.yaml.example)
│   ├── restrictions.yaml.example # шаблон config/restrictions.yaml (отслеживается git)
│   └── help.md                 # справка /help
├── migrations/                 # версионированные SQL-миграции схемы телеметрии (VNNN__*.sql)
├── for_docker/                 # сборочный бандл деплоя: compose.yaml (redis + app), docker_build.sh, .dockerignore, .env.example; прод-.env, config/, dockerfiles/ не в git
├── data/                       # локальные рантайм-данные (контейнер монтирует data/ из бандла for_docker/, НЕ КОММИТИТЬ)
├── tests/                      # pytest (файлы test_*.py; см. раздел 10)
├── logs/                       # audit.log, security.log, manual_sql.log (ротация, НЕ КОММИТИТЬ)
├── prj_start.sh                # локальный запуск (python -m app.main из корня)
├── env_sync.sh                 # сверка ключей .env/шаблонов/for_docker, утечки секретов, --write
├── ensure_file_headers.sh      # заголовок # <путь> в .py-файлах
├── db_migrate.py               # раннер миграций схемы телеметрии
├── backfill_question_norm.py   # ручной бэкфилл turns.question_norm
├── LICENSE.md, CHANGELOG.md, Pipfile, Pipfile.lock, repdix.png
├── .env                        # секреты (НЕ КОММИТИТЬ)
└── .gitignore
```

### 3.1. Ключевые модули

- `app/main.py` — запуск приложения, инициализация сервисов, загрузка `.env` **до** `_setup_logging` (иначе `LOG_MAX_BYTES`/`SECURITY_LOG_*` из `.env` не
  применяются), предсказуемый выбор адаптера (`telegram` или `cli`), диагностика выбора в логах, корректное завершение (`_shutdown`: остановка cleanup-таска,
  отмена сессий, закрытие пулов БД/LLM/Redis/адаптера, сброс очереди телеметрии). **Метки старта и стопа:** `_log_startup_banner` пишет
  `REPDIX START | version=... | started_at=... | pid=...` сразу после настройки логирования, а `_shutdown` пишет `REPDIX STOP | version=... | stopped_at=...` —
  это позволяет однозначно определить, что контейнер пересоздался именно с новой версией, а не просто перезапустился. `version` в обеих метках и в
  `audit.log` (`type=startup`/`shutdown`) — единая `APP_VERSION` из `app/core/settings.py`. `_env_int` — безопасный парсинг
  `LOG_MAX_BYTES`/`LOG_BACKUP_COUNT`/`SECURITY_LOG_*`.
- `app/core/engine.py` — Agent Loop, вызовы инструментов, проверки RBAC, вызов `sql_complexity.check_complexity` перед выполнением SQL, сборка системного
  промпта, динамическая схема БД, авто-сжатие истории, управление памятью, авто-развёртывание `SELECT *` в разрешённые поля, безопасное чтение `user_id` и
  `current_db` через `getattr`. `_format_sql_result` кэширует набор текстовых колонок (`_text_columns_cache`, ключ `(db, schema, table)`), чтобы не запрашивать
  `information_schema` на каждый вызов. `_extract_table_from_sql` и `_extract_last_table_from_history` работают через `sqlglot` (кавычки, CTE, подзапросы;
  системные таблицы пропускаются). **Проверка `is_active` в начале `process_message`** для всех команд, кроме `/start` и `/help` — заблокированный/неодобренный
  пользователь получает «заявка на рассмотрении» на любую команду. После LLM-ответа вызывается `_persist_session` (`last_sqls` в `session:{user_id}`);
  `state.summary` добавляется в `system_content` промпта. `audit.log` и `last_sqls` содержат SQL ДО auto-LIMIT (оригинал), в БД уходит SQL с auto-LIMIT. **Ветка
  `/sql`** дополнительно проверяет роль `sql_executor` (или `is_admin`) — роль не даёт доступа к таблицам, RBAC проверяет по остальным ролям. **`/sql` не
  проходит `check_complexity`** — см. раздел 9. **Защита `get_relations`:** перед вызовом `validate_sql` для проверки доступа к таблице её имя оборачивается в
  обратные кавычки (`safe_table`), иначе `sqlglot` падает на спецсимволах или составных именах. **Автодополнение ответа:** если модель упёрлась в `max_tokens`
  (`finish_reason="length"`), ядро делает второй запрос к LLM с просьбой продолжить текст с последних 150 символов, склеивает части и отдаёт пользователю
  цельный ответ. **Хронология:** в начале `process_message` генерируется `turn_uid` (18-значный uid из `uid_gen.py`), а каждый SQL и финальный ответ логируются
  с полями `turn_uid`, `user_id`,
  `chat_id`, `step`, `sql_count`, `steps_used`, `duration_sec`, что позволяет восстановить полный ход запроса.
- `app/core/settings.py` — промпты LLM и не-секретные настройки (пороги, лимиты, словари подсказок) как Python-константы: `PROMPTS` / `ENGINE` / `FAQ`,
  а также единая версия приложения `APP_VERSION` (формат `YYMMDD.NN`; показывается в Telegram/CLI и пишется в телеметрию/аудит).
  Правка — правка файла и перезапуск процесса (горячего подхвата нет — сознательное решение). Доступ — класс `Settings` + синглтон `get_settings()`:
  `prompt()` — fail-fast (отсутствующий или пустой промпт — явный `KeyError`, а не тихая подмена); `get_int/get_float/get_list/get_dict` — при
  отсутствующем ключе или неверном типе возвращают default из вызова (константы `engine.py`/`faq_store.py`) с WARNING. Секреты не выносятся — они
  остаются в `.env`.
- `app/core/session.py` — состояние сессии, история, блокировки, активные задачи, резюме диалога (`summary`), долгосрочная память (`long_term_facts`) и
  TTL-хранилище сессий. **Поля `current_turn_uid`, `current_turn_step`, `current_turn_sql_count`, `current_turn_started_at`** добавлены для сквозной
  идентификации и аналитики по каждому запросу. **Фоновая очистка** (`start_cleanup_task`/`stop_cleanup_task`, интервал 300 сек) — иначе при малом числе
  пользователей просроченные сессии жили бы до рестарта. Ленивая очистка `_cleanup_expired` раз в 100 обращений к `get()` сохранена как дополнительный механизм.
- `app/core/db_manager.py` — пулы подключений к MySQL/MariaDB, таймауты, `lock_wait_timeout` (MySQL/MariaDB), read-only-режим, `init_statements`, кэш метаданных
  и поддержка нескольких схем (`multi-schema`). Перед отправкой запроса в БД SQL-комментарии вырезаются. **Важно:** `CLIENT.MULTI_STATEMENTS` включается
  **только если `init_cmd` содержит `;`** (несколько `SET SESSION`) — иначе флаг `0`, чтобы не расширять поверхность атаки. Запросы читаются через `fetchmany`
  (`SSDictCursor`): не более `SQL_FETCH_LIMIT + 1` строк, защита от OOM. При создании MySQL-пула выполняется `SHOW GRANTS FOR CURRENT_USER()`: если у
  пользователя есть права на запись (включая `FILE`/`SUPER`/`PROCESS`/`RELOAD`/`SHUTDOWN`/`EXECUTE`), в `security.log` пишется WARNING (запуск не блокируется —
  см. раздел 4.1). `get_schemas(auto)` при сбое возвращает `[]` (а не fallback-схему) — чтобы LLM не получила ложную картину. `execute_query` содержит
  комментарий: `asyncio.wait_for` не отменяет серверный запрос, основная защита — `MAX_EXECUTION_TIME`.
- `app/core/llm_client.py` — клиент LLM, hot-reload `models.yaml`, `max_tokens`, `temperature`, fallback на `tool_choice`/`tools` при ошибках API. При
  hot-reload, если event loop закрыт, старый клиент попадает в `_orphaned_clients` и закрывается в `close()` (иначе утечка соединений).
- `app/core/cache_manager.py` — Redis-кэш истории диалогов, памяти и `session:{user_id}`, graceful degradation при недоступности Redis. Redis-клиент создаётся
  без `retry_on_timeout`. **Fail-fast:** открытый в сеть Redis без пароля на не-loopback хосте запрещён (CVE-2025-21605).
- `app/core/rbac_guard.py` — контроль доступа к таблицам и полям на основе AST `sqlglot`, правила вида `schema.*`, блокировка системных таблиц
  (`information_schema`, `pg_catalog`, `sqlite_master`) в любом месте AST, блокировка `SELECT *` при наличии ограничений, метод `expand_select_star` для
  авто-развёртывания звёздочки в разрешённые поля. **Порядок проверки:** точное `schema.table` → `*` → `schema.*` → короткое имя (только если схема не указана).
  Для неквалифицированных колонок при нескольких таблицах — требование «разрешена во ВСЕХ таблицах» (`all`, не `any`). `COUNT(*)` не блокируется правилом
  `excluded_columns`/`allowed_columns` (агрегат не возвращает поля).
- `app/core/restrictions_config.py` — загрузчик локального конфига ограничений доступа `config/restrictions.yaml` (единый источник истины о том, какие
  **поля данных** можно ограничивать и какие значения допустимы): список `{field, description, values}` + `exclude_tables` (таблицы-исключения из фильтрации,
  qualified `schema.table`). Кэш по mtime файла — горячий подхват без рестарта (как `models.yaml`); файл отсутствует/битый — пустой конфиг (в UI поля не
  показываются, но уже выданные `meta.restrictions` продолжают применяться). В git попадает только шаблон `config/restrictions.yaml.example`; рабочий файл
  локальный (в `.gitignore`). **Код и промпты не знают конкретных полей** — список полей и значения берутся только отсюда.
- `app/core/restrictions_registry.py` — реестр «есть ли в таблице колонка» по `information_schema` (кэш в памяти, отдельно на каждую БД): полный рефреш одним
  запросом по всем полям конфига (при старте + по TTL `restrictions_registry_ttl_sec`), при промахе кэша — точечный запрос по любой таблице/колонке.
  **Проверка невозможна (ошибка БД) — `None`: вызывающий обязан отклонить запрос (fail-closed).** Реестр не хранит данные — только метаданные схемы;
  работает и при отсутствии конфига (точечные запросы не зависят от него).
- `app/core/restrictions_guard.py` — встраивание фильтра ограничений пользователя (`meta.restrictions`) в SQL через AST `sqlglot`: каждая ссылка на таблицу,
  где по реестру есть хотя бы одна scope-колонка, оборачивается в подзапрос `(SELECT * FROM tbl WHERE col IN (...) AND ...) AS alias` (алиас таблицы сохраняется,
  внешние `alias.col` продолжают работать). Покрывает JOIN/CTE/UNION/подзапросы; имена CTE, совпадающие с реальными таблицами, пропускаются (shadowing);
  короткие имена резолвятся в `default_schema`; **fail-closed** — ошибка парсинга или невозможность проверить таблицу → `RestrictionsScopeError`, запрос НЕ
  выполняется. Пустой scope — no-op (полный доступ). Таблицы-исключения — `exclude_tables` из конфига.
- `app/core/sql_complexity.py` — проверка сложности SQL на уровне AST: количество `JOIN`, наличие `JOIN` без условия (декартово произведение), максимальная
  глубина вложенности `Subquery`, количество `UNION`. Пороги задаются через env (`SQL_MAX_JOINS`, `SQL_MAX_SUBQUERY_DEPTH`, `SQL_MAX_UNIONS`). При превышении —
  `SQLTooComplex`, запрос не выполняется, модели возвращается tool-сообщение с причиной. **`RecursionError` в `_max_subquery_depth` превращается в
  `SQLTooComplex`** (fail-closed: engine вернёт внятный отказ, а не «Ошибка LLM»). Диалект: `mysql` (MySQL/MariaDB).
- `app/core/technical_filter.py` — скрытие технических таблиц и колонок по префиксам из `TECHNICAL_PREFIXES`. Техничным считается имя, у которого **любая**
  часть (разделённая точками) начинается с префикса: `technical_schema.users`, `db.technical_logs`, `db.technical_foo.bar`.
- `app/core/telemetry.py` — внутренняя телеметрия ходов диалога в MySQL/MariaDB (схема `db_repdix`, env `DB_REPDIX_*`, отдельный пул aiomysql): по каждому
  обработанному ходу (LLM-ответ, команда, ошибка) пишется строка `turns` — `user_id`/`chat_id` (BIGINT, конвертация str → int на границе записи),
  источник хода `platform` (имя адаптера: `telegram`/`cli`, NULL — история до введения колонки) и инстанс бота `bot_id`
  (`@username` из `getMe()` при старте Telegram-адаптера; NULL — CLI/не определён; нужен при нескольких ботах на общей БД),
  фактическое имя использованной модели (`model_name` из `models.yaml`, а не алиас конфигурации; для команд — `algorithm (command)`),
  полный текст вопроса и ответа (колонки `question`/`answer`, MEDIUMTEXT), ключ агрегации по нормализованному вопросу
  (`question_norm` — sha256-хеш `normalize_question` + версия правил `question_norm_ver`; детерминированный `GROUP BY`
  без пересчёта нормализации по всей истории; старые строки догоняет ручной батчевый `backfill_question_norm.py`,
  автоматического бэкфилла при старте нет), статус, шаги/SQL, длительность, токены
  (сумма `usage` по всем вызовам LLM за ход), SQL хода (колонка `sqls`, JSON-список — источник проверенного SQL для `/faq approve`) и версия
  приложения (`app_version` — единая `APP_VERSION`; NULL — история до введения колонки). Та же колонка `app_version` пишется в `turn_feedback`,
  `faq_actions` и `sql_errors` (миграция для существующих БД — `migrations/V002__app_version_columns.sql`). Запись через очередь
  в памяти и фоновый асинхронный писатель, event loop не блокируется; fail-soft: при отсутствии конфигурации/подключении или любой ошибке телеметрия
  отключается/отбрасывает записи с WARNING, бот продолжает работать. Полные тексты вопросов/ответов дублируются и в `audit.log` (аудиторский формат);
  это **внутренняя** телеметрия, а не целевая аналитическая БД (LLM к ней не обращается, RBAC её не касается).
  Схема (`CREATE TABLE IF NOT EXISTS`) создаётся при `start()`: все таблицы `db_repdix` — `turns` (журнал ходов), `faq_examples`
  (курируемые FAQ-примеры, CRUD — `faq_store.py`), `turn_feedback` (оценки ответов, CRUD — `feedback_store.py`), `faq_actions`
  (журнал действий по `/faq` и разметка матчинга, запись — `faq_journal.py`) и `sql_errors` (журнал падения SQL-запросов: таймауты и
  ошибки выполнения, запись — `sql_error_store.py`); отчёты `/faq`, `/feedback` и `/errors` читают и пишут через тот же пул (`TelemetryStore.pool`).
  Первичный ключ всех пяти таблиц — `uid BIGINT UNSIGNED` из `uid_gen.py`: в `turns` uid является
   идентификатором хода (связывает `audit.log` и оценки), в `turn_feedback` — ссылка `turn_uid` на
   `turns.uid` (UNIQUE `(turn_uid, user_id)`; NULL — осиротевшие оценки), в `faq_examples` — собственный
   uid примера. Для баз со старой схемы (`id AUTO_INCREMENT` + `turn_id VARCHAR`) при `start()`
   выполняется только диагностика (`_check_schema_current`: ERROR + подсказка), а перенос данных
   выполнялся разовым скриптом `migrate_uid_schema.py` (копия `*_new` с новыми uid → атомарный
   `RENAME TABLE`; старые таблицы сохранялись как `*_old`); скрипт отработал и удалён из
   репозитория — при необходимости восстановите его из истории git.
- `app/core/faq_report.py` — отчёт по частым вопросам (`/faq [дней]`, только админ): асинхронно читает `turns` из пула телеметрии
  (`fetch_question_rows(pool, days)`; читается также `turns.uid` — идентификатор хода), нормализует
  вопросы (`normalize_question`: нижний регистр, числа/даты → `#`, пунктуация удалена) и группирует (`rank_groups` — используется и для `/faq approve`;
  каждая группа содержит полный список исходных вопросов `items`: question/uid/ts, от свежих к старым — логика группировки не меняется).
  `build_report` — топ-10 групп с частотой, средними шагами/длительностью/токенами, датой последнего появления и полным списком вопросов
  с идентификаторами хода (визуальный кап `_QUESTION_LIMIT`; при переполнении сообщения адаптер разбивает `_split_long_text`).
  Отчёт — также инструмент наблюдения: счётчики журнала действий за период (`fetch_action_counts` — `faq_actions`,
  fail-soft: ошибка чтения → отметка «данные недоступны»), распределение размеров групп (одиночные/2/3+) и явная отметка,
  что метрика «доля approve без ручной правки представителя» недоступна (сигнал не собирается). Команды (`/...`) и пустые вопросы в отчёт
  не попадают; read-only, без LLM. Правила нормализации версионируются (`NORMALIZATION_VERSION`; версия — в заголовке отчёта): при записи хода движок
  сохраняет рядом с вопросом `question_norm_key` (sha256-хеш нормализованного текста) и версию в `turns.question_norm`/`question_norm_ver` — агрегация
  по ключу в SQL не требует пересчёта нормализации; читатели отчёта считают нормализацию на лету (поведение не изменилось).
- `app/core/faq_store.py` — курируемые FAQ-примеры «вопрос → проверенный SQL» в MySQL (таблица `db_repdix.faq_examples`, тот же пул, что и у телеметрии; **до явного удаления** — курируемые данные не гибнут при вытеснении памяти Redis).
  `/faq approve <№>` берёт группу из последнего отчёта `/faq`, находит в телеметрии самый свежий ход группы с выполненным SQL и сохраняет пару (повторный
  approve той же группы обновляет пример); `/faq list` / `/faq drop <№>` — просмотр и удаление. При сборке промпта engine инъектирует в системный промпт
  до 3 самых похожих примеров (`find_similar_faq`: overlap coefficient нормализованных токенов, порог 0.5; кэш в памяти процесса, TTL 60 с). Наблюдаемость матчинга: `describe_faq_matches` отдаёт те же пары с контекстом для журнала `faq_actions` (`overlap`, `threshold`, нормализованные ключи вопроса/кандидата — без дублирования нормализации); точек вызова в текущем UX нет (подтверждений матчинга нет — хелпер готов к подключению). Ошибки БД —
  graceful degradation (чтение — пустой список, запись — атомарная транзакция DELETE + INSERT с rollback при сбое; бот работает). Разовый перенос старых
  Redis-ключей `repdix:faq` выполнялся скриптом `migrate_faq_to_mysql.py`; он отработал и удалён из
  репозитория (при необходимости — из истории git).
- `app/core/faq_journal.py` — журнал действий по `/faq` и разметка матчинга в MySQL (таблица `db_repdix.faq_actions`, тот же пул телеметрии, append-only).
  Единственный сигнал, который нельзя восстановить задним числом: метки «какие пары люди считают похожими» рождаются только в момент действия админа.
  Типы: `approve` (одобрение группы — встроено в `/faq approve`: кто, какую группу, добавление/обновление), `merge`/`split` (ручное объединение/разъединение
  групп) и события матчинга `match_miss` (overlap ниже порога, но вопрос тот же) / `match_false_positive` (overlap выше порога, но вопрос другой) — с текстом
  и uid кандидата, значениями `overlap`/`threshold`. Запись — `log_faq_action`: fail-open (ошибка БД → WARNING + False, основной сценарий не роняется).
  Точки вызова merge/split и подтверждений матчинга в текущем UX отсутствуют (команд/кнопок нет — не выдумывались); хелпер готов к подключению.
- `app/core/feedback_store.py` — оценки ответов бота пользователями в MySQL (таблица `db_repdix.turn_feedback`, тот же пул телеметрии): пользователь жмёт
  👍/👎 под итоговым аналитическим ответом (Inline-кнопки Telegram, `engine.rate_turn` — оценка только автору вопроса по мете хода), при желании оставляет
  комментарий (FSM-ввод, `engine.save_feedback_comment`). `save_rating` — UPSERT по `(turn_uid, user_id)`: повторная оценка перезаписывает `rating`,
  комментарий сохраняется; `model`/`question_preview` дублируются в строку оценки («краткое саммари») — отчёт `/feedback [дней]` в разрезе моделей читает
  **одну** таблицу, без JOIN. Все операции fail-soft (ошибка БД → False + WARNING); отчёт — только админ, read-only, без LLM.
- `app/core/sql_error_store.py` — журнал падения SQL-запросов в MySQL (таблица `db_repdix.sql_errors`, тот же пул телеметрии, append-only): прерывания по
  таймауту (серверный `MAX_EXECUTION_TIME`/`max_statement_time` и клиентский `wait_for`) и прочие ошибки `execute_query` пишутся из двух `except`-веток
  движка (agent loop и ручной `/sql`) через `log_sql_error` (fail-open: ошибка БД → WARNING + False, основной сценарий не роняется). Контекст записи:
  `turn_uid`, пользователь, шаг Agent Loop, целевая БД, источник (`llm`/`manual`), упавший SQL, тип ошибки (`timeout`/`db_error`/`other` —
  `classify_sql_error`; признак таймаута — `is_timeout_error`) и длительность до прерывания. До введения модуля эти события жили только в `audit.log`
  (ротируется) и в tool-сообщениях LLM. Отчёт `/errors [дней]` (только админ; `fetch_error_report` + `build_error_report`) — счётчики по типам/БД/моделям
  и последние события с `turn_uid` для сверки с ходами; read-only, без LLM.
- `app/core/validator.py` — проверка SQL: только `SELECT`/`WITH`, запрещённые ключевые слова, опасные паттерны, fail-closed парсинг через `sqlglot`, корректная
  обработка SQL-комментариев без пробела после `--`, отказ при `;` вне строковых литералов. **DANGEROUS_PATTERNS ищутся только вне строковых литералов**
  (`_strip_string_literals`): `SELECT 'SET GLOBAL x'` разрешён, `SET GLOBAL` как команда — нет.
- `app/core/user_manager.py` — модерация пользователей, hot-reload `users.yaml`, защита администраторов (env-админы не перезаписываются и не удаляются),
  атомарная запись через `os.replace` с `fsync` (защита от потери `users.yaml` при падении питания). **Блокировка отзывает роли:** `reject_user` и
  `toggle_user_active` (при `new_active=False`) очищают `roles` — иначе заблокированный пользователь с сохранёнными ролями (включая `sql_executor`) продолжил бы
  иметь доступ к `/sql`. Разблокировка **не** восстанавливает роли автоматически — админ назначает заново. **Ограничения данных** (`meta.restrictions`):
  `approve_user(restrictions=...)` — None не трогает ограничения, пустой dict снимает; `set_user_restrictions` (админ-панель `/users`);
  `get_restriction_scope` — непустой dict или None (источник для фильтра движка).
- `app/core/manual_sql_audit.py` — аудит ручных `/sql`-вызовов в отдельный `logs/manual_sql.log` (полный SQL, `user_id`, `db_name`, длительность, результат,
  `app_version`).
  Ограничений на сложность `/sql` нет — см. раздел 9. Ротация: `LOG_MAX_BYTES`/`LOG_BACKUP_COUNT`. При ошибке открытия файла — graceful degradation (WARNING,
  аудит отключён).
- `app/interfaces/base.py` — абстрактные интерфейсы сообщений (`ChatMessage`) и ответов (`ChatResponse`, включая `reply_markup`).
- `app/interfaces/telegram_adapter.py` — Telegram-адаптер: FSM-регистрация, HTML-разметка ответов (`parse_mode`): модель выдаёт HTML прямо в ответе
  (правило в системном промпте `engine.py`: `<b>`/`<code>`, без Markdown; конвертацию адаптер не выполняет), балансировка тегов (`_balance_html_tags`: лишние закрывающие удаляются, недостающие
  дописываются в конец), санитайзер HTML (`sanitize_telegram_html`: безопасные теги сохраняются, опасные экранируются; для `<a>` разрешены только `http(s)://` и
  `tg://`), отправка статусов с HTML-разметкой, кнопки управления памятью, `/stop`, модерация, админ-панель `/users` (только env-админы). **Ограничения данных**
  (`meta.restrictions`): шаг «🔒 Ограничения данных» в мастере одобрения заявки (`arole_restrictions`/`arole_r_*`) и редактор в админ-панели
  (`adm_user_res_*`/`adm_res_*`; общий обработчик `_handle_res_choice`): обзор полей, выбор значений с пагинацией, сброс, кнопка
  «💾 Сохранить»/«💾 Применить» прямо на экране значений (чтобы выбор не терялся); поля/описания/значения — из
  `config/restrictions.yaml` (`load_restrictions`), в коде не захардкожены; `approve_user` получает `restrictions=` только после прохождения шага.
  **Порядок обработки
  ответа:** `sanitize_telegram_html` (внутри — балансировка тегов) → отправка с `parse_mode=HTML` (в `_answer_html`, для каждой части); при отказе Telegram
  разметка отбрасывается и сообщение уходит как обычный текст. **Нарезка длинных сообщений**
  (`_split_long_text`) не попадает внутрь HTML-тега `<...>` (иначе Telegram отклоняет разметку), а приоритет границ разреза — перевод строки → пробел → жёсткая
  нарезка. Каждая часть отдельно проходит санитизацию и балансировку (функции идемпотентны), поэтому разрыв пары тегов при нарезке не приводит к отказу Telegram. **Троттлинг статусов:** промежуточные статусы Chain of Thought
  отправляются не чаще, чем раз в `STATUS_MIN_INTERVAL_SEC` секунд (по умолчанию 10), чтобы не спамить пользователя при длинных цепочках SQL.
- `app/interfaces/cli_adapter.py` — консольный адаптер для отладки. Предупреждает, если `CLI_USER_ID` не админ (RBAC заблокирует таблицы). `Ctrl+C` отменяет
  текущий запрос (аналог `/stop`; в CLI сам `/stop` уходит в LLM — используйте `Ctrl+C`).

### 3.2. Поток обработки запроса

1. Адаптер (`telegram_adapter.py` или `cli_adapter.py`) принимает сообщение пользователя и передаёт его в ядро.
2. `engine.process_message` **проверяет `is_active`** для всех команд, кроме `/start` и `/help`: заблокированный/неодобренный пользователь получает «заявка на
   рассмотрении» и не доходит до команд. Затем генерируется `turn_uid` (18-значный uid из `uid_gen.py`) и сбрасываются счётчики шагов/SQL для текущего запроса.
3. `engine.py` формирует системный промпт с учётом динамической схемы БД, истории, долгосрочной памяти и RBAC-правил.
4. LLM вызывает инструменты (`execute_sql`, `get_relations`), ядро валидирует SQL через `validator.py`, проверяет доступ через `rbac_guard.py`, проверяет
   сложность через `sql_complexity.py` и скрывает технические объекты через `technical_filter.py`. **Затем, до выполнения (после auto-LIMIT и до
   `strip_sql_comments`), движок встраивает ограничения данных пользователя** (`_apply_restrictions_filter`: `restrictions_guard.apply_restrictions_filter`
   оборачивает таблицы со scope-колонками в подзапрос `field IN (...)`; единая точка для обоих путей SQL — LLM-ветка и ручной `/sql`; fail-closed:
   ошибка/невозможность проверки → запрос блокируется). При отказе RBAC именно из-за `SELECT *` (при наличии
   `allowed_columns`/`excluded_columns`) ядро пытается развернуть звёздочку в разрешённые поля и повторить валидацию. При отказе `check_complexity` запрос **не
   выполняется**, модели возвращается tool-сообщение с причиной, чтобы она переформулировала запрос или попросила пользователя уточнить вопрос.
5. Перед отправкой запроса `engine.py` вырезает SQL-комментарии (`strip_sql_comments` из `validator.py`, только вне строковых литералов); в аудит и `last_sqls`
   пишется оригинал. Затем `db_manager.py` выполняет запрос в целевой БД с учётом таймаутов, `lock_wait_timeout` и read-only-режима.
6. Статусы Chain of Thought отправляются через `status_callback` (с троттлингом в адаптере); ответ пользователю рендерится адаптером. В Telegram текст проходит
   через `sanitize_telegram_html` (внутри — балансировка тегов) и отправляется с `parse_mode=HTML`; при отказе Telegram разметка
   отбрасывается и сообщение уходит как обычный текст.
7. Все записи `audit.log` за один запрос (`question/answer`, `sql_llm`/`sql_manual`, `turn_summary`) связаны общим `turn_uid` — по нему можно восстановить полный
   ход: вопрос, цепочку SQL и финальный ответ.

**Ошибки SQL и отказы в LLM-ветке.** Полный текст ошибки выполнения запроса, а также причина отказа `validate_sql` и RBAC возвращаются модели tool-сообщением с
инструкцией «Исправь SQL и повтори» (для ошибок выполнения — «прочитай текст ошибки и исправь SQL … не меняй тему», для таймаута — «упрости запрос (меньше JOIN,
уже WHERE) и повтори, не меняя тему»): модель исправляет запрос (опечатка в имени таблицы, лишняя колонка в `GROUP BY`, несуществующее поле, слишком тяжёлый
запрос), а не теряет контекст. Сам текст причины отказа (`reason`/`rbac_msg`) не изменяется. Пользователь видит только финальный ответ; ветка `/sql` не
затронута — там ошибка показывается пользователю.

**Обрыв генерации (`finish_reason="length"`).** Если модель упёрлась в лимит `max_tokens` (например, на длинном аналитическом выводе), ядро не отдаёт
пользователю обрубок: оно берёт последние 150 символов сгенерированного текста, делает второй запрос к LLM с просьбой продолжить ровно с этого места, склеивает
части и отдаёт цельный ответ. Это позволяет держать `max_tokens` небольшим (например, 3000) для экономии токенов и при этом получать полные ответы.

## 🗄️ 4. Работа с базами данных

- **Шаблоны в `config/databases.yaml`**: реальные значения подставляются из `.env` через `${VAR}`.
- **Ограничения на стороне СУБД.** Бот должен работать под пользователем БД, у которого есть **только права `SELECT`**. `readonly: true`, валидатор SQL и
  проверка сложности — дополнительные барьеры, но **не замена** правам на уровне БД (см. раздел 4.1).
- **SQL-комментарии:** перед отправкой запроса в БД комментарии вырезаются (`strip_sql_comments` — только вне строковых литералов); валидатор при этом корректно
  обрабатывает SQL-комментарии, в том числе без пробела после `--`.
- **Таймауты:** `SQL_QUERY_TIMEOUT` (по умолчанию 15 секунд) прерывает тяжёлые запросы:
    - **MySQL:** `SET SESSION MAX_EXECUTION_TIME` (только MySQL 5.7.8+, не MariaDB). Ставится через `init_command` при создании пула — то есть на каждое
      соединение, **в том числе при `readonly: true`** (несколько простых `SET SESSION` склеиваются в один запрос).
    - **MariaDB:** вместо `MAX_EXECUTION_TIME` бот автоматически выставляет `SET SESSION max_statement_time` (в секундах). Для этого в `databases.yaml` нужно
      указать `is_mariadb: true`.
    - **Клиентская страховка:** для MySQL — `asyncio.wait_for(timeout=SQL_QUERY_TIMEOUT+2)` вокруг выполнения. Это **не отменяет** серверный запрос (aiomysql не
      шлёт `KILL QUERY`), а лишь снимает ожидание в Python; серверный таймаут (`MAX_EXECUTION_TIME`) остаётся основной защитой.
- **Ожидание блокировок (MySQL/MariaDB):** `MAX_EXECUTION_TIME` и `max_statement_time` **не запускают таймер**, пока запрос ждёт блокировку. Поэтому в тот же
  `init_command` добавляются:
    - `SET SESSION innodb_lock_wait_timeout = <LOCK_WAIT_TIMEOUT>` — ограничивает ожидание InnoDB row-level lock;
    - `SET SESSION lock_wait_timeout = <LOCK_WAIT_TIMEOUT>` — ограничивает ожидание metadata lock (MDL).
      Значение `LOCK_WAIT_TIMEOUT` берётся из env (по умолчанию 5 секунд). Если значение <= 0 — используется 5 и пишется warning в лог.
- **Режим транзакций read-only (выставляется при `readonly: true`):**
    - **MySQL:** `SET SESSION transaction_read_only = 1` (при `readonly: true`, включая MariaDB). Серверный таймаут и `lock_wait_timeout` выставляются в том же
      `init_command`: несколько `SET SESSION` склеиваются через `; `. `CLIENT.MULTI_STATEMENTS` включается **только если `init_cmd` содержит `;`** (то есть
      когда `SET SESSION` действительно несколько) — иначе `client_flag=0`, чтобы не расширять поверхность атаки. Пользователь БД с правами только `SELECT`
      по-прежнему рекомендуется как основной барьер.
- **MariaDB:** установите `is_mariadb: true` в `databases.yaml`. Бот не будет ставить `MAX_EXECUTION_TIME` (MariaDB его не понимает) и вместо него выполнит
  `SET SESSION max_statement_time = <SQL_QUERY_TIMEOUT>`. `innodb_lock_wait_timeout` и `lock_wait_timeout` ставятся и для MariaDB.
- **Multi-schema:** одна MySQL-БД может содержать несколько схем. Список задаётся в `databases.yaml` (`schemas: auto` или явный список), исключения —
  `exclude_schemas`. Результат кэшируется на `SCHEMA_CACHE_TTL_SEC` (по умолчанию 3600 сек). Таблицы в промпте и в `get_table_list()` возвращаются
  fully-qualified (`schema.table`); `get_table_schema()` принимает `(db, table, schema)`. Для `schemas: auto` поддерживается только MySQL. **При сбое
  `schemas: auto` возвращается `[]`** (а не fallback-схема): LLM увидит «—» и не будет генерировать SQL по несуществующей таблице. Пустой список **не
  кэшируется** — при восстановлении БД следующий вызов снова опросит `information_schema`.
- **init_statements:** необязательный список SQL-команд в `databases.yaml`, которые выполняются при создании **каждого** соединения MySQL-пула. Поддерживается
  подстановка `{timeout}` (= `SQL_QUERY_TIMEOUT`, сек). Readonly, таймаут и `lock_wait_timeout` бот выставляет сам; `init_statements` — только для
  дополнительных настроек сессии. «Простые» `SET SESSION` склеиваются в один запрос через `; `. `CLIENT.MULTI_STATEMENTS` включается **только если итоговый
  `init_cmd` содержит `;`** (то есть когда команд действительно несколько) — иначе флаг `0`, чтобы не расширять поверхность атаки. **Ограничение:** не
  используйте `;` внутри строковых литералов — `MULTI_STATEMENTS` разорвёт команду. Бот пишет WARNING, если `;` встречается вне литералов (это может быть
  намеренно — несколько `SET SESSION` — но чаще ошибка).

### 4.1. 🔐 Безопасность базы данных

⚠️ **ВАЖНО:** Для безопасности бот должен подключаться к базе данных под пользователем, у которого есть **ТОЛЬКО права на `SELECT` (чтение)**. Параметр
`readonly: true` в `databases.yaml` **не заменяет** права БД, он лишь выставляет режим транзакций (`SET SESSION transaction_read_only = 1`). Если у пользователя
БД есть права на запись, скомпрометированная LLM может изменить данные.

Валидатор SQL (`validate_sql`), RBAC-гард и проверка сложности (`check_complexity`) — лишь дополнительный барьер; они не заменяют ограничения прав на стороне
СУБД и не гарантируют неизменность данных.

**Проверка при старте:** при создании MySQL-пула бот выполняет `SHOW GRANTS FOR CURRENT_USER()` и пишет **WARNING в `security.log`**, если у пользователя есть
права на запись (`INSERT`, `UPDATE`, `DELETE`, `CREATE`, `DROP`, `ALTER`, `ALL PRIVILEGES`) **или админские привилегии** (`FILE`, `SUPER`, `PROCESS`, `RELOAD`,
`SHUTDOWN`, `EXECUTE`) — последние не дают записи в таблицы, но дают управление сервером. Проверка **не блокирует запуск** — ответственность за правильные
гранты всё ещё на админе, но WARNING виден сразу при старте (и в `security.log`, и в консоли). Если `SHOW GRANTS` не удалось выполнить (нет прав на сам
`SHOW GRANTS`, ошибка соединения) — пишется WARNING в app-лог, запуск продолжается.

**Почему это важно:** все слои защиты (validator, rbac, complexity, technical_filter, readonly) работают **в Python**. Если админ ошибётся с грантами,
единственный барьер, который нельзя обойти из кода — права на стороне СУБД — будет отсутствовать. WARNING при старте делает эту ошибку видимой, но не исправляет
её автоматически.

### 4.2. 🩺 Диагностика тяжёлых запросов (`slow_query_log`) — на стороне админа БД

`MAX_EXECUTION_TIME`, `max_statement_time` и `lock_wait_timeout` — это **защита**, но она не всегда срабатывает (например, запрос может «проскочить» проверку
таймера в некоторых фазах выполнения). Для **диагностики** инцидентов админу БД рекомендуется включить `slow_query_log`:

**MySQL:**

```sql
SET GLOBAL slow_query_log = 'ON';
SET GLOBAL long_query_time = 30;          -- порог в секундах
SET GLOBAL slow_query_log_file = '/var/log/mysql/slow.log';
-- Опционально: логировать и запросы без индексов
SET GLOBAL log_queries_not_using_indexes = 'ON';
```

**MariaDB:** аналогично, но имя файла может отличаться в зависимости от сборки; проверьте `SHOW VARIABLES LIKE 'slow_query_log_file';`.

**Рекомендации:**

- Подключить бота под **отдельным пользователем БД** (например, `repdix_ro`), чтобы в `slow.log` было видно `user: repdix_ro` и алерт срабатывал именно на
  запросы бота, а не на всю БД.
- Настроить внешний алерт (например, `pt-query-digest` раз в 5 минут или простой скрипт, который парсит `slow.log` и шлёт уведомление при `Query_time > 30`).
- **`slow_query_log` — это диагностика, а не защита.** Он не остановит запрос. Он нужен, чтобы **после** инцидента понять, что произошло.

### 4.3. 🗃️ Миграции схемы БД телеметрии (`db_migrate.py`)

Схема БД телеметрии (`db_repdix` / `db_repdix_dev`) эволюционирует двумя путями:

- **новые таблицы** создаёт приложение само (`CREATE TABLE IF NOT EXISTS` в `TelemetryStore.start()`) — действий не требуется;
- **изменения существующих таблиц** (колонки/индексы через `ALTER`, SQL-бэкфиллы через `UPDATE`) — нумерованными SQL-миграциями из каталога
  `migrations/` (`VNNN__описание.sql`, имена Flyway-совместимы), которые применяет корневой скрипт `db_migrate.py` по порядку.

История применения — в таблице `schema_migrations` (создаётся самим раннером): версия, описание, SHA-256 файла на момент применения, метка времени и полный
текст миграции (аудит «что именно выполнено на БД»).

**Режимы** (запуск из корня проекта; настройки — те же `DB_REPDIX_*`, что и у телеметрии, `.env` загружается автоматически).
Флаги режимов взаимно исключают друг друга — за один запуск один режим:

| Команда (префикс `pipenv run python db_migrate.py`) | Что делает | Что трогает |
|---|---|---|
| *(без флагов)* | применить все ожидающие миграции по порядку номеров, записать историю в `schema_migrations` | **целевую БД**: DDL + журнал |
| `--status` | показать применённые/ожидающие, расхождения checksum, нарушения порядка | ничего (только чтение) |
| `--dry-run [--db NAME]` | напечатать в stdout SQL-скрипт ожидающих миграций (для ревью: `> release.sql`) | ничего (только чтение) |
| `--diff [PROD_DB]` | сверить схемы на одном сервере: A = `DB_REPDIX_NAME` из `.env` (dev), B = `PROD_DB` (по умолчанию `db_repdix`) | ничего (только чтение) |
| `--generate [PROD_DB]` | сравнить схемы и записать **черновик** `migrations/VNNN__schema_sync.sql` (только аддитивное — см. сценарий Б) | ничего (создаётся только файл) |
| `--new "описание"` | создать файл-заготовку новой миграции `VNNN__slug.sql` | ничего (создаётся только файл) |
| `--mark-applied N` | отметить версию N применённой в журнале **без выполнения SQL** | только журнал БД |

Флаг `--db NAME` переопределяет целевую БД там, где она нужна (применение, `--status`, `--dry-run`). По умолчанию — `DB_REPDIX_NAME` из `.env` (на dev-машине это `db_repdix_dev`); прод применяется только явным
`--db db_repdix`. dev- и прод-БД лежат на одном MySQL-сервере, поэтому прод — обычный запуск с dev-машины (нужны права DDL у пользователя `DB_REPDIX_USER` на проде).

**Порядок работы — сценарий А: миграция пишется руками** (когда изменение не покрывается автогенерацией: смена типов/DEFAULT, бэкфиллы с логикой, переименования, деструктив через отдельные скрипты):

1. `--new "добавить колонку X в turns"` — создана заготовка `migrations/VNNN__slug.sql`; заполнить её (`ALTER`, `UPDATE`-бэкфиллы; правила — ниже);
2. `pipenv run python db_migrate.py` — применить на **dev** (целевая БД — из `.env`). ⚠️ Не выполнять те же `ALTER` на dev руками: их выполнит раннер, иначе на следующем прогоне будут дубли колонок;
3. `--status` — убедиться: на dev ничего не ждёт, предупреждений checksum/порядка нет;
4. `--diff` — убедиться: dev и прод различаются **только** написанным изменением (побочный дрейф здесь же виден и чинится отдельной миграцией);
5. `--dry-run --db db_repdix > release.sql` — SQL-скрипт изменений прода на ревью (вычитается глазами, коммитится в PR вместе с миграцией);
6. после ревью: `--db db_repdix` — применить на **прод** (явный ручной шаг; при сбое посередине миграция не отмечается применённой — исправить и перезапустить);
7. `--diff` — контрольная сверка: схемы совпадают; затем обычный деплой.

**Порядок работы — сценарий Б: черновик из сравнения схем** (схема dev уже изменена, изменение аддитивное):

1. `--generate` — сравнить dev↔прод (список таблиц — `information_schema`, определения — `SHOW CREATE TABLE`) и записать черновик `migrations/VNNN__schema_sync.sql`. БД **не меняются**; если DDL таблицы недоступен или схемы совпадают по имени — ошибка, черновика нет (fail-closed);
2. вычитать черновик: лишние инструкции убрать, **UPDATE-бэкфиллы дописать руками** (генератор их не создаёт), проверить шапку «требует ручного внимания» — туда попадают сменённые определения колонок, объекты только в проде (дрейф), PRIMARY KEY и любой деструктив: важное из этого дописать в черновик самому либо оформить отдельным скриптом;
3. `--mark-applied NNN` (номер из имени черновика) — зафиксировать версию на **dev** без выполнения SQL: схема dev уже актуальна, повторное применение упало бы на дублях;
4. шаги 3–7 сценария А: `--status` → `--diff` → `--dry-run --db db_repdix` → `--db db_repdix` → контрольный `--diff`.

**Что генерирует `--generate` и что нет.** Генерируются только аддитивные инструкции в порядке «новые таблицы → новые колонки → новые индексы»: таблицы, отсутствующие в проде (дословный DDL dev с `IF NOT EXISTS`), колонки общих
таблиц (определение дословно из dev, с `COMMENT`/`DEFAULT`), индексы (`CREATE [UNIQUE] INDEX`, в т.ч. составные). Не генерируется ничего, где нужно угадать намерение, — такие пункты списком идут в шапку черновика.

**Правила миграций** (подробно — в docstring `db_migrate.py`):

- только аддитивные и forward-only: откат (down) не поддерживается; деструктивные переезды (прецедент — отработавший разовый скрипт uid-миграции, удалён из репозитория) — отдельные ревью-скрипты;
- DDL в MySQL **не транзакционный**: при сбое посередине миграция не отмечается применённой — исправь текст и запусти заново; внутри файла по возможности
  делай инструкции идемпотентными (`CREATE TABLE/INDEX IF NOT EXISTS`);
- **файл после применения не редактировать**: checksum фиксируется в `schema_migrations`, расхождение — ошибка раннера;
- fresh-БД, созданная приложением (`start()` сразу даёт актуальную схему), раннером не прогоняется: `--mark-applied` по всем версиям либо не запускать;
- бэкфиллы, которым нужен Python (например, sha256-нормализация — `backfill_question_norm.py`), остаются отдельными разовыми скриптами; миграция-DDL
  ссылается на них комментарием.

### 4.4. 📇 Индексы аналитической БД (`db_analysis`)

Аналитические таблицы `db_analysis` (источник данных для запросов бота) живут отдельно от схемы телеметрии и раннером `db_migrate.py` не управляются. Их
индексы создаются вручную под пользователем БД с правом `ALTER` на `db_analysis` (учётка бота `repdix_ro` только читает): DDL — онлайн
(`ALGORITHM=INPLACE, LOCK=NONE`), перед каждым `ALTER TABLE ... ADD INDEX` проверяется наличие индекса в `information_schema.statistics`
(идемпотентность). Ранее автоматизировавший это скрипт `db_analysis_indexes.sql` из репозитория удалён — индексы применены на проду.

Индексы закрывают тяжёлые срезы по `center_name` + `appointment_date`/`month_label`/`appointment_year`/`appointment_month`/`year_week` в
`pbi_appointments_nomenclature` (~0,9 млн строк) и фильтры по `reason_date`/`campaign_city` в `pbi_not_recording_reasons_daily` (~283 тыс. строк). После
создания проверить план: `EXPLAIN` для запроса с `center_name IN (...) AND appointment_date = ...` должен показывать `type=range/ref` и использование
соответствующего индекса вместо `type=ALL`.

## 🧠 5. Работа с моделями и AI-Агент

### 5.1. Agent Loop (Цикл агента)

В `engine.py` реализован цикл `while step < max_steps`. Лимит шагов задаётся переменной окружения `AGENT_MAX_STEPS` (по умолчанию 10, минимум 1): пяти шагов не
хватало сложным вопросам (несколько SQL подряд + финальный вывод). Модель может: изучить структуру таблиц (из системного промпта), выполнить несколько
SQL-запросов, сравнить результаты и написать бизнес-вывод. Если цикл оборвался по лимиту и модель так и не вернула текст, в лог пишется
`WARNING "Agent loop reached max_steps"` с полями `steps`, `max_steps`, `user_id`; затем модели отправляется system-сообщение с требованием написать финальный
ответ (без инструментов). **Важно:** В цикле сообщения модели обязательно передаются с ролью `"tool"` и `tool_call_id`, иначе DeepSeek вернёт ошибку 400.

В системный промпт добавлено правило обрамления идентификаторов MySQL обратными кавычками. При формировании простых ответов имена таблиц скрываются от
пользователя. Для экономии токенов в `config/models.yaml` можно задать `max_tokens` (лимит длины ответа). Если модель всё же упрётся в него
(`finish_reason="length"`), ядро автоматически сделает второй запрос и допишет ответ (см. п. 3.2 «Обрыв генерации»).

**Неизвестные инструменты:** если LLM вернула `tool_call` с именем, отличным от `execute_sql`/`get_relations`, ядро логирует WARNING и возвращает модели
tool-сообщение `Ошибка: неизвестный инструмент '<name>'` (без выполнения).

### 5.2. Chain of Thought (Прозрачность)

Перед каждым вызовом инструмента модель пишет краткое пояснение. **Как это работает:** В `ChatMessage` есть `status_callback`. `telegram_adapter.py` отправляет
эти статусы пользователю (вида `🤖 Сейчас посмотрю структуру...`). В `engine.py` текст перехватывается и отправляется через колбэк. Автоматическая обрезка
статусов в ядре удалена (метод `_shorten_text` больше не используется), поэтому статусы отправляются как есть; HTML-разметка в Telegram сохраняется после
`sanitize_telegram_html`. `cli_adapter.py` печатает статусы с отступом. Ответы Telegram отправляются с `parse_mode=HTML`.

**Важно:** если модель вернула `tool_calls`, но пустой `content`, статус формируется как `🤖 Выполняю <tool_name>...`. Если `content` непустой — он очищается от
HTML-тегов и схлопывается в одну строку (статусы — plain text).

**Троттлинг статусов:** чтобы не спамить пользователя при длинных цепочках SQL, промежуточные статусы отправляются не чаще, чем раз в `STATUS_MIN_INTERVAL_SEC`
секунд (по умолчанию 10). Счётчик сбрасывается при завершении запроса. Финальный ответ отправляется всегда.

### 5.3. Инструменты модели (Tool Calling)

Доступны инструменты:

- `execute_sql` — для сложных аналитических SELECT-запросов. Перед выполнением проходит `validator.validate_sql`, `rbac_guard.validate_sql` и
  `sql_complexity.check_complexity`.
- `get_relations` — узнать связи таблиц. Проходит проверку `is_technical_qualified` для имени таблицы и RBAC через `validate_sql("SELECT 1 FROM <table>")`. Имя
  таблицы перед подстановкой в `validate_sql` оборачивается в обратные кавычки (`safe_table`), иначе `sqlglot` падает на спецсимволах или составных именах.
  Связи фильтруются: технические колонки и таблицы-цели (`ref_table`) скрываются.
- **⚠️ Важно:** `SHOW COLUMNS` и `SHOW TABLES` **не пройдут** `validator.validate_sql` — только `SELECT` и `WITH`. Полный список доступных таблиц всегда в промпте
  (каталог имён), поля описаны только для части таблиц.

### 5.4. Управление историей, контекстом и долгосрочной памятью

- **Каталог таблиц + динамическая схема:** в промпт **всегда** входит каталог всех имён таблиц, доступных пользователю, с группировкой по схемам (RBAC-фильтр):
  модель видит таблицы во всех схемах и не «терляет» их при смене темы. Поля передаются только для таблиц, упомянутых в вопросе, последних N сообщениях истории
  (`ENGINE["schema_history_messages"]` в `app/core/settings.py`, по умолчанию 4) или последнем SQL (экономия контекста); если совпадений нет — только каталог без полей. Поиск таблиц для полей: прямое упоминание (полное имя или сегменты через
  `_`), смысловые подсказки (`центр` → `center`/`centers`, `выручк` → `revenue`/`appointment`/`sales` и т.п. — словарь `ENGINE["table_keyword_hints"]`).
- **Детерминированный поиск таблицы:** сообщение из одного имени (например, `demo_asr_training_src` или `db_demo2.demo_queue_transcrib`) обрабатывается алгоритмом
  без LLM: имя ищется по **всем доступным пользователю схемам** (не только в схеме по умолчанию); таблица существует, но доступа нет — отказ «⛔» (консистентно с
  RBAC); не найдена — ответ с предложением похожих доступных имён. Структура и «последняя дата» запрашиваются только после RBAC-гейта.
- **Auto-Compact:** при достижении порога `ENGINE["auto_compact_ratio"]` (по умолчанию 60%) лимита контекста первые 4 сообщения истории сжимаются LLM в краткое резюме (не более 4 предложений). Резюме хранится
  только в `state.summary` (и в Redis `repdix:history:{user_id}`) и инжектится в системный промпт **один раз** — `system`-сообщение в историю не кладётся.
  При повторном сжатии прежнее резюме обновляется, а не сжимается заново (защита от «резюме резюме»). При недоступности LLM история остаётся нетронутой.
- **Жёсткая обрезка:** при превышении порога `ENGINE["overflow_ratio"]` (по умолчанию 80%) история обрезается до 2 последних сообщений; при повторном переполнении — ошибка с просьбой использовать `/compact` или
  `/clear`.
- **Единая оценка токенов:** гейт порогов и `/tokens` считают токены одной оценкой (`chars // ENGINE["chars_per_token"]`, по умолчанию 3, `_estimate_tokens`). Гейт считает не всю историю, а только тот
  срез, который реально уйдёт в промпт: хвост `MAX_HISTORY` сообщений без `system`-сообщений, с фиксированной надбавкой за изображение
  (`ENGINE["image_tokens_estimate"]`, по умолчанию ~1200 токенов).
  `/tokens` дополнительно показывает размер последнего собранного промпта (система+история+вопрос).
- **Размер истории:** в промпт попадает не более последних `MAX_HISTORY` сообщений истории (по умолчанию 10, минимум 2).
- **Фото (vision):** Telegram-адаптер скачивает фото (не больше `MAX_IMAGE_BYTES`, по умолчанию 10 МБ; при превышении — ответ «Изображение слишком большое») и
  кодирует его в base64; `engine` отправляет его модели как `image_url` (`data:image/jpeg;base64,...`). Детерминированная ветка «имя таблицы» при наличии
  изображения не срабатывает: текст считается подписью к фото.
- **Долгосрочная память:** пользователь может сохранять факты (`/remember`, кнопка «Добавить») в Redis (TTL 30 дней). Факты добавляются в системный промпт, и
  LLM обязана учитывать их как постоянные фильтры (например, «работаю только с центром X»).
- **Управление памятью:** команда `/memory` выводит список фактов с Inline-кнопками (Изменить, Удалить, Добавить, Очистить всё). Callback'и привязаны к хэшу
  текста факта (`md5[:8]`), а не к индексу, чтобы избежать смещения при удалении. Подпись кнопки обрезается до 30 символов.
- **Оценка ответов:** под итоговым аналитическим ответом — кнопки 👍/👎 (`engine.rate_turn`, хранение — `db_repdix.turn_feedback`); после оценки клавиатура
  заменяется на «✅ Оценено» + «💬 Комментарий» (комментарий — FSM-ввод, отмена `/stop`). Callback'и несут `user_id` автора — быстрый фильтр «только автор
  вопроса» в групповых чатах; финальная проверка владельца — по мете хода. CLI-адаптер кнопки игнорирует (оценка — Telegram-only).
- **`/clear`** — очищает только историю диалога (долгосрочная память сохраняется).
- **`/reset`** — полный сброс: история, память, `last_sqls`.
- **`/compact`** — принудительное сжатие всей истории в резюме (та же логика, что у auto-compact: обновляет прежнее резюме; при успехе история обнуляется,
  резюме остаётся в `state.summary` и Redis). При ошибке LLM — сообщение «Не удалось сжать историю», история не изменена.
- **`/stop`** — прерывание текущего анализа (отмена `asyncio.Task`). Задачи, запущенные **после** рестарта, отменяются нормально. Задачи, запущенные **до**
  рестарта, не «докручиваются»: объекты `asyncio.Lock` и `current_task` не сериализуются в Redis (см. раздел 9). В CLI сам `/stop` уходит в LLM — используйте
  `Ctrl+C` (аналог `/stop`).

## 🛡️ 6. Управление доступом (Модерация и RBAC)

Доступ к боту строго контролируется:

1. **Администраторы** (указаны в `ADMIN_USERS` в `.env` или имеют роль `admin` в `users.yaml`) имеют доступ ко всему. При старте `user_manager.sync_admins()`
   гарантирует, что все ID из `.env` имеют `is_active: true` и `roles: ["admin"]`. Админам `/sql` доступен автоматически (роль `sql_executor` не нужна).
2. **Обычные пользователи** при первом `/start` проходят интервью (ФИО, Отдел, Цель). Данные сохраняются в `config/users.yaml` (с флагом `is_active: false`).
   Пока админ не одобрит заявку, бот не пустит пользователя к LLM. **Файл перечитывается «на лету» (hot-reload по mtime) при каждом запросе, перезапуск не
   нужен.**

   > ⚠️ Не редактируйте `config/users.yaml` вручную, пока бот работает — используйте `/users`. `_save_users_yaml` делает `os.replace`, и ручные правки могут
   быть перезаписаны.
3. **Модерация:** админ получает уведомление с кнопками «✅ Одобрить» / «❌ Отклонить». После отклонения появляется кнопка «🔄 Сбросить статус» — она **удаляет**
   пользователя из `users.yaml`, чтобы он мог подать заявку заново (`reject_user` этого не делает). **После одобрения с ролями** все остальные админы (env из `ADMIN_USERS` и
   с ролью `admin` в `users.yaml`) получают уведомление «кто кого одобрил и с какими ролями» (`_notify_admins_of_approval`; fail-soft — ошибка доставки одному админу не
   мешает остальным). **Блокировка отзывает роли:** `reject_user` и
   `toggle_user_active` (при блокировке) очищают `roles` — иначе заблокированный пользователь с сохранёнными ролями (включая `sql_executor`) продолжил бы иметь
   доступ к `/sql`. Разблокировка **не** восстанавливает роли автоматически — админ назначает заново (осознанно).
4. **Проверка `is_active` в `engine.process_message`:** для **всех** команд, кроме `/start` и `/help`. Заблокированный/неодобренный пользователь получает
   «заявка на рассмотрении у администратора» на `/db`, `/model`, `/settings`, `/sql`, `/remember`, `/memory` и т.д. Это закрывает сценарий, когда
   `handle_message` (telegram_adapter) пропускал сервисные команды мимо `is_user_active`.
5. **RBAC (Role-Based Access Control):** В `config/roles.yaml` описываются роли и права на таблицы/поля. `RBACGuard` физически блокирует запросы к запрещённым
   таблицам и полям. Проверка идёт по полному имени `schema.table`; `SELECT *` запрещён, если у таблицы есть `excluded_columns` **или** явный белый список
   `allowed_columns` (защита от утечки полей вне списка). При отказе именно из-за `SELECT *` ядро пробует развернуть звёздочку в разрешённые поля
   (`expand_select_star`) и повторить проверку — безопасность при этом не ослабляется (подставляются только разрешённые поля; технические поля отбрасываются).
   Правила могут задаваться как для конкретных таблиц, так и в виде `schema.*` — `RBACGuard` разворачивает такие шаблоны в разрешённые таблицы с учётом
   метаданных БД. **Порядок проверки:** точное `schema.table` → `*` (все таблицы) → `schema.*` (все таблицы схемы) → короткое имя **только если схема в SQL не
   указана**. Правило без схемы не даёт доступа к одноимённой таблице в другой схеме. **COUNT (\*)** не блокируется правилом `excluded_columns`/
   `allowed_columns`: агрегат не возвращает поля, поэтому `SELECT COUNT(*) FROM t` разрешён даже если у `t` есть скрытые поля. **Неквалифицированные колонки при
   нескольких таблицах:** требуем, чтобы колонка была разрешена **во ВСЕХ** таблицах запроса (или имела wildcard). Это закрывает
   `SELECT secret_col FROM t1 JOIN t2`, где `t1` разрешает `secret_col`, а `t2` — нет.
6. **Роль `sql_executor` (право на `/sql`).** Отдельная роль, которая даёт право выполнять `/sql <query>` — ручной SELECT в обход LLM-агента. **⚠️ ОПАСНО:**
   `/sql` не проходит `check_complexity` (см. раздел 9), но добавляет авто-LIMIT (`engine._apply_sql_limit`; правила — как в LLM-ветке), пишется только в
   `logs/manual_sql.log`. Роль **не даёт** доступа к таблицам —
   RBAC проверяет таблицы по остальным ролям (viewer/analyst/sales_manager/…). Выдавать **только надёжным пользователям**, понимающим SQL и последствия тяжёлых
   запросов. При блокировке (`reject_user` / `toggle_user_active`) роли очищаются автоматически, включая `sql_executor`; разблокировка **не** восстанавливает
   роли — админ назначает заново. Админам роль не нужна — `/sql` доступен автоматически.
7. **Защита от P2SQL:** `RBACGuard` блокирует доступ к системным таблицам (`information_schema`, `pg_catalog`, `sqlite_master`) в любом месте AST (включая
   подзапросы и UNION) — **до** применения RBAC-правил, wildcard `*` их не открывает. `validator.py` работает в режиме fail-closed: любая ошибка парсинга
   `sqlglot` — отказ.
8. **Защита админов:** `add_user` игнорирует заявки от env-админов и от пользователей с ролью `admin` в YAML. `delete_user` не удаляет env-админов.
   `set_user_roles`, `toggle_user_active` не трогают env-админов. `/users` (админ-панель) доступна **только env-админам** (не просто `role: admin` в YAML).
9. **Ограничения доступа к данным (`meta.restrictions`):** ортогональны ролям — действуют для **всех** пользователей, включая админов. Поля-ограничения
   (колонки БД), их описания и допустимые значения описаны в локальном конфиге `config/restrictions.yaml` (шаблон — `restrictions.yaml.example`;
   подробности — §8.8). Движок встраивает фильтр `field IN (...)` в **оба** пути SQL (LLM-ветка и `/sql`) до выполнения (`restrictions_guard.py`);
   реестр колонок — `restrictions_registry.py` (information_schema, fail-closed). Пустые/отсутствующие ограничения = полный доступ к данным.
   Выдача: мастер одобрения заявки (шаг «🔒 Ограничения данных») и админ-панель `/users` (кнопка на карточке пользователя). UI берёт описания и значения
   только из конфига — в коде адаптера поля не захардкожены.

## 🛠️ 7. Служебные команды

| Команда                   | Описание                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
|---------------------------|---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| `/start`                  | Запуск бота / регистрация / приветствие. Доступна всем (нужна для регистрации).                                                                                                                                                                                                                                                                                                                                                                                     |
| `/stop`                   | **Прервать текущий анализ** (отменяет фоновую задачу). Работает только для задач, запущенных в текущем процессе (см. раздел 9). В CLI сам `/stop` уходит в LLM — используйте `Ctrl+C`.                                                                                                                                                                                                                                                                              |
| `/help`                   | Справка (читается из `config/help.md`; показываются только команды, доступные пользователю — см. §8.7). Доступна всем.                                                                                                                                                                                                                                                                                                                                                                                                                |
| `/db`, `/db <name>`       | Текущая БД / выбор новой. При выборе выводится схема по умолчанию. Требует `is_active` (кроме `/start`/`/help`).                                                                                                                                                                                                                                                                                                                                                    |
| `/model`, `/model <name>` | Текущая модель / переключение (регистронезависимо). Разрешает сокращённое имя (точное совпадение без учёта регистра или уникальный префикс `<short>_`). Требует `is_active`.                                                                                                                                                                                                                                                                                        |
| `/models`                 | Список доступных моделей из `models.yaml`. Требует `is_active`.                                                                                                                                                                                                                                                                                                                                                                                                     |
| `/sql <query>`            | Выполнить SQL вручную. **Только для активных пользователей с ролью `sql_executor` (или админов).** Проходит `validator` + RBAC. **⚠️ `check_complexity` не применяется** (см. раздел 9). Каждый вызов пишется в `logs/manual_sql.log` (полный SQL, `user_id`, `db_name`, длительность, результат) через `app/core/manual_sql_audit.py`. Технические таблицы/колонки блокируются и для админов. При отказе по `SELECT *` — авторазвёртывание (`expand_select_star`). |
| `/history`                | Показать историю диалога (первые 300 символов каждого сообщения). Требует `is_active`.                                                                                                                                                                                                                                                                                                                                                                              |
| `/compact`                | Сжать историю (LLM-резюме; при недоступности LLM — сообщение об ошибке, история не теряется). Требует `is_active`.                                                                                                                                                                                                                                                                                                                                                  |
| `/clear`                  | Полностью очистить историю (память сохраняется). Требует `is_active`.                                                                                                                                                                                                                                                                                                                                                                                               |
| `/reset`                  | Полный сброс: история + память + `last_sqls`. Требует `is_active`.                                                                                                                                                                                                                                                                                                                                                                                                  |
| `/remember <текст>`       | Запомнить факт в долгосрочную память. Требует `is_active`.                                                                                                                                                                                                                                                                                                                                                                                                          |
| `/memory`                 | Показать память (с кнопками управления). Требует `is_active`.                                                                                                                                                                                                                                                                                                                                                                                                       |
| `/forget <номер>`         | Удалить факт по номеру (текстовая команда). Требует `is_active`.                                                                                                                                                                                                                                                                                                                                                                                                    |
| `/tokens`                 | Показать расход токенов контекста: история и последний промпт той же оценкой, что и гейт переполнения (`chars // 3`). Требует `is_active`.                                                                                                                                                                                                                                                                                                                          |
| `/settings`               | Текущие настройки (БД, модель, лимиты, доступные БД/модели/схемы, схема по умолчанию, таймаут SQL). Требует `is_active`.                                                                                                                                                                                                                                                                                                                                            |
| `/faq [дней]`             | **Только администраторы.** Отчёт по частым вопросам за период (по умолчанию 30, аргумент 1–365) из MySQL-телеметрии (`app/core/faq_report.py`): вопросы нормализуются (числа/даты → `#`, регистр/пунктуация не важны) и группируются; для топ-10 групп — частота, средние шаги/длительность/токены, дата последнего появления и полный список исходных вопросов группы с идентификаторами хода `turns.uid` (визуальный кап текста вопроса; при переполнении сообщение разбивается). Отчёт — инструмент наблюдения: счётчики журнала действий за период (`db_repdix.faq_actions`, fail-soft: ошибка чтения → отметка «данные недоступны»), распределение размеров групп (одиночные/2/3+); метрика «доля approve без ручной правки представителя» помечена как недоступная (сигнал не собирается). Read-only, без LLM; команды и пустые вопросы в отчёт не попадают. Подкоманды: `/faq list` — курируемые примеры «вопрос → проверенный SQL» (MySQL `db_repdix.faq_examples`); `/faq approve <№ группы из отчёта>` — сохранить пример (SQL берётся из телеметрии, повторный approve обновляет); `/faq drop <№ примера>` — удалить. Похожие примеры (до 3) автоматически инъектируются в системный промпт LLM-ветки (`app/core/faq_store.py`). Успешные approve фиксируются в журнале действий `db_repdix.faq_actions` (`app/core/faq_journal.py`, fail-open). |
| `/feedback [дней]`        | **Только администраторы.** Отчёт по оценкам ответов 👍/👎 за период (по умолчанию 30, аргумент 1–365) из MySQL `db_repdix.turn_feedback` (`app/core/feedback_store.py`): всего оценок и доля плохих, разрез по моделям (флаг «⚠» при доле 👎 ≥25% на выборке ≥3 оценок) и последние плохие оценки с комментариями. Read-only, без LLM. Оценки ставят пользователи кнопками 👍/👎 под итоговым аналитическим ответом (комментарий — после оценки). |
| `/errors [дней]`          | **Только администраторы.** Отчёт по ошибкам и таймаутам SQL-запросов за период (по умолчанию 30, аргумент 1–365) из MySQL `db_repdix.sql_errors` (`app/core/sql_error_store.py`): всего и разрез по типам (таймауты / ошибки БД / прочие), по БД и моделям, последние события с `turn_uid` для сверки с ходами. Read-only, без LLM. Падения `execute_query` пишутся движком автоматически из `except`-веток (agent loop и `/sql`); в `turns` они не видны (там только успешные SQL хода). |
| `/users`                  | **Только env-админы.** Админ-панель: список пользователей с пагинацией, карточка (включая текущие ограничения данных), изменение ролей, **ограничения доступа к данным** (поля и значения — из `config/restrictions.yaml`), блокировка/разблокировка, удаление.                                                                                                                                                             |

**CLI-адаптер** дополнительно поддерживает локальные команды: `:help`, `:clear`, `:quit` (или `:q`, `exit`). `Ctrl+C` отменяет текущий запрос (аналог `/stop`; сам
`/stop` в CLI уходит в LLM). При старте CLI предупреждает, если `CLI_USER_ID` не админ (RBAC заблокирует таблицы). Проверка `is_active` в
`engine.process_message` действует и для CLI: неадмин с `is_active: false` получит «заявка на рассмотрении» (это ожидаемо — CLI_USER_ID должен быть админом).

## ⚙️ 8. Инструкция по настройке

### 8.1. Локальная разработка

1. Установите Python 3.12 и Pipenv.
2. `pipenv install --dev`.
3. Создайте `.env` и `config/*.yaml` (см. примеры ниже).
4. Запустите Redis (опционально — бот работает и без него, но история/память/сессия не кэшируются).
5. Запустите `./prj_start.sh` (или `python -m app.main`).

При старте `.env` загружается **до** `_setup_logging()` (`load_dotenv(override=False)` → `_setup_logging()`), поэтому `LOG_MAX_BYTES`/`SECURITY_LOG_*` из `.env`
применяются. Выбранный адаптер (`telegram`/`cli`) и причина выбора пишутся в лог. В `docker logs` (или консоли) первой содержательной строкой будет
`REPDIX START | version=...`, а при остановке — `REPDIX STOP | version=...` (версия — единая `APP_VERSION` из `app/core/settings.py`).

**⚠️ Важно про CLI и `pipenv run`:** `pipenv run` загружает `.env` раньше, чем `main()`, и **перезаписывает** env-переменные из командной строки. Поэтому
`ADAPTER=cli pipenv run python -m app.main` запустит **Telegram** (если в `.env` `ADAPTER=telegram`), а не CLI. Диагностика в `_build_adapter` предупредит об
этом WARNING'ом.

**Правильный запуск CLI (без Telegram):**

```bash
ADAPTER=cli CLI_USER_ID=<admin_id> .venv/bin/python -m app.main
```

(прямой вызов интерпретатора из venv, без `pipenv run` — `.env` не загружается автоматически, `ADAPTER=cli` из командной строки сохраняется).

**Альтернатива** — `PIPENV_DONT_LOAD_ENV=1`:

```bash
PIPENV_DONT_LOAD_ENV=1 ADAPTER=cli CLI_USER_ID=<admin_id> pipenv run python -m app.main
```

### 8.2. Файл `.env` (пример)

```env
# Telegram
TELEGRAM_TOKEN=ваш_токен
ADAPTER=telegram            # или cli

# Администраторы (ID через запятую). Им не нужна регистрация.
ADMIN_USERS=123456789,987654321

# CLI (для отладки без Telegram)
CLI_USER_ID=<admin_id>      # ID админа из ADMIN_USERS — иначе RBAC заблокирует всё

# LLM (DeepSeek через OpenCode Zen)
LLM_TOOL_URL=https://opencode.ai/inference/openai/v1
LLM_TOOL_TOKEN=sk-ваш_ключ
LLM_TOOL_MODEL=deepseek-v4.1-flash
DEFAULT_MODEL=tool_calling_model

# Базы данных
DB_MAIN_HOST=...
DB_MAIN_USER=...
DB_MAIN_PASSWORD=...
DB_MAIN_NAME=...            # имя основной БД (подстановка ${DB_MAIN_NAME} в databases.yaml)
DB_REPDIX_HOST=...          # MySQL для внутренней телеметрии (схема db_repdix)
DB_REPDIX_PORT=3306         # опционально: порт сервера телеметрии
DB_REPDIX_USER=...          # пользователь с правами только на db_repdix.*
DB_REPDIX_PASSWORD=...
DB_REPDIX_NAME=...          # обычно db_repdix
DEFAULT_DB=main_db          # опционально: БД по умолчанию (ключ из databases.yaml)

# Redis (опционально)
REDIS_HOST=localhost
REDIS_PORT=6379
REDIS_PASSWORD=

# Лимиты
SQL_QUERY_TIMEOUT=15
LOCK_WAIT_TIMEOUT=5             # ожидание блокировки (MySQL/MariaDB), сек
MAX_ROWS_IN_RESPONSE=100
MAX_MESSAGE_LENGTH=4000
MAX_IMAGE_BYTES=10485760    # кап размера фото для vision (10 МБ)
SQL_FETCH_LIMIT=1000            # максимум строк, читаемых из БД (fetchmany)
SESSION_TTL_SEC=86400       # 24 часа
AGENT_MAX_STEPS=10          # лимит шагов Agent Loop (минимум 1)
MAX_HISTORY=10              # кап истории диалога: в промпт только последние N (минимум 2)
SCHEMA_CACHE_TTL_SEC=3600       # TTL кэша схемы БД (сек)
STATUS_MIN_INTERVAL_SEC=10      # троттлинг статусов Chain of Thought (сек)

# Проверка сложности SQL (check_complexity)
SQL_MAX_JOINS=5
SQL_MAX_SUBQUERY_DEPTH=3
SQL_MAX_UNIONS=3

# Скрытые (технические) таблицы/колонки
TECHNICAL_PREFIXES=technical_       # CSV-префиксы скрытых таблиц/колонок

# Контекст LLM
DEFAULT_CONTEXT_LENGTH=32768

# Логи (ротация)
LOG_MAX_BYTES=104857600         # 100 MB (audit.log, manual_sql.log)
LOG_BACKUP_COUNT=5
SECURITY_LOG_MAX_BYTES=52428800 # 50 MB (security.log)
SECURITY_LOG_BACKUP_COUNT=5
```

Шаблон и контейнерное окружение синхронизирует `./env_sync.sh`: по умолчанию он только проверяет (код возврата ≠ 0 при ошибках)
наличие `.env`/`.env.example`/`for_docker/.env`/`for_docker/.env.example`, совпадение наборов ключей, различия значений `.env` и
`for_docker/.env` (выводит только имена ключей, без значений) и утечки значений секретных/адресных ключей в отслеживаемые файлы и бандл
`for_docker/`. Режим `--write` перегенерирует `.env.example` (комментарии и порядок сохраняются, безопасные числовые/перечислимые значения
остаются, секреты и адреса обнуляются), копирует шаблон в `for_docker/.env.example` и создаёт `for_docker/.env` копированием корневого
`.env`, только если файла ещё нет (прод-специфичные значения существующего `for_docker/.env` не перезаписываются).

### 8.3. Промпты и не-секретные настройки (`app/core/settings.py`)

Промпты LLM и не-секретные настройки проекта (пороги, лимиты, словари подсказок) хранятся в Python-модуле `app/core/settings.py` — это код, а не
конфиг: **правка = правка файла + перезапуск процесса** (горячего подхвата нет — сознательное решение). **Секреты сюда не выносятся** — токены и пароли
остаются в `.env` и подставляются в `config/models.yaml` / `config/databases.yaml` через `${VAR}`.

Три константы-секции и единая версия приложения:

- `PROMPTS` — все промпты LLM: фрагменты системного промпта (`base_prompt_*`), инструкции сжатия истории (`compact_new`/`compact_update`), блок курируемых
  FAQ-примеров, контекстные инъекции (дата, резюме, долгосрочная память, последние SQL), описания инструментов (`tool_*`);
- `ENGINE` — числовые настройки ядра: пороги сжатия/обрезки контекста (`auto_compact_ratio`, `overflow_ratio`), оценка токенов (`chars_per_token`,
  `image_tokens_estimate`), лимиты (история поиска схем, кэш FAQ, метаданные ходов), маркеры и словари подсказок;
- `FAQ` — порог похожести при подборе FAQ-примеров (`min_similarity`);
- `APP_VERSION` — единая версия приложения в формате `YYMMDD.NN` (как `dv_file_version` в заголовках модулей; при релизе — дата дня и
  порядковый номер сборки). Отображается в Telegram (`/start`, `/settings`, `/help`) и в стартовом баннере CLI; пишется в `audit.log`
  (`startup`/`shutdown`, ходы, SQL-аудит, `select_star_expanded`), `logs/manual_sql.log` и колонки `app_version` таблиц телеметрии
  (`turns`, `turn_feedback`, `faq_actions`, `sql_errors`; NULL — история до введения колонки).

Доступ — класс `Settings` / синглтон `get_settings()`; точки вызова в `engine.py`/`faq_store.py`. Правила:

- промпты — fail-fast: отсутствующий или пустой ключ `PROMPTS` — явный `KeyError` (тихая подмена слокала бы поведение LLM);
- `get_int/get_float/get_list/get_dict` при отсутствующем ключе или неверном типе возвращают default из вызова (константы `engine.py`/`faq_store.py`) с
  WARNING — резервный слой на случай рассинхронизации источников; значения в `settings.py` должны совпадать с этими константами (проверяется
  `tests/test_settings.py`);
- плейсхолдеры шаблонов (`{schemas}`, `{default_schema}`, `{date}`, `{table}`, `{prev_summary}`) подставляются через `.replace()` — остальные фигурные
  скобки в тексте безопасны.

### 8.4. `config/models.yaml` (пример)

```yaml
models:
  tool_calling_model:
    model_name: ${LLM_TOOL_MODEL}
    base_url: ${LLM_TOOL_URL}
    api_key: ${LLM_TOOL_TOKEN}
    supports_tools: true
    temperature: 0.0
    max_tokens: 3000         # лимит длины ответа (экономия токенов).
                             # Если модель упрётся в него, engine.py
                             # автоматически допишет ответ вторым
                             # запросом (см. п. 3.2).
    context_length: 200000
```

### 8.5. `config/databases.yaml` (пример)

```yaml
databases:
  main_db:
    type: mysql
    host: ${DB_MAIN_HOST}
    port: 3306
    user: ${DB_MAIN_USER}
    password: ${DB_MAIN_PASSWORD}
    database: ${DB_MAIN_NAME}
    schemas: auto           # или явный список: [sales, hr]
    exclude_schemas: [ mysql, information_schema, performance_schema, sys ]
    description: "Основная БД"
    readonly: true
    is_mariadb: false       # true — MariaDB: вместо MAX_EXECUTION_TIME
    # бот выставит max_statement_time (в секундах)
    charset: utf8mb4
    minsize: 1
    maxsize: 5
    # Доп. SQL-команды на каждое соединение пула (readonly и таймаут
    # бот ставит сам). Поддерживается подстановка {timeout} = SQL_QUERY_TIMEOUT.
    # Ограничение: не используйте ';' внутри строковых литералов —
    # CLIENT.MULTI_STATEMENTS разорвёт команду (бот напишет WARNING).
    # Сам CLIENT.MULTI_STATEMENTS включается только если итоговый init_cmd
    # содержит ';' (то есть команд действительно несколько).
    init_statements: [ ]
    # Пример: ["SET SESSION sql_mode = 'STRICT_TRANS_TABLES'"]
```

### 8.6. `config/roles.yaml` — роль `sql_executor`

Роль `sql_executor` даёт право на ручной `/sql`. **⚠️ Опасная роль — выдавать только надёжным пользователям.** Подробное описание (что даёт, чем опасна, кому
выдавать) — в самом файле `config/roles.yaml`, в комментарии перед ролью. Админам роль не нужна — `/sql` доступен автоматически.

> ⚠️ Не редактируйте `config/users.yaml` вручную, пока бот работает — используйте `/users`. `_save_users_yaml` делает `os.replace`, и ручные правки могут быть
> перезаписаны.

Пример `users.yaml` (не коммитить):

```yaml
users:
  - id: '123456789'
    is_active: true
    roles:
      - analyst
      - sql_executor   # ← только надёжным пользователям
```

### 8.7. `config/help.md` — справка `/help`

`/help` читает файл `config/help.md` и **показывает только команды, доступные пользователю**: фильтр `engine._filter_help_by_access`
скрывает строки, упоминающие ограниченные команды, если у пользователя нет прав на них. Файл — чистый текст,
**маркеры доступа не используются** (префиксы `[admin]`/`[sql_executor]`/`[env-admin]` удалены).
Примеры вопросов в справке — естественные бизнес-вопросы (продажи, выручка, записи клиентов), без инструкций про имена таблиц и схем:
пользователю не нужно знать структуру БД.

Единый источник истины по доступу к командам — карта **`COMMAND_ACCESS`** в `app/core/user_manager.py`:
команда → кортеж ключей доступа (OR-семантика — достаточно любого ключа):

| Команда | Ключи доступа |
|---|---|
| `/users` | `env-admin` (только `ADMIN_USERS` из env) |
| `/sql` | `admin` или `sql_executor` (роль из `users.yaml`) |
| `/faq`, `/feedback`, `/errors` | `admin` (env `ADMIN_USERS` или роль `admin`) |

Ключи `admin` и `env-admin` — **специальные**, это не роли из `users.yaml`/`roles.yaml`: `admin` — `is_admin`
(`ADMIN_USERS` из env или роль `admin`), `env-admin` — `is_env_admin` (только `ADMIN_USERS` из env; панель `/users`
защищена от правки `users.yaml` — см. §6). Все остальные ключи — роли из `users.yaml` (например, `sql_executor`).

Команд, которых нет в карте, — публичные (доступны всем); пустой кортеж ключей означает «никому» (fail-closed), а не «всем».
Та же карта используется самими хэндлерами команд
(`/sql`, `/faq`, `/feedback`, `/errors` — `engine.py`; `/users` — `telegram_adapter.py`), поэтому справка
и фактические проверки не расходятся.

**Как расширять:** дать команде ещё роль — дописать имя роли в кортеж (`"/sql": ("admin", "sql_executor", "auditor")`);
новая ограниченная команда — строка с нужными ключами; публичная команда — удалить её из карты. Карта живёт в коде,
а не в YAML: опечатка в конфиге молча открыла бы команду, а здесь изменение security-политики идёт под ревью.
Fail-closed: без `user_manager` (отладочный запуск) или при неизвестном ключе в карте доступ запрещён.

Убедитесь, что в help.md упомянуты все команды из раздела 7 (особенно `/stop`, `/models`, `/settings`, `/sql`, `/remember`,
`/memory`, `/users` для env-админов, и что `/sql` доступна только с ролью `sql_executor`).

### 8.8. `config/restrictions.yaml` — ограничения доступа к данным

Локальный конфиг (рабочий файл **в `.gitignore`**; в git попадает только шаблон `config/restrictions.yaml.example`). Определяет, **какие колонки БД** можно
ограничивать и **какие значения** допустимы. Кэш по mtime — правки подхватываются на лету без рестарта.

```yaml
restrictions:
  - field: sample_field          # точное имя колонки в таблицах БД (как в information_schema)
    description: "Филиалы (центры), доступные пользователю"  # показывается в UI бота
    values:                     # допустимые значения (клавиатура выбора в боте)
      - "Пример_А"
      - "Пример_Б"
  - field: division
    description: "Дивизионы компании"
    values: ["retail", "wholesale"]

exclude_tables: []              # "schema.table" (нижний регистр) — не фильтровать
```

Семантика:

- ограничения **ортогональны ролям**: действуют для всех, включая админов (роль не снимает ограничение);
- у пользователя без заданных ограничений (`meta.restrictions` пусто/нет) — **полный доступ** к данным;
- **код и промпты LLM не знают конкретных полей** — список полей, описания и значения берутся только отсюда;
- значения должны точно совпадать со значениями колонки в БД (иначе фильтр отсечёт все строки);
- `field` — имя колонки, а не таблицы: реестр (`restrictions_registry.py`) проверяет наличие колонки в `information_schema` и оборачивает фильтром только
  те таблицы, где она есть; таблицы-исключения — `exclude_tables`;
- при пустом/сломанном конфиге поля в UI не показываются, но **уже выданные** `meta.restrictions` продолжают применяться (реестр проверяет колонки
  точечно, конфиг для этого не обязателен) — fail-closed.

При старте (`main.py::_warmup_restrictions`) выполняется прогрев реестра по каждой настроенной БД и сверка выданных прав с конфигом: неизвестные поля/значения
→ WARNING в лог (диагностика расхождений; запуск не блокируется).

## ⚠️ 9. Ограничения, риски и TODO

### 9.1. Принятые архитектурные риски

Это решения, которые **осознанно приняты** и не будут меняться без пересмотра архитектуры. Каждое — с указанием, что делать, если оно станет проблемой.

- **Одновременные запросы:** `asyncio.Lock` на каждого пользователя. Разные пользователи работают параллельно, один — последовательно. **Если станет
  проблемой:** ограничить число одновременных задач через `asyncio.Semaphore` на пул.
- **Сессии при рестарте (P1):** `SessionState` целиком в Redis **не** сохраняется. В `session:{user_id}` зеркалятся только `current_db`, `current_model`,
  `summary`, `last_sqls`; история диалога живёт отдельно (`repdix:history:{user_id}`), память — в `repdix:memory:{user_id}`. Объекты `asyncio.Lock` и
  `current_task` между процессами не переносимы, поэтому после рестарта незавершённый запрос не «докручивается», а `/stop` не может отменить задачу, запущенную
  до рестарта. **Если станет проблемой:** полная сериализация сессии.
- **`databases.yaml` без hot-reload:** пулы соединений создаются один раз при старте. Смена хоста/пароля/`readonly`/`init_statements` требует перезапуска.
  Остальные конфиги перечитываются «на лету»: `models.yaml`, `roles.yaml`, `users.yaml`, `restrictions.yaml` — по mtime; `relations.yaml` и `help.md` — читаются при каждом
  запросе. **Если станет проблемой:** `SIGHUP`-хендлер, который пересоздаёт пулы.

### 9.2. Известные ограничения и TODO

Это **не баги**, а места, где можно улучшить. Часть — осознанные компромиссы, часть — бэклог.

- **`/sql` без `check_complexity`.** Ручной `/sql` не проходит проверку сложности. Причина: `/sql` — это осознанный ручной доступ для админов/аналитиков с ролью
  `sql_executor`, и ограничивать его теми же порогами, что LLM, нецелесообразно. **Риск:** сотрудник может случайно запустить тяжёлый запрос
  (`SELECT * FROM huge JOIN huge2`); серверный `MAX_EXECUTION_TIME` прервёт его через `SQL_QUERY_TIMEOUT`, но 15 секунд × N сотрудников = деградация.
  **auto-LIMIT в `/sql` теперь есть** (как в LLM-ветке: `LIMIT MAX_ROWS_IN_RESPONSE`, если в запросе нет `LIMIT`/`GROUP BY`/агрегата — см.
  `engine._apply_sql_limit`), а `db_manager.execute_query` читает не более `SQL_FETCH_LIMIT + 1` строк (`fetchmany` вместо `fetchall`) — но `check_complexity`
  по-прежнему не применяется. **TODO:** `EXPLAIN` + предупреждение с подтверждением, либо применение `check_complexity` и к `/sql`.
- **`asyncio.wait_for` в MySQL не отменяет серверный запрос.** `aiomysql` не шлёт `KILL QUERY`. Основная защита — `MAX_EXECUTION_TIME` (ставится в
  `init_command`, включая `readonly=true`). Клиентский `wait_for` — лишь страховка от зависания Python. Задокументировано в `db_manager.execute_query`.
  **TODO:** нет (это ограничение драйвера, не наше).
- **`_format_sql_result` дублирует имя колонки для `SELECT 'literal'`.** `SELECT 'SET GLOBAL x'` вернёт `1. 'SET GLOBAL x': SET GLOBAL x`. UX, не безопасность.
  **TODO:** не дублировать, если имя колонки совпадает со значением.
- **CLI: `/stop` уходит в LLM.** В отличие от Telegram, `cli_adapter` не обрабатывает `/stop` — используйте `Ctrl+C`. **TODO:** добавить обработку `/stop` в
  CLI.
- **`MULTI_STATEMENTS` включается только при `;` в `init_cmd`.** Если итоговый `init_cmd` — один `SET SESSION` без `;`, флаг `CLIENT.MULTI_STATEMENTS` не
  выставляется (`client_flag=0`), чтобы не расширять поверхность атаки. При нескольких `SET SESSION` (склейка через `; `) флаг выставляется — иначе они не
  выполнятся. Это **осознанное сужение**, а не баг. **TODO:** нет.
- **`sql_executor` — опасная роль.** Даёт право на `/sql` в обход `check_complexity` (авто-LIMIT применяется, как в LLM-ветке — `engine._apply_sql_limit`).
  Выдавать только надёжным пользователям. Подробности — в
  `config/roles.yaml` (комментарий перед ролью) и разделе 6. **TODO:** нет (осознанное решение — оставить `/sql` без `check_complexity` для ручного доступа).

### 9.3. Ответственность админа (не баги кода)

Это **не код**, а операционные требования. Бот не может их проверить за админа (кроме `SHOW GRANTS`, где WARNING — но не блокировка).

- **Права БД только `SELECT`.** `readonly: true` не заменяет права БД. При старте бот выполняет `SHOW GRANTS FOR CURRENT_USER()` и пишет WARNING в
  `security.log`, если у пользователя есть права на запись (включая `FILE`/`SUPER`/`PROCESS`/`RELOAD`/`SHUTDOWN`/`EXECUTE`). **Проверка не блокирует запуск** —
  ответственность за гранты всё ещё на админе, но WARNING виден сразу.
- **`init_statements`:** не используйте `;` внутри строковых литералов — `CLIENT.MULTI_STATEMENTS` разорвёт команду. Бот пишет WARNING, если `;` вне литералов.
- **`slow_query_log`:** диагностика, не защита. Включается на стороне DBA.
- **Redis без пароля на не-loopback хосте:** бот **упадёт при старте** с `ValueError` (CVE-2025-21605). Разрешён только loopback без пароля.
- **Файлы конфигурации:** `config/users.yaml` содержит персональные данные (ФИО). **Обязательно** добавьте `config/users.yaml`, `.env` и `logs/` в `.gitignore`,
  чтобы не закоммитить их в публичный репозиторий.
- **CLI-запуск через `pipenv run` + `ADAPTER=cli`:** `pipenv` перезапишет `ADAPTER` из `.env` на `telegram`. Используйте прямой запуск
  `.venv/bin/python -m app.main` или `PIPENV_DONT_LOAD_ENV=1`.
- **Роль `sql_executor`:** выдавать только надёжным пользователям, понимающим SQL и последствия тяжёлых запросов. При блокировке роли очищаются автоматически;
  разблокировка не восстанавливает их — назначайте заново осознанно.

## 🧪 10. Тестирование

Проект использует `pytest` + `pytest-asyncio`. **Фактическое покрытие — файлы `test_*.py` в `tests/`** (актуальный результат — `pipenv run pytest -q`;
число тестов смотрите через `pytest --collect-only -q tests/` — оно может расти).
Тесты покрывают:

- **Валидатор SQL:** разрешённые/запрещённые запросы, комментарии, multiple statements, null bytes, fail-closed.
- **RBAC:** qualified-таблицы, `SELECT *` + excluded/allowed, обход через смену схемы, системные таблицы, P2SQL, `COUNT(*)`, неквалифицированные колонки при
  нескольких таблицах, `expand_select_star`.
- **SQL-сложность:** JOIN, декартово произведение, глубина подзапросов, UNION, fail-closed, `RecursionError` → `SQLTooComplex`, неподдерживаемые диалекты →
  `ValueError`.
- **Менеджер БД:** `init_command` (readonly + таймаут, MariaDB `max_statement_time`, `init_statements`, warning про `;`, `client_flag` MULTI_STATEMENTS только
  при `;`), `get_schemas` (explicit, fallback, auto, auto failure → `[]`), `get_table_list`, кэш, проверка `SHOW GRANTS` (`tests/test_db_manager_grants.py`:
  read-only → нет WARNING; `ALL PRIVILEGES`/`INSERT`/`FILE` → WARNING в `security.log`; ошибка `SHOW GRANTS` → WARNING в app-лог, не падает).
- **Ядро:** `_extract_table_from_sql` и `_extract_last_table_from_history` (кавычки, CTE, подзапросы, системные таблицы), `AGENT_MAX_STEPS`,
  `expand_select_star` (успех/неудача/логирование), кэш `text_columns`, защита от не-SQL `rbac_msg`, `turn_uid`/`turn_summary` (связь question/SQL по общему uid),
  автодополнение при `finish_reason="length"`, защита `get_relations` (обёртка таблицы в обратные кавычки).
- **Контекст и сжатие:** единая оценка токенов (`_estimate_tokens`) для гейта порогов (по умолчанию 60/80%) и `/tokens`, `MAX_HISTORY` из env (fallback/минимум), auto-compact и
  `/compact` (резюме только в `state.summary`, слияние прежнего резюме, ошибка не теряет историю), надбавка за изображение в оценке, инструкции в
  tool-сообщениях (`tests/test_engine_context.py`).
- **Настройки (`app/core/settings.py`):** `tests/test_settings.py` — чтение значений и fallback (отсутствующий ключ/секция, неверный тип → default +
  WARNING), `prompt()` — fail-fast (KeyError при отсутствии/пустом значении), все ключи `prompt(...)`, которые читает код, присутствуют в `PROMPTS`,
  плейсхолдеры шаблонов на месте, значения согласованы с fallback-константами `engine.py`/`faq_store.py`, синглтон `get_settings()`; сборка
  `_build_base_prompt` из настроек (подстановка плейсхолдеров, `ValueError` для не-mysql).
- **Проверка доступа:** `tests/test_engine_active_check.py` — `is_active` для всех команд (кроме `/start`, `/help`), роль `sql_executor` в `/sql`, админ обходит
  проверку.
- **LLM-клиент:** кэширование клиентов, hot-reload, `_orphaned_clients` в `close()`.
- **Сессии:** фоновая очистка TTL, идемпотентность `start_cleanup_task`/`stop_cleanup_task`, сохранение активных задач, поля `current_turn_*`.
- **Telegram-адаптер:** `_split_long_text` (не внутри HTML-тегов), `sanitize_telegram_html` (`<script>` экранируется, безопасные теги сохраняются, `javascript:`
  отсекается), `_balance_html_tags` (недостающие закрывающие дописываются, лишние удаляются),
  троттлинг статусов (`STATUS_MIN_INTERVAL_SEC`).
- **Пользователи:** `_save_users_yaml` вызывает `fsync`, `OSError` не ломает запись; `reject_user`/`toggle_user_active` очищают `roles` при блокировке;
  уведомление админов об одобрении с ролями (`tests/test_telegram_approval_notify.py`).
- **Ограничения данных:** `tests/test_restrictions_config.py` (загрузка конфига, кэш по mtime, пустой/битый файл), `tests/test_restrictions_guard.py`
  (встраивание фильтра `field IN (...)`, JOIN/CTE/UNION/подзапросы, `exclude_tables`, fail-closed), `tests/test_restrictions_registry.py` (кэш по TTL,
  точечные запросы, ошибка БД → `None`), `tests/test_engine_restrictions.py` (единая точка `_apply_restrictions_filter` для LLM-ветки и `/sql`),
  `tests/test_telegram_restrictions_ui.py` (шаг мастера одобрения и редактор в админ-панели).
- **Телеметрия, FAQ и отчёты:** `tests/test_telemetry.py` (uid-схема, очередь, DDL), `tests/test_uid_gen.py`, `tests/test_faq_store.py`,
  `tests/test_faq_report.py` (нормализация, группировка, счётчики `faq_actions`), `tests/test_faq_journal.py`, `tests/test_feedback_store.py`
  (UPSERT оценки, отчёт `/feedback`), `tests/test_sql_error_store.py` (классификация ошибок, отчёт `/errors`), `tests/test_backfill_question_norm.py`,
  `tests/test_db_migrate.py`.
- **Единая версия приложения:** `tests/test_app_version.py` (формат `APP_VERSION`, отображение в Telegram/CLI/`/settings`/`/help`, запись в
  `audit.log` и телеметрию, структура миграции `V002__app_version_columns.sql`).
- **Аудит `/sql`:** успех и ошибка пишутся в `manual_sql.log` (включая `app_version`).
- **Форматирование SQL:** пусто, одна строка, много колонок, обрезка.
- **Технический фильтр:** `is_technical`, `is_technical_qualified`, env-префиксы.
- **`_env_int`:** invalid → default + WARNING, zero/negative → minimum, empty → default.
- **Логирование при старте:** `tests/test_main_logging.py` — `load_dotenv` до `_setup_logging` (иначе `LOG_MAX_BYTES` из `.env` не применяется), а также метки
  `REPDIX START`/`REPDIX STOP` с версией.

Запуск: `pipenv run pytest -v`.

## 📋 11. Лицензия и контакты

Проект распространяется под лицензией **MIT**. Полный текст — в файле [`LICENSE.md`](LICENSE.md).

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://opensource.org/licenses/MIT)

- **Автор:** Дмитрий Неупокоев
- **Репозиторий проекта:** [github.com/dneupokoev/repdix](https://github.com/dneupokoev/repdix)