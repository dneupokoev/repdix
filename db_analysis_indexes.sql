-- db_analysis_indexes.sql
-- Индексы для аналитических таблиц `db_analysis` (Percona Server / MySQL 8.0).
--
-- Зачем: `pbi_appointments_nomenclature` (~0.9 млн строк, ~2.1 ГБ) и
-- `pbi_not_recording_reasons_daily` (~283 тыс. строк, ~143 МБ) имели только
-- PRIMARY и `idx_load_month` (technical_load_month). Любой срез по дате/центру
-- выполнялся полным сканом таблицы и упирался в MAX_EXECUTION_TIME.
--
-- Скрипт идемпотентный: каждая инструкция сначала проверяет наличие индекса
-- в information_schema.statistics и выполняется только при его отсутствии.
-- DDL идёт с ALGORITHM=INPLACE, LOCK=NONE (онлайн, без блокировки чтения),
-- но на большой таблице требует времени и временного места на диске.
--
-- Запуск (пользователем с правом ALTER на db_analysis; не под repdix_ro!):
--   mysql -h <host> -P 3306 -u <admin_user> -p db_analysis < db_analysis_indexes.sql
--
-- Откат (если индекс нужно убрать):
--   ALTER TABLE `db_analysis`.`pbi_appointments_nomenclature`
--       DROP INDEX `idx_center_date`, ...;
--
-- После применения проверить план запроса:
--   EXPLAIN SELECT ... FROM db_analysis.pbi_appointments_nomenclature
--   WHERE center_name IN ('13_Колпино') AND appointment_date = '2026-12-24';
-- Ожидается type=range/ref и key=idx_center_date (а не type=ALL).

-- ---------------------------------------------------------------------------
-- 1. pbi_appointments_nomenclature: фильтры по центру и дате/месяцу/году
-- ---------------------------------------------------------------------------

-- Основной горячий путь: ограничение данных (center_name IN ...) + диапазон
-- или конкретная дата приёма (appointment_date = / BETWEEN / >=).
SET @idx_exists := (
    SELECT COUNT(*) FROM information_schema.statistics
    WHERE table_schema = 'db_analysis'
      AND table_name = 'pbi_appointments_nomenclature'
      AND index_name = 'idx_center_date'
);
SET @ddl := IF(
    @idx_exists = 0,
    'ALTER TABLE `db_analysis`.`pbi_appointments_nomenclature` ADD INDEX `idx_center_date` (`center_name`, `appointment_date`), ALGORITHM=INPLACE, LOCK=NONE',
    'SELECT ''skip: idx_center_date уже существует'' AS info'
);
PREPARE stmt FROM @ddl; EXECUTE stmt; DEALLOCATE PREPARE stmt;

-- Срезы только по дате (админы/пользователи без ограничений): индекс с ведущей
-- appointment_date, т.к. составной idx_center_date без center_name не применим.
SET @idx_exists := (
    SELECT COUNT(*) FROM information_schema.statistics
    WHERE table_schema = 'db_analysis'
      AND table_name = 'pbi_appointments_nomenclature'
      AND index_name = 'idx_appointment_date'
);
SET @ddl := IF(
    @idx_exists = 0,
    'ALTER TABLE `db_analysis`.`pbi_appointments_nomenclature` ADD INDEX `idx_appointment_date` (`appointment_date`), ALGORITHM=INPLACE, LOCK=NONE',
    'SELECT ''skip: idx_appointment_date уже существует'' AS info'
);
PREPARE stmt FROM @ddl; EXECUTE stmt; DEALLOCATE PREPARE stmt;

-- Месячные срезы: month_label =/IN (...) и фильтр по центру.
SET @idx_exists := (
    SELECT COUNT(*) FROM information_schema.statistics
    WHERE table_schema = 'db_analysis'
      AND table_name = 'pbi_appointments_nomenclature'
      AND index_name = 'idx_month_center'
);
SET @ddl := IF(
    @idx_exists = 0,
    'ALTER TABLE `db_analysis`.`pbi_appointments_nomenclature` ADD INDEX `idx_month_center` (`month_label`, `center_name`), ALGORITHM=INPLACE, LOCK=NONE',
    'SELECT ''skip: idx_month_center уже существует'' AS info'
);
PREPARE stmt FROM @ddl; EXECUTE stmt; DEALLOCATE PREPARE stmt;

-- Срезы по числовым году/месяцу: appointment_year = ... AND appointment_month = ...
-- (+ center_name для ограничений данных).
SET @idx_exists := (
    SELECT COUNT(*) FROM information_schema.statistics
    WHERE table_schema = 'db_analysis'
      AND table_name = 'pbi_appointments_nomenclature'
      AND index_name = 'idx_year_month_center'
);
SET @ddl := IF(
    @idx_exists = 0,
    'ALTER TABLE `db_analysis`.`pbi_appointments_nomenclature` ADD INDEX `idx_year_month_center` (`appointment_year`, `appointment_month`, `center_name`), ALGORITHM=INPLACE, LOCK=NONE',
    'SELECT ''skip: idx_year_month_center уже существует'' AS info'
);
PREPARE stmt FROM @ddl; EXECUTE stmt; DEALLOCATE PREPARE stmt;

-- Недельные срезы: year_week =/IN (...) и фильтр по центру.
SET @idx_exists := (
    SELECT COUNT(*) FROM information_schema.statistics
    WHERE table_schema = 'db_analysis'
      AND table_name = 'pbi_appointments_nomenclature'
      AND index_name = 'idx_year_week_center'
);
SET @ddl := IF(
    @idx_exists = 0,
    'ALTER TABLE `db_analysis`.`pbi_appointments_nomenclature` ADD INDEX `idx_year_week_center` (`year_week`, `center_name`), ALGORITHM=INPLACE, LOCK=NONE',
    'SELECT ''skip: idx_year_week_center уже существует'' AS info'
);
PREPARE stmt FROM @ddl; EXECUTE stmt; DEALLOCATE PREPARE stmt;

-- ---------------------------------------------------------------------------
-- 2. pbi_not_recording_reasons_daily: фильтры по дате и городу кампании
-- ---------------------------------------------------------------------------

-- Диапазоны/конкретные даты: reason_date >= / BETWEEN / IN (...).
SET @idx_exists := (
    SELECT COUNT(*) FROM information_schema.statistics
    WHERE table_schema = 'db_analysis'
      AND table_name = 'pbi_not_recording_reasons_daily'
      AND index_name = 'idx_reason_date'
);
SET @ddl := IF(
    @idx_exists = 0,
    'ALTER TABLE `db_analysis`.`pbi_not_recording_reasons_daily` ADD INDEX `idx_reason_date` (`reason_date`), ALGORITHM=INPLACE, LOCK=NONE',
    'SELECT ''skip: idx_reason_date уже существует'' AS info'
);
PREPARE stmt FROM @ddl; EXECUTE stmt; DEALLOCATE PREPARE stmt;

-- Равенство по городу (campaign_city = 'msk'); campaign_city — TEXT,
-- поэтому префиксный индекс 64 символа; reason_date вторым для сужения по дате.
SET @idx_exists := (
    SELECT COUNT(*) FROM information_schema.statistics
    WHERE table_schema = 'db_analysis'
      AND table_name = 'pbi_not_recording_reasons_daily'
      AND index_name = 'idx_campaign_city_date'
);
SET @ddl := IF(
    @idx_exists = 0,
    'ALTER TABLE `db_analysis`.`pbi_not_recording_reasons_daily` ADD INDEX `idx_campaign_city_date` (`campaign_city`(64), `reason_date`), ALGORITHM=INPLACE, LOCK=NONE',
    'SELECT ''skip: idx_campaign_city_date уже существует'' AS info'
);
PREPARE stmt FROM @ddl; EXECUTE stmt; DEALLOCATE PREPARE stmt;

-- ---------------------------------------------------------------------------
-- Остальные таблицы db_analysis (pbi_centers_monthly — 146 строк,
-- pbi_doctors_monthly — ~5.5 тыс., pbi_finance_odr_monthly — ~7.6 тыс.,
-- pbi_nomenclature_monthly — ~21 тыс., pbi_mrt_cabinet_load_daily — ~11 тыс.,
-- pbi_marketing_* — <3 тыс.) не требуют индексов: полный скан укладывается
-- в миллисекунды.
-- ---------------------------------------------------------------------------
