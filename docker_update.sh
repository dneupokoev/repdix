#!/bin/bash
# docker_update.sh
#
# Готовит папку docker/ как самодостаточный сборочный контекст для прода (repdix).
#
# Схема релиза (см. README, «Как попробовать за 5 минут»):
#   1. dev:        ./docker_update.sh [--lock]   — этот скрипт;
#   2. dev -> прод: скопировать папку docker/ (rsync) — прод-репозиторий не нужен;
#   3. прод:       cd <прод>/repdix/docker && ./docker_build.sh
#
# Что попадает в контекст:
#   app/, README.md                       — копируются из исходников;
#   requirements.txt                      — генерируется из Pipfile.lock (pipenv);
#   dockerfiles/, compose.yaml,           — уже лежат в docker/, скрипт их не
#   .dockerignore, docker_build.sh        — генерирует, только проверяет наличие;
#   .env, config/                         — прод-специфичные значения, скрипт
#                                           их НЕ трогает.
#
# Дополнительно: справочная проверка состояния миграций БД телеметрии
# (db_migrate.py --status — read-only, схему не меняет, сборку не блокирует).
# Миграции в контекст docker/ НЕ входят — ожидающие применяются вручную
# из репозитория (см. README, раздел про db_migrate.py).
#
# Использование:
#   ./docker_update.sh           # без pipenv lock (быстро, для итераций)
#   ./docker_update.sh --lock    # с pipenv lock (для релиза, фиксирует версии)
#
# Пути можно переопределить через переменные окружения:
#   SRC_DIR=/путь/к/исходникам DEST_DIR=/путь/к/назначению ./docker_update.sh

set -euo pipefail

SRC_DIR="${SRC_DIR:-/home/pydev/opt/dix/repdix}"
DEST_DIR="${DEST_DIR:-/home/pydev/opt/dix/repdix/docker}"

# ---------------------------------------------------------------
# Разбор аргументов
# ---------------------------------------------------------------
RUN_LOCK=0
for arg in "$@"; do
    case "$arg" in
        --lock)
            RUN_LOCK=1
            ;;
        -h|--help)
            echo "Usage: $0 [--lock]"
            echo "  --lock   выполнить pipenv lock перед сборкой контекста"
            echo ""
            echo "Переменные окружения:"
            echo "  SRC_DIR   исходный проект (по умолчанию: $SRC_DIR)"
            echo "  DEST_DIR  каталог назначения (по умолчанию: $DEST_DIR)"
            exit 0
            ;;
        *)
            echo "Неизвестный аргумент: $arg" >&2
            echo "Usage: $0 [--lock]" >&2
            exit 2
            ;;
    esac
done

# ---------------------------------------------------------------
# 1. Проверки: падаем сразу, не тратя время на генерацию
# ---------------------------------------------------------------
echo "[1/7] Проверяем файлы контекста..."

if [ ! -d "$SRC_DIR" ]; then
    echo "ОШИБКА: исходный каталог не найден: $SRC_DIR" >&2
    exit 1
fi

missing=0
for f in compose.yaml .dockerignore \
         dockerfiles/app.dockerfile dockerfiles/redis.dockerfile dockerfiles/redis.conf; do
    if [ ! -f "$DEST_DIR/$f" ]; then
        echo "ОШИБКА: не найден $DEST_DIR/$f" >&2
        missing=1
    fi
done
if [ "$missing" -ne 0 ]; then
    echo "  dockerfiles/, compose.yaml и .dockerignore в git не входят —" >&2
    echo "  скопируйте их в контекст вручную (на проде они уже лежат с прошлого релиза)." >&2
    exit 1
fi
if [ ! -f "$DEST_DIR/.env" ]; then
    echo "  WARNING: $DEST_DIR/.env не найден — без него compose не поднимет" >&2
    echo "  контейнер (env_file). Прод-специфичный файл, скрипт его не создаёт." >&2
fi

# ---------------------------------------------------------------
# 2. (опционально) pipenv lock
# ---------------------------------------------------------------
if [ "$RUN_LOCK" -eq 1 ]; then
    echo "[2/7] pipenv lock (фиксируем версии зависимостей)..."
    (cd "$SRC_DIR" && pipenv lock)
else
    echo "[2/7] pipenv lock пропущен (используйте --lock, чтобы включить)"
fi

# ---------------------------------------------------------------
# 3. Состояние миграций БД телеметрии (справочно, сборку не блокирует)
#    Целевая БД — из .env (DB_REPDIX_*); db_migrate.py --status — read-only
#    (схему не меняет). При недоступности БД или ненастроенном env —
#    WARNING, а не падение. Для прод-БД проверяй вручную из репозитория:
#      pipenv run python db_migrate.py --status --db db_repdix
# ---------------------------------------------------------------
echo "[3/7] Проверяем состояние миграций БД..."
db_status_rc=0
db_status_out="$(cd "$SRC_DIR" \
    && timeout 30 pipenv run python db_migrate.py --status 2>&1)" || db_status_rc=$?
db_status_out="$(grep -v '^Loading \.env' <<<"$db_status_out" || true)"
if [ "$db_status_rc" -ne 0 ]; then
    echo "  WARNING: состояние миграций проверить не удалось (rc=$db_status_rc)" >&2
    echo "  БД недоступна или не настроена — проверь вручную:" >&2
    echo "    pipenv run python db_migrate.py --status" >&2
    sed 's/^/    /' <<<"$db_status_out" >&2
else
    sed 's/^/  /' <<<"$db_status_out"
    pending_count="$(sed -n 's/^Ожидают применения: \([0-9]*\).*$/\1/p' <<<"$db_status_out")"
    pending_list="$(awk '/^Ожидают применения:/{f=1;next} f&&/^  /{sub(/^  /,"");print;next} f{exit}' <<<"$db_status_out")"
    case "$pending_count" in
        ''|*[!0-9]*)
            echo "  Замечание: число ожидающих миграций не распознано — смотри вывод выше."
            ;;
        0)
            echo "  OK: ожидающих миграций нет — схема актуальна."
            ;;
        1)
            if [ "$pending_list" = "V001__baseline" ]; then
                echo "  Замечание: ожидает только идемпотентный baseline V001 —"
                echo "  на живой БД, созданной через start(), — это no-op;"
                echo "  применять необязательно."
            else
                echo "  Замечание: 1 ожидающая миграция: $pending_list"
                echo "  Ревью и применение — вручную (на остановленном приложении)."
            fi
            ;;
        *)
            echo "  Замечание: ожидают применения $pending_count миграций:"
            sed 's/^/    - /' <<<"$pending_list"
            echo "  Ревю: pipenv run python db_migrate.py --dry-run"
            echo "  Применение (на остановленном приложении): pipenv run python db_migrate.py"
            echo "  Миграции в контекст docker/ не входят — применяй из репозитория."
            ;;
    esac
fi

# ---------------------------------------------------------------
# 4. requirements.txt
# ---------------------------------------------------------------
echo "[4/7] Генерируем requirements.txt..."
(cd "$SRC_DIR" && pipenv requirements) > "$DEST_DIR/requirements.txt"

# ---------------------------------------------------------------
# 5. README.md — описание проекта; нужно и в контексте, и в образе
# ---------------------------------------------------------------
echo "[5/7] Копируем README.md..."
cp -f "$SRC_DIR/README.md" "$DEST_DIR/README.md"

# ---------------------------------------------------------------
# 6. app/
# ---------------------------------------------------------------
echo "[6/7] Копируем app/..."
rm -rf "$DEST_DIR/app"
cp -R "$SRC_DIR/app" "$DEST_DIR/app"

# ---------------------------------------------------------------
# 7. Чистка __pycache__/*.pyc из app/ — единственного места, откуда
#    мусор мог приехать из дерева исходников (pytest импортирует app/).
#    Рантайм-каталоги logs/, data/, redis/ и config/ НЕ трогаем.
# ---------------------------------------------------------------
echo "[7/7] Чистим __pycache__/*.pyc в app/..."
find "$DEST_DIR/app" -type d -name "__pycache__" -prune -exec rm -rf {} + 2>/dev/null || true
find "$DEST_DIR/app" -type f -name "*.pyc" -delete 2>/dev/null || true

# ---------------------------------------------------------------
# Итоговая памятка: миграции прод-БД телеметрии выполняются из
# репозитория на dev (прод-хост репозитория не имеет).
# ---------------------------------------------------------------
mig_total="$({ find "$SRC_DIR/migrations" -maxdepth 1 -name 'V*.sql' 2>/dev/null || true; } | wc -l)"

echo ""
echo "Готово. Сборочный контекст: $DEST_DIR/"
echo "Дальше: скопируйте docker/ на прод и запустите там docker_build.sh."
echo ""
echo "Миграции прод-БД телеметрии (выполнять из репозитория на dev):"
echo "  Проверка статуса (read-only): pipenv run python db_migrate.py --status --db db_repdix"
echo "  Ревью SQL для прода:          pipenv run python db_migrate.py --dry-run --db db_repdix"
echo "  Применение (при остановленном приложении прода):"
echo "                                 pipenv run python db_migrate.py --db db_repdix"
if [ "$mig_total" -le 1 ]; then
    echo "  В репозитории только baseline (V001) — идемпотентен: no-op на БД, где"
    echo "  таблицы созданы start(), при этом создаёт отсутствующие таблицы."
    echo "  Ничего применять обязательно не нужно; чтобы убрать «ожидает» из"
    echo "  статуса, можно отметить baseline применённым:"
    echo "    pipenv run python db_migrate.py --mark-applied 1 --db db_repdix"
else
    echo "  В репозитории миграций: $mig_total — сверься со статусом (--status),"
    echo "  ожидающие отревьюй (--dry-run) и примени на остановленном приложении."
fi
