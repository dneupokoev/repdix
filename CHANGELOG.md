# Changelog

## 2026-12-07

### Изменено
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
