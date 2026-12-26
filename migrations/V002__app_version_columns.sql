-- V002__app_version_columns.sql
-- Единая версия приложения в телеметрии: колонка app_version VARCHAR(32)
-- NULL в четырёх таблицах db_repdix (turns, turn_feedback, faq_actions,
-- sql_errors). Значение — APP_VERSION из app/core/settings.py; NULL —
-- история до введения колонки (старые строки не переписываются).
--
-- Таблица faq_examples не меняется: пример FAQ — курируемые данные
-- «вопрос -> SQL», версия актуальна для событий/ходов, а связь с ходом
-- и так прослеживается через turns.uid/app_version.
--
-- DDL синхронизирован с app/core/telemetry.py (_SCHEMAS): свежие
-- установки получают колонки сразу из CREATE TABLE, существующие БД —
-- этим файлом (pipenv run python db_migrate.py; на прод —
-- pipenv run python db_migrate.py --db db_repdix).
--
-- ВАЖНО: после применения файл НЕ редактировать — checksum фиксируется
-- в schema_migrations.

ALTER TABLE turns
    ADD COLUMN app_version VARCHAR(32) NULL COMMENT 'Версия приложения (APP_VERSION из app/core/settings.py) на момент записи; NULL — история до введения колонки' AFTER sqls;

ALTER TABLE turn_feedback
    ADD COLUMN app_version VARCHAR(32) NULL COMMENT 'Версия приложения (APP_VERSION из app/core/settings.py) на момент оценки; NULL — история до введения колонки' AFTER comment;

ALTER TABLE faq_actions
    ADD COLUMN app_version VARCHAR(32) NULL COMMENT 'Версия приложения (APP_VERSION из app/core/settings.py) на момент действия; NULL — история до введения колонки' AFTER details;

ALTER TABLE sql_errors
    ADD COLUMN app_version VARCHAR(32) NULL COMMENT 'Версия приложения (APP_VERSION из app/core/settings.py) на момент ошибки; NULL — история до введения колонки' AFTER duration_ms;
