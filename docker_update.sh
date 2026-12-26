#!/bin/bash
# docker_update.sh
#
# Готовит папку docker/ как сборочный контекст для прода:
#   app/, static/, templates/, dockerfiles/, compose.yaml, requirements.txt, README.md
#
# Исходники берутся из dev-проекта (pydev), результат складывается в
# отдельный каталог назначения (dima), принадлежащий тому, кто запустил скрипт.
#
# Каталог config/ не копируется: в проде конфигурация живёт в docker/config/
# (вне git) и монтируется в контейнер томом (CONFIG_DIR в compose.yaml).
#
# Использование:
#   ./docker_update.sh           # без pipenv lock (быстро, для итераций)
#   ./docker_update.sh --lock    # с pipenv lock (для релиза, фиксирует версии)
#
# Пути можно переопределить через переменные окружения:
#   SRC_DIR=/путь/к/исходникам DEST_DIR=/путь/к/назначению ./docker_update.sh
#
# На проде:
#   cd /home/dima/opt/dix/repdix/docker && docker compose up -d --build

set -e

# ---------------------------------------------------------------
# Пути и пользователь
# ---------------------------------------------------------------
SRC_DIR="${SRC_DIR:-/home/pydev/opt/dix/repdix}"
DEST_DIR="${DEST_DIR:-/home/pydev/opt/dix/repdix/docker}"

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
# Проверки и подготовка
# ---------------------------------------------------------------
if [ ! -d "$SRC_DIR" ]; then
    echo "ОШИБКА: исходный каталог не найден: $SRC_DIR" >&2
    exit 1
fi

mkdir -p "$DEST_DIR"

echo "Источники : $SRC_DIR"
echo "Назначение: $DEST_DIR"
echo "Владелец  : ${RUN_USER}:${RUN_GROUP}"
echo ""

# ---------------------------------------------------------------
# 0. (опционально) pipenv lock
# ---------------------------------------------------------------
if [ "$RUN_LOCK" -eq 1 ]; then
    echo "[1/9] pipenv lock (фиксируем версии зависимостей)..."
    (cd "$SRC_DIR" && pipenv lock)
else
    echo "[1/9] pipenv lock пропущен (используйте --lock, чтобы включить)"
fi

# ---------------------------------------------------------------
# 1. requirements.txt
# ---------------------------------------------------------------
echo "[2/9] генерируем requirements.txt..."
(cd "$SRC_DIR" && pipenv requirements) > "$DEST_DIR/requirements.txt"

# ---------------------------------------------------------------
# 2. README.md
# ---------------------------------------------------------------
echo "[3/9] копируем README.md..."
cp -f "$SRC_DIR/README.md" "$DEST_DIR/README.md"

# ---------------------------------------------------------------
# 3. app/
# ---------------------------------------------------------------
echo "[4/9] копируем app/..."
rm -rf "$DEST_DIR/app"
cp -R "$SRC_DIR/app" "$DEST_DIR/app"

# ---------------------------------------------------------------
# 4. static/ и templates/ (в repdix отсутствуют — создаются пустыми)
# ---------------------------------------------------------------
echo "[5/9] копируем static/ и templates/..."
rm -rf "$DEST_DIR/static" "$DEST_DIR/templates"

# static/ — если есть в корне проекта
if [ -d "$SRC_DIR/static" ]; then
    cp -R "$SRC_DIR/static" "$DEST_DIR/static"
else
    echo "  WARNING: static/ не найден, создаю пустой..."
    mkdir -p "$DEST_DIR/static"
fi

# templates/ — может быть в корне ИЛИ внутри app/
if [ -d "$SRC_DIR/templates" ]; then
    cp -R "$SRC_DIR/templates" "$DEST_DIR/templates"
elif [ -d "$SRC_DIR/app/templates" ]; then
    cp -R "$SRC_DIR/app/templates" "$DEST_DIR/templates"
else
    echo "  WARNING: templates/ не найден ни в корне, ни в app/, создаю пустой..."
    mkdir -p "$DEST_DIR/templates"
fi

# ---------------------------------------------------------------
# 5. dockerfiles/
# ---------------------------------------------------------------
echo "[6/9] копируем dockerfiles/..."

if [ -d "$SRC_DIR/dockerfiles" ]; then
    # Если папка лежит в исходном проекте
    rm -rf "$DEST_DIR/dockerfiles"
    cp -R "$SRC_DIR/dockerfiles" "$DEST_DIR/dockerfiles"
elif [ -d "$DEST_DIR/dockerfiles" ]; then
    # Если папка уже есть в назначении (например, на проде)
    echo "  dockerfiles/ уже находится в $DEST_DIR, пропускаем."
else
    echo "ОШИБКА: Папка с Dockerfile'ами не найдена ни в $SRC_DIR, ни в $DEST_DIR" >&2
    exit 1
fi

# ---------------------------------------------------------------
# 6. compose.yaml
# ---------------------------------------------------------------
echo "[7/9] копируем compose.yaml..."

if [ -f "$SRC_DIR/compose.yaml" ]; then
    # Если файл лежит в исходном проекте
    cp -f "$SRC_DIR/compose.yaml" "$DEST_DIR/compose.yaml"
elif [ -f "$DEST_DIR/compose.yaml" ]; then
    # Если файл уже есть в назначении
    echo "  compose.yaml уже находится в $DEST_DIR, пропускаем."
else
    echo "ОШИБКА: compose.yaml не найден ни в $SRC_DIR, ни в $DEST_DIR" >&2
    exit 1
fi

# ---------------------------------------------------------------
# 7. Чистка мусора
# ---------------------------------------------------------------
echo "[8/9] чистим мусор в $DEST_DIR/..."

# Удаляем папки (с флагом -prune, чтобы find не пытался зайти внутрь удаляемой папки)
find "$DEST_DIR" -type d -name "__pycache__" -prune -exec rm -rf {} + 2>/dev/null || true
find "$DEST_DIR" -type d -name ".pytest_cache" -prune -exec rm -rf {} + 2>/dev/null || true
find "$DEST_DIR" -type d -name ".git" -prune -exec rm -rf {} + 2>/dev/null || true

# Удаляем файлы
find "$DEST_DIR" -type f -name "*.pyc" -delete 2>/dev/null || true
find "$DEST_DIR" -type f -name "*.log" -delete 2>/dev/null || true
find "$DEST_DIR" -type f -name ".gitignore" -delete 2>/dev/null || true

# Удаляем файлы/папки, начинающиеся на .aider
find "$DEST_DIR" -name ".aider*" -exec rm -rf {} + 2>/dev/null || true

# ---------------------------------------------------------------
# 8. Смена владельца на текущего пользователя
# ---------------------------------------------------------------
echo "[9/9] меняем владельца на ${RUN_USER}:${RUN_GROUP}..."
chown -R "${RUN_USER}:${RUN_GROUP}" "$DEST_DIR" 2>/dev/null || {
    echo "  WARNING: не удалось сменить владельца (возможно, нужны права root)." >&2
    echo "  Попробуйте: sudo chown -R ${RUN_USER}:${RUN_GROUP} $DEST_DIR" >&2
}

echo ""
echo "Готово. Сборочный контекст в $DEST_DIR/"
