#!/bin/bash
# docker_update.sh
#
# Готовит сборочный контекст Docker для прода (repdix).
#
# Модель каталогов:
#   SRC_DIR  — dev-проект (источники);
#   DEST_DIR — КОРЕНЬ развёртывания (не сама папка docker/).
#              Скрипт создаёт внутри него:
#                docker/  — папка развёртывания (DEPLOY_SUBDIR): app/,
#                           README.md, requirements.txt, compose.yaml,
#                           dockerfiles/, config/, .env, .env.example,
#                           docker_build.sh, .dockerignore;
#                <X>/     — для каждого бандла for_X/ из SRC_DIR.
#
#   Правило имён for_*: бандл for_X/ копируется СОДЕРЖИМОСТЬЮ в каталог
#   X/ назначения — имя исходного бандла и имя папки назначения не
#   совпадают, путаницы нет. Бандл for_docker/ сливается в docker/
#   (папку развёртывания); будущий for_nginx/ лёг бы в nginx/ и т.п.
#
# В папку развёртывания docker/ дополнительно кладутся:
#   - app/ из COPY_DIRS — с исключением мусора;
#   - requirements.txt — генерируется из Pipfile.lock (pipenv);
#   - README.md.
#
# Мусор (кэши __pycache__/.pytest_cache, артефакты сборки, настройки IDE)
# в сборочный контекст не копируется — см. EXCLUDE_NAMES.
#
# Прод-специфичные .env и config/ лежат в бандле for_docker/ и
# копируются в docker/ как есть (скрипт их не генерирует и не меняет).
# Исключение — runtime-изменяемые файлы (config/users.yaml: его пишет
# сама админ-панель бота): существующий файл в docker/ сохраняется и
# шаблоном из бандла не перезаписывается (см. PRESERVED_RUNTIME_FILES).
#
# Дополнительно: справочная проверка состояния миграций БД телеметрии
# (db_migrate.py --status — read-only, схему не меняет, сборку не блокирует).
# Миграции в контекст docker/ НЕ входят — ожидающие применяются вручную
# из репозитория (см. README, раздел про db_migrate.py).
#
# Схема релиза (см. README, «Как попробовать за 5 минут»):
#   1. dev:        ./docker_update.sh [--lock]   — этот скрипт;
#   2. dev -> прод: скопировать папку docker/ (rsync) — прод-репозиторий не нужен;
#   3. прод:       cd <прод>/repdix/docker && ./docker_build.sh
#
# Использование:
#   ./docker_update.sh           # без pipenv lock (быстро, для итераций)
#   ./docker_update.sh --lock    # с pipenv lock (для релиза, фиксирует версии)
#
# Пути можно переопределить через переменные окружения:
#   SRC_DIR=/путь/к/исходникам DEST_DIR=/путь/к/корню/назначения ./docker_update.sh

set -euo pipefail

# ---------------------------------------------------------------
# Что копировать в папку развёртывания docker/
# ---------------------------------------------------------------
# Папки проекта (относительно корня SRC_DIR), попадающие в docker/.
# Прод-специфичный config/ лежит в бандле for_docker/ и приезжает
# вместе с ним, поэтому из корня проекта копируется только app/.
COPY_DIRS=(
    "app"      # код приложения
)

# Мусор, который никогда не копируется: кэши, артефакты сборки,
# настройки IDE. Glob-имена — одинаковы для rsync --exclude и find -name.
# .env сюда НЕ входит: он часть бандла for_docker/ и должен доехать до
# прода (в .gitignore — в git не попадает).
EXCLUDE_NAMES=(
    "__pycache__"
    "*.pyc"
    "*.pyo"
    "*.pyd"
    ".pytest_cache"
    ".ruff_cache"
    ".mypy_cache"
    ".git"
    ".idea"
    ".vscode"
    ".aider*"
    "*.egg-info"
    ".ipynb_checkpoints"
    "*.log"
    ".gitignore"
)

# Файлы бандла, которые приложение меняет в рантайме. Если такой файл
# уже существует в целевой папке развёртывания, он сохраняется как есть
# (шаблон из бандла его не перезаписывает).
PRESERVED_RUNTIME_FILES=(
    "config/users.yaml"
)

# ---------------------------------------------------------------
# Пути и пользователь
# ---------------------------------------------------------------
SRC_DIR="${SRC_DIR:-/home/pydev/opt/dix/repdix}"
# DEST_DIR — корень развёртывания (не папка docker/ внутри).
DEST_DIR="${DEST_DIR:-/home/pydev/opt/dix/repdix}"
# Папка развёртывания внутри DEST_DIR: app/, config/, compose.yaml,
# requirements.txt, README.md, .env; в неё же сливается for_docker/.
DEPLOY_SUBDIR="docker"
DEPLOY_DIR="$DEST_DIR/$DEPLOY_SUBDIR"

RUN_USER="$(id -un)"
RUN_GROUP="$(id -gn)"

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
            echo "  DEST_DIR  корень назначения (по умолчанию: $DEST_DIR)"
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

BUNDLE_DIR="$SRC_DIR/for_docker"
missing=0
for f in compose.yaml .dockerignore \
         dockerfiles/app.dockerfile dockerfiles/redis.dockerfile dockerfiles/redis.conf; do
    if [ ! -f "$BUNDLE_DIR/$f" ]; then
        echo "ОШИБКА: не найден $BUNDLE_DIR/$f" >&2
        missing=1
    fi
done
if [ "$missing" -ne 0 ]; then
    echo "  dockerfiles/, compose.yaml и .dockerignore в git не входят —" >&2
    echo "  скопируйте их в бандл for_docker/ вручную." >&2
    exit 1
fi
if [ ! -f "$BUNDLE_DIR/.env" ]; then
    echo "  WARNING: $BUNDLE_DIR/.env не найден — без него compose не поднимет" >&2
    echo "  контейнер (env_file). Прод-специфичный файл, скрипт его не создаёт." >&2
fi

mkdir -p "$DEST_DIR"
mkdir -p "$DEPLOY_DIR"

echo "Источники : $SRC_DIR"
echo "Назначение: $DEST_DIR"
echo "  развёртывание: $DEPLOY_DIR"
echo "Владелец  : ${RUN_USER}:${RUN_GROUP}"
echo ""

# ---------------------------------------------------------------
# Вспомогательные функции
# ---------------------------------------------------------------
# clean_tree <каталог>
#
# Удаляет из каталога мусорные файлы и папки по EXCLUDE_NAMES.
clean_tree() {
    local dir="$1"
    local -a name_args=()
    local pattern
    for pattern in "${EXCLUDE_NAMES[@]}"; do
        name_args+=(-name "$pattern" -o)
    done
    # Убираем хвостовой «-o», иначе find получит неполное выражение.
    unset 'name_args[${#name_args[@]}-1]'
    find "$dir" \( "${name_args[@]}" \) -exec rm -rf {} + 2>/dev/null || true
}

# rsync_tree <src/> <dest/>
#
# Копирует содержимое каталога <src> в <dest> через rsync с исключениями
# EXCLUDE_NAMES; при отсутствии rsync — cp -R с последующей зачисткой
# мусора. Хвостовой «/» у <src> обязателен: копируется содержимое.
rsync_tree() {
    local src="$1"
    local dest="$2"

    if command -v rsync >/dev/null 2>&1; then
        local -a exclude_args=()
        local pattern
        for pattern in "${EXCLUDE_NAMES[@]}"; do
            exclude_args+=("--exclude=$pattern")
        done
        rsync -a "${exclude_args[@]}" "$src/" "$dest/"
    else
        cp -R "$src/." "$dest/"
        clean_tree "$dest"
    fi
}

# copy_tree <имя папки> <корень назначения>
#
# Копирует $SRC_DIR/<имя> в <корень назначения>/<имя>, пересоздавая
# целевой каталог (rm -rf). Используется для COPY_DIRS.
copy_tree() {
    local name="$1"
    local root="$2"
    local src="$SRC_DIR/$name"
    local dest="$root/$name"

    if [ ! -d "$src" ]; then
        echo "  WARNING: папка $src не найдена, пропускаем" >&2
        return 0
    fi

    rm -rf "$dest"
    mkdir -p "$dest"
    rsync_tree "$src" "$dest"
}

# copy_flat <исходный каталог> <корень назначения>
#
# Копирует СОДЕРЖИМОЕ <исходный каталог> в <корень назначения> (без
# вложенного каталога), целевой каталог не пересоздаётся. Используется
# для бандлов for_*: содержимое for_docker/ сливается в docker/.
copy_flat() {
    local src="$1"
    local root="$2"

    if [ ! -d "$src" ]; then
        echo "  WARNING: папка $src не найдена, пропускаем" >&2
        return 0
    fi

    rsync_tree "$src" "$root"
}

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
# 3. Бандлы for_* → DEST_DIR/<X>
# ---------------------------------------------------------------
# Правило: бандл for_X/ из SRC_DIR копируется СОДЕРЖИМОСТЬЮ в
# DEST_DIR/X/ (имя после «for_»). for_docker/ → docker/ (папка
# развёртывания). Имя исходного бандла и имя папки назначения не
# совпадают — путаницы нет.
echo "[3/7] Ищем бандлы for_* в $SRC_DIR..."
GENERATED_DIRS=("$DEPLOY_DIR")
bundles_found=0
for bundle in "$SRC_DIR"/for_*/; do
    [ -d "$bundle" ] || continue
    base="$(basename "$bundle")"        # например for_docker
    target_name="${base#for_}"          # например docker
    [ -n "$target_name" ] || continue
    target_dir="$DEST_DIR/$target_name"
    echo "  $base/ → $target_name/"
    mkdir -p "$target_dir"
    # Сохраняем существующие runtime-файлы (их пишет бот, а не релиз).
    preserved_tmp=""
    preserved_files=()
    for rel in "${PRESERVED_RUNTIME_FILES[@]}"; do
        if [ -f "$target_dir/$rel" ]; then
            if [ -z "$preserved_tmp" ]; then
                preserved_tmp="$(mktemp -d)"
            fi
            mkdir -p "$preserved_tmp/$(dirname "$rel")"
            cp -p "$target_dir/$rel" "$preserved_tmp/$rel"
            preserved_files+=("$rel")
        fi
    done
    copy_flat "$bundle" "$target_dir"
    if [ "${#preserved_files[@]}" -gt 0 ]; then
        for rel in "${preserved_files[@]}"; do
            cp -p "$preserved_tmp/$rel" "$target_dir/$rel"
            if [ -f "$bundle/$rel" ] && ! cmp -s "$bundle/$rel" "$target_dir/$rel"; then
                echo "  ВАЖНО: сохранён существующий $target_name/$rel — runtime-изменения не перезаписаны шаблоном бандла" >&2
            fi
        done
        rm -rf "$preserved_tmp"
    fi
    GENERATED_DIRS+=("$target_dir")
    bundles_found=1
done
if [ "$bundles_found" -eq 0 ]; then
    echo "  WARNING: бандлы for_* не найдены — в $DEPLOY_SUBDIR/ не будет compose.yaml/dockerfiles/" >&2
fi

# ---------------------------------------------------------------
# 4. Состояние миграций БД телеметрии (справочно, сборку не блокирует)
#    Целевая БД — из .env (DB_REPDIX_*); db_migrate.py --status — read-only
#    (схему не меняет). При недоступности БД или ненастроенном env —
#    WARNING, а не падение. Для прод-БД проверяй вручную из репозитория:
#      pipenv run python db_migrate.py --status --db db_repdix
# ---------------------------------------------------------------
echo "[4/7] Проверяем состояние миграций БД..."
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
# 5. requirements.txt
# ---------------------------------------------------------------
echo "[5/7] Генерируем requirements.txt..."
(cd "$SRC_DIR" && pipenv requirements) > "$DEPLOY_DIR/requirements.txt"

# ---------------------------------------------------------------
# 6. README.md и app/
# ---------------------------------------------------------------
echo "[6/7] Копируем README.md и папки проекта: ${COPY_DIRS[*]} → $DEPLOY_SUBDIR/..."
cp -f "$SRC_DIR/README.md" "$DEPLOY_DIR/README.md"
for dir_name in "${COPY_DIRS[@]}"; do
    copy_tree "$dir_name" "$DEPLOY_DIR"
done

# ---------------------------------------------------------------
# 7. Финальная чистка мусора и смена владельца
# ---------------------------------------------------------------
# Чистим и меняем владельца ТОЛЬКО созданных папок (docker/ и папки
# for_*-бандлов), а не корня DEST_DIR — в корне может лежать .git.
echo "[7/7] Чистим мусор в созданных папках и меняем владельца..."
for d in "${GENERATED_DIRS[@]}"; do
    clean_tree "$d"
done
chown -R "${RUN_USER}:${RUN_GROUP}" "${GENERATED_DIRS[@]}" 2>/dev/null || {
    echo "  WARNING: не удалось сменить владельца (возможно, нужны права root)." >&2
    echo "  Попробуйте: sudo chown -R ${RUN_USER}:${RUN_GROUP} ${GENERATED_DIRS[*]}" >&2
}

# ---------------------------------------------------------------
# Итоговая памятка: миграции прод-БД телеметрии выполняются из
# репозитория на dev (прод-хост репозитория не имеет).
# ---------------------------------------------------------------
mig_total="$({ find "$SRC_DIR/migrations" -maxdepth 1 -name 'V*.sql' 2>/dev/null || true; } | wc -l)"

echo ""
echo "Готово. Сборочный контекст: $DEPLOY_DIR/"
echo "Дальше: скопируйте docker/ на прод и запустите там ./docker_build.sh."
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
