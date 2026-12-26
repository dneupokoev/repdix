#!/usr/bin/env bash

# ==============================================================================
# Скрипт: env_sync.sh
#
# Назначение:
#   1. Проверяет наличие конфигурационных файлов и выводит понятный статус.
#   2. Сверяет НАБОРЫ КЛЮЧЕЙ: .env, .env.example, for_docker/.env и
#      for_docker/.env.example; сравнивает значения .env и for_docker/.env
#      (выводит только имена различающихся ключей, без значений).
#   3. Проверяет, что значения секретных и адресных переменных из .env
#      не попали в файлы, которые попадают в git, а также в файлы бандла
#      for_docker/ (кроме самих .env).
#   4. По требованию (--write) создаёт/перегенерирует обезличенный .env.example:
#      переносит ВСЕ комментарии и порядок ключей из .env (или из существующего
#      шаблона), обнуляет значения, кроме безопасных ключей из белого списка.
#   5. По требованию (--write) копирует обезличенный .env.example в
#      for_docker/.env.example и создаёт for_docker/.env копированием
#      корневого .env, если его ещё нет (существующий prod-файл сохраняется).
#
# Режим по умолчанию — только проверка, файлы не меняются.
#
# Структура каталогов (dev-проект и бандл деплоя внутри проекта):
#   PROJECT_DIR — корень проекта (git-репозиторий, .env, .env.example)
#   DOCKER_DIR  — бандл for_docker/ (прод-специфичный .env)
#
# .env.example и for_docker/.env.example — обезличенные шаблоны: при --write
# значения обнуляются (кроме безопасных ключей). Реальные адреса и пароли
# живут только в .env и for_docker/.env (оба в .gitignore).
# ==============================================================================

set -euo pipefail

# Единая локаль для сортировки и сравнения строк: иначе сравнение отсортированных
# списков даёт «input is not in sorted order» и ложные различия ключей.
export LC_ALL=C

# ---------------------------------------------------------------
# Пути проекта и сборочного контекста
# ---------------------------------------------------------------
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="${PROJECT_DIR:-$SCRIPT_DIR}"
DOCKER_DIR="${DOCKER_DIR:-$PROJECT_DIR/for_docker}"

ENV_FILE="$PROJECT_DIR/.env"
EXAMPLE_FILE="$PROJECT_DIR/.env.example"
DOCKER_ENV_FILE="$DOCKER_DIR/.env"
DOCKER_EXAMPLE_FILE="$DOCKER_DIR/.env.example"

# Ключи repdix, значение которых безопасно публиковать в .env.example:
# перечислимые значения и числа, не содержащие адресов и секретов.
SAFE_KEYS=(
    "ADAPTER"
    "DEFAULT_DB"
    "DEFAULT_MODEL"
    "DB_REPDIX_PORT"
    "REDIS_PORT"
    "DEFAULT_CONTEXT_LENGTH"
    "SESSION_TTL_SEC"
    "SQL_QUERY_TIMEOUT"
    "LOCK_WAIT_TIMEOUT"
    "SQL_FETCH_LIMIT"
    "TECHNICAL_PREFIXES"
    "SCHEMA_CACHE_TTL_SEC"
    "SQL_MAX_JOINS"
    "SQL_MAX_SUBQUERY_DEPTH"
    "SQL_MAX_UNIONS"
    "AGENT_MAX_STEPS"
    "MAX_HISTORY"
    "MAX_ROWS_IN_RESPONSE"
    "MAX_MESSAGE_LENGTH"
    "MAX_IMAGE_BYTES"
    "STATUS_MIN_INTERVAL_SEC"
    "LOG_MAX_BYTES"
    "LOG_BACKUP_COUNT"
    "SECURITY_LOG_MAX_BYTES"
    "SECURITY_LOG_BACKUP_COUNT"
)

# Ключи repdix, чьи значения обязаны остаться только в .env: секреты,
# токены и адреса. Их значения не должны встречаться ни в одном
# отслеживаемом файле или в файлах бандла for_docker/.
PRIVATE_KEYS=(
    "TELEGRAM_TOKEN"
    "DB_MAIN_HOST"
    "DB_MAIN_PASSWORD"
    "DB_REPDIX_HOST"
    "DB_REPDIX_PASSWORD"
    "LLM_TOOL_URL"
    "LLM_TOOL_TOKEN"
    "REDIS_HOST"
    "REDIS_PASSWORD"
)

# Ключи, чьи различия между dev- и prod-окружением важны (выводятся как
# WARNING, без самих значений).
SECRET_VALUE_KEYS=(
    "TELEGRAM_TOKEN"
    "DB_MAIN_PASSWORD"
    "DB_REPDIX_PASSWORD"
    "LLM_TOOL_TOKEN"
    "REDIS_PASSWORD"
)

# Каталоги и файлы проекта, проверяемые на утечку значений из .env при
# отсутствии git. Пути относительные — от корня PROJECT_DIR. В git-репозитории
# проверяются все отслеживаемые файлы (git grep): .env в .gitignore, поэтому
# не является утечкой. Бандл for_docker/ дополнительно сканируется обычным
# grep с исключением .env и *.env (в for_docker/.env секреты легитимны).
SCAN_PATHS=(
    ".env.example"
    "README.md"
    "CHANGELOG.md"
    "AGENTS.md"
    "app"
    "config"
    "tests"
    "migrations"
    "for_docker"
    "env_sync.sh"
    "prj_start.sh"
    "db_migrate.py"
    "backfill_question_norm.py"
    "ensure_file_headers.sh"
)

RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
BLUE='\033[0;34m'
NC='\033[0m'

MODE="check"
ERRORS=0
WARNINGS=0

# ==============================================================================
# Вспомогательные функции вывода
# ==============================================================================
note() { echo -e "${BLUE}$*${NC}"; }
ok() { echo -e "${GREEN}OK:${NC} $*"; }
warn() {
    echo -e "${YELLOW}WARNING:${NC} $*"
    WARNINGS=$((WARNINGS + 1))
}
fail() {
    echo -e "${RED}FAIL:${NC} $*"
    ERRORS=$((ERRORS + 1))
}

# Инструкция по использованию — выводится ВСЕГДА (в конце и при раннем выходе).
show_usage() {
    echo
    echo -e "${BLUE}Использование:${NC}"
    echo "  ./env_sync.sh          # проверка: покажет, чего не хватает"
    echo "  ./env_sync.sh --write  # обновит шаблоны и скопирует их в for_docker/:"
    echo "                         #   - .env.example (обезличенный шаблон)"
    echo "                         #   - for_docker/.env.example (копия шаблона)"
    echo "                         #   - for_docker/.env (копия .env, если файла ещё нет)"
}

# Ошибка + инструкция + выход.
die() {
    echo -e "${RED}Ошибка: $*${NC}" >&2
    show_usage
    exit 1
}

# ==============================================================================
# Разбор аргументов
# ==============================================================================
for arg in "$@"; do
    case "$arg" in
        --write) MODE="write" ;;
        --check) MODE="check" ;;
        -h | --help)
            cat <<'USAGE'
env_sync.sh — сверка конфигурационных файлов и обезличивание .env.example

  env_sync.sh            только проверка: наборы ключей и утечки значений
  env_sync.sh --write    проверка + создание/перегенерация .env.example
                         (переносит ВСЕ комментарии и порядок ключей из .env;
                         значения обнуляются, кроме безопасных ключей).
                         Копирует шаблон в for_docker/.env.example и создаёт
                         for_docker/.env из .env, если его ещё нет
                         (существующий for_docker/.env не перезаписывается).
  env_sync.sh --check    явная проверка (то же, что режим по умолчанию)

Переменные окружения:
  PROJECT_DIR  корень проекта (по умолчанию: каталог скрипта)
  DOCKER_DIR   бандл for_docker/ (по умолчанию: $PROJECT_DIR/for_docker)
USAGE
            exit 0
            ;;
        *)
            echo -e "${RED}Ошибка: неизвестный аргумент: $arg${NC}" >&2
            show_usage
            exit 2
            ;;
    esac
done

echo -e "${BLUE}Проект:${NC}         $PROJECT_DIR"
echo -e "${BLUE}Бандл for_docker:${NC} $DOCKER_DIR"
echo

# ==============================================================================
# Работа с ключами
# ==============================================================================

# Ключ строки .env: «KEY=value» → «KEY». Пустые строки, комментарии и строки
# без «=» пропускаются; «export KEY=...» и CR в конце строки учитываются.
line_key() {
    local line="${1%$'\r'}"
    line="${line#"${line%%[![:space:]]*}"}"
    case "$line" in
        '' | '#'*) return 1 ;;
    esac
    line="${line#export }"
    case "$line" in
        *=*) printf '%s\n' "${line%%=*}" ;;
        *) return 1 ;;
    esac
}

# Значение строки .env: «KEY=value» → «value» (кавычки снимаются).
line_value() {
    local line="${1%$'\r'}"
    line="${line#"${line%%[![:space:]]*}"}"
    line="${line#export }"
    case "$line" in
        *=*) ;;
        *) return 1 ;;
    esac
    local value="${line#*=}"
    value="${value%\"}"
    value="${value#\"}"
    value="${value%\'}"
    value="${value#\'}"
    printf '%s\n' "$value"
}

# Уникальные ключи файла, в порядке встречаемости (без сортировки и comm).
file_keys() {
    local file="$1"
    local -A seen=()
    local key
    while IFS= read -r line || [ -n "$line" ]; do
        key="$(line_key "$line" || true)"
        [ -z "$key" ] && continue
        [ -n "${seen[$key]-}" ] && continue
        seen[$key]=1
        printf '%s\n' "$key"
    done <"$file"
}

# Значение ключа из файла (первое встречающееся).
file_value() {
    local file="$1" key="$2" line current
    while IFS= read -r line || [ -n "$line" ]; do
        current="$(line_key "$line" || true)"
        [ "$current" = "$key" ] || continue
        line_value "$line"
        return 0
    done <"$file"
    return 1
}

# Есть ли ключ в наборе.
in_list() {
    local needle="$1"
    shift
    local item
    for item in "$@"; do
        [ "$item" = "$needle" ] && return 0
    done
    return 1
}

# Значение безопасно для публикации: не адрес, не DN, не SID, не домен, не токен.
value_is_public_safe() {
    local value="$1"
    [ -z "$value" ] && return 0
    case "$value" in
        *",DC="* | *"DC="* | *"OU="* | *"CN="*) return 1 ;;
        *"S-1-"*) return 1 ;;
        *"://"* | *"@"* | *"."*) return 1 ;;
        *[0-9]*"."[0-9]*"."[0-9]*"."[0-9]*) return 1 ;;
    esac
    # Длинные случайные строки (подпись, токен) — не публикуем.
    if [ "${#value}" -ge 24 ]; then
        return 1
    fi
    return 0
}

# Значение не является секретом и может встречаться в документации/шаблонах
# (локальные адреса и общеизвестные заглушки) — такие значения не проверяем
# на утечку, чтобы избежать ложных срабатываний.
value_is_benign_for_leak_check() {
    local value="$1"
    case "$value" in
        localhost | 127.0.0.1 | ::1 | redis | no-key | true | false)
            return 0
            ;;
        http://localhost* | http://127.0.0.1* | https://localhost* | https://127.0.0.1*)
            return 0
            ;;
        # Публичный эндпоинт из README §8.2 — не секрет и упоминается в документации.
        https://opencode.ai/*)
            return 0
            ;;
    esac
    return 1
}

# Сверка наборов ключей двух файлов. Результат — в глобальных массивах
# MISSING_KEYS (есть в ref_file, нет в target_file) и EXTRA_KEYS.
collect_key_diff() {
    local ref_file="$1"
    local target_file="$2"
    local -a ref_keys=()
    local -a target_keys=()
    local key candidate found

    mapfile -t ref_keys < <(file_keys "$ref_file")
    mapfile -t target_keys < <(file_keys "$target_file")
    MISSING_KEYS=()
    EXTRA_KEYS=()

    for key in "${ref_keys[@]}"; do
        found=0
        for candidate in "${target_keys[@]}"; do
            [ "$candidate" = "$key" ] && found=1 && break
        done
        [ "$found" -eq 0 ] && MISSING_KEYS+=("$key")
    done
    for key in "${target_keys[@]}"; do
        found=0
        for candidate in "${ref_keys[@]}"; do
            [ "$candidate" = "$key" ] && found=1 && break
        done
        [ "$found" -eq 0 ] && EXTRA_KEYS+=("$key")
    done
    return 0
}

# Генерация обезличенного шаблона из .env С СОХРАНЕНИЕМ комментариев и порядка.
# Проходит по source_env строка за строкой:
#   - комментарии и пустые строки переносятся «как есть»;
#   - для ключей значение сохраняется только у SAFE_KEYS (и если оно публично
#     безопасно), остальные ключи обнуляются.
generate_anonymized_from_env() {
    local source_env="$1"
    local line stripped key value keep
    while IFS= read -r line || [ -n "$line" ]; do
        stripped="${line%$'\r'}"
        key="$(line_key "$stripped" || true)"
        if [ -z "$key" ]; then
            # Комментарий или пустая строка — переносим как есть.
            printf '%s\n' "$stripped"
            continue
        fi
        value="$(line_value "$stripped" || true)"
        keep=""
        if in_list "$key" "${SAFE_KEYS[@]}" && value_is_public_safe "$value"; then
            keep="$value"
        fi
        printf '%s=%s\n' "$key" "$keep"
    done <"$source_env"
}

# ==============================================================================
# 0. ПРОВЕРКА НАЛИЧИЯ ФАЙЛОВ
# ==============================================================================
note "0. Проверка наличия файлов"

if [ ! -d "$PROJECT_DIR" ]; then
    die "каталог проекта не найден: $PROJECT_DIR"
fi

if [ -f "$ENV_FILE" ]; then
    ok "$ENV_FILE — найден"
else
    die "файл $ENV_FILE не найден в корне проекта (обязателен)"
fi

EXAMPLE_EXISTS=1
if [ -f "$EXAMPLE_FILE" ]; then
    ok "$EXAMPLE_FILE — найден"
else
    warn "$EXAMPLE_FILE — отсутствует (создайте: $0 --write)"
    EXAMPLE_EXISTS=0
fi

DOCKER_ENV_EXISTS=0
if [ -f "$DOCKER_ENV_FILE" ]; then
    ok "$DOCKER_ENV_FILE — найден"
    DOCKER_ENV_EXISTS=1
else
    warn "$DOCKER_ENV_FILE — отсутствует (создайте: $0 --write)"
fi

DOCKER_EXAMPLE_EXISTS=0
if [ -f "$DOCKER_EXAMPLE_FILE" ]; then
    ok "$DOCKER_EXAMPLE_FILE — найден"
    DOCKER_EXAMPLE_EXISTS=1
else
    warn "$DOCKER_EXAMPLE_FILE — отсутствует (создайте: $0 --write)"
fi

# ==============================================================================
# 1. СВЕРКА НАБОРОВ КЛЮЧЕЙ
# ==============================================================================
note "1. Сверка наборов ключей"

mapfile -t ENV_KEYS < <(file_keys "$ENV_FILE")
if [ "$EXAMPLE_EXISTS" -eq 1 ]; then
    mapfile -t EXAMPLE_KEYS < <(file_keys "$EXAMPLE_FILE")
else
    EXAMPLE_KEYS=()
fi

if [ "${#ENV_KEYS[@]}" -eq 0 ]; then
    fail "в $ENV_FILE не найдено ни одного ключа"
fi

# 1a. .env ↔ .env.example
if [ "$EXAMPLE_EXISTS" -eq 0 ]; then
    if [ "$MODE" = "write" ]; then
        note "$EXAMPLE_FILE отсутствует — будет создан в шаге 3"
    else
        fail "шаблон $EXAMPLE_FILE отсутствует — создайте его командой: $0 --write"
    fi
else
    collect_key_diff "$ENV_FILE" "$EXAMPLE_FILE"
    if [ "${#MISSING_KEYS[@]}" -gt 0 ]; then
        if [ "$MODE" = "write" ]; then
            warn "в $EXAMPLE_FILE нет ключей (шаблон неполон, будет исправлен в шаге 3): ${MISSING_KEYS[*]}"
        else
            fail "в $EXAMPLE_FILE нет ключей (шаблон неполон): ${MISSING_KEYS[*]}"
        fi
    else
        ok "$EXAMPLE_FILE покрывает все ${#ENV_KEYS[@]} ключей $ENV_FILE"
    fi
    if [ "${#EXTRA_KEYS[@]}" -gt 0 ]; then
        warn "в $EXAMPLE_FILE есть ключи, отсутствующие в $ENV_FILE: ${EXTRA_KEYS[*]}"
    fi
fi

# 1b. .env ↔ for_docker/.env
if [ "$DOCKER_ENV_EXISTS" -eq 1 ]; then
    collect_key_diff "$ENV_FILE" "$DOCKER_ENV_FILE"
    if [ "${#MISSING_KEYS[@]}" -gt 0 ]; then
        warn "в $DOCKER_ENV_FILE нет ключей из $ENV_FILE: ${MISSING_KEYS[*]}"
    else
        ok "$DOCKER_ENV_FILE покрывает все ${#ENV_KEYS[@]} ключей $ENV_FILE"
    fi
    if [ "${#EXTRA_KEYS[@]}" -gt 0 ]; then
        warn "в $DOCKER_ENV_FILE есть посторонние ключи: ${EXTRA_KEYS[*]}"
    fi
    # Одинаковые ключи с разными значениями — источник «тихих» различий dev/prod.
    for key in "${ENV_KEYS[@]}"; do
        docker_value="$(file_value "$DOCKER_ENV_FILE" "$key" || true)"
        root_value="$(file_value "$ENV_FILE" "$key" || true)"
        [ "$root_value" = "$docker_value" ] && continue
        # Значения различаются: это нормально для dev/prod. Показываем только
        # имя ключа, не само значение.
        if in_list "$key" "${SECRET_VALUE_KEYS[@]}"; then
            warn "$key: значения $ENV_FILE и $DOCKER_ENV_FILE различаются"
        else
            note "различие значения: $key (в $ENV_FILE и $DOCKER_ENV_FILE)"
        fi
    done
else
    note "$DOCKER_ENV_FILE отсутствует — сверка контейнерного окружения пропущена"
fi

# 1c. .env ↔ for_docker/.env.example и совпадение шаблонов
if [ "$DOCKER_EXAMPLE_EXISTS" -eq 1 ]; then
    collect_key_diff "$ENV_FILE" "$DOCKER_EXAMPLE_FILE"
    if [ "${#MISSING_KEYS[@]}" -gt 0 ]; then
        if [ "$MODE" = "write" ]; then
            warn "в $DOCKER_EXAMPLE_FILE нет ключей (шаблон неполон, будет синхронизирован в шаге 4): ${MISSING_KEYS[*]}"
        else
            fail "в $DOCKER_EXAMPLE_FILE нет ключей (шаблон неполон): ${MISSING_KEYS[*]}"
        fi
    else
        ok "$DOCKER_EXAMPLE_FILE покрывает все ${#ENV_KEYS[@]} ключей $ENV_FILE"
    fi
    if [ "${#EXTRA_KEYS[@]}" -gt 0 ]; then
        warn "в $DOCKER_EXAMPLE_FILE есть ключи, отсутствующие в $ENV_FILE: ${EXTRA_KEYS[*]}"
    fi
    if [ "$EXAMPLE_EXISTS" -eq 1 ]; then
        if cmp -s "$EXAMPLE_FILE" "$DOCKER_EXAMPLE_FILE"; then
            ok "$DOCKER_EXAMPLE_FILE совпадает с $EXAMPLE_FILE"
        else
            warn "$DOCKER_EXAMPLE_FILE отличается от $EXAMPLE_FILE — синхронизируйте: $0 --write"
        fi
    fi
else
    note "$DOCKER_EXAMPLE_FILE отсутствует — сверка шаблона бандла пропущена"
fi

# ==============================================================================
# 2. ПРОВЕРКА НА УТЕЧКУ ЗНАЧЕНИЙ В ФАЙЛЫ РЕПОЗИТОРИЯ И БАНДЛА for_docker/
# ==============================================================================
note "2. Проверка: значения из $ENV_FILE не попали в файлы репозитория и бандла for_docker/"

USE_GIT_GREP=0
if command -v git >/dev/null 2>&1 && git -C "$PROJECT_DIR" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
    USE_GIT_GREP=1
fi

scan_targets=()
for path in "${SCAN_PATHS[@]}"; do
    [ -e "$PROJECT_DIR/$path" ] && scan_targets+=("$path")
done

# Поиск значения в файлах, попадающих в git, и в бандле for_docker/.
# git grep видит только отслеживаемые файлы репозитория, поэтому .env
# (в .gitignore) не даёт ложных срабатываний. Бандл for_docker/ дополнительно
# сканируется обычным grep с исключением .env и *.env
# (в for_docker/.env секреты легитимны).
find_value_in_tracked() {
    local value="$1" path abs
    if [ "$USE_GIT_GREP" -eq 1 ]; then
        git -C "$PROJECT_DIR" grep -l -F -e "$value" -- . 2>/dev/null || true
    else
        for path in "${scan_targets[@]}"; do
            abs="$PROJECT_DIR/$path"
            if [ -d "$abs" ]; then
                if grep -rFq -e "$value" --exclude=".env" --exclude="*.env" -- "$abs" 2>/dev/null; then
                    printf '%s\n' "$path"
                fi
            elif [ -f "$abs" ]; then
                if grep -Fq -e "$value" -- "$abs" 2>/dev/null; then
                    printf '%s\n' "$path"
                fi
            fi
        done
    fi
    if [ -d "$DOCKER_DIR" ]; then
        if grep -rFq -e "$value" --exclude=".env" --exclude="*.env" --exclude-dir=".git" -- "$DOCKER_DIR" 2>/dev/null; then
            printf '%s\n' "$DOCKER_DIR"
        fi
    fi
    return 0
}

leaks=0
checked=0
for key in "${PRIVATE_KEYS[@]}"; do
    value="$(file_value "$ENV_FILE" "$key" || true)"
    [ -z "$value" ] && continue
    [ "${#value}" -lt 4 ] && continue
    value_is_benign_for_leak_check "$value" && continue
    checked=$((checked + 1))
    hits="$(find_value_in_tracked "$value" | sort -u)"
    if [ -n "$hits" ]; then
        fail "$key: значение найдено в файлах: $(printf '%s' "$hits" | tr '\n' ' ')"
        leaks=$((leaks + 1))
    fi
done

if [ "$leaks" -eq 0 ]; then
    if [ "$checked" -eq 0 ]; then
        warn "не найдено ни одного непустого значения в PRIVATE_KEYS — проверка утечек не выполнила сканирование"
    else
        ok "значения $checked секретных/адресных ключей не найдены в файлах репозитория и бандла for_docker/"
    fi
fi

# ==============================================================================
# 3. ГЕНЕРАЦИЯ ОБЕЗЛИЧЕННОГО .env.example (--write)
# ==============================================================================
if [ "$MODE" = "write" ]; then
    note "3. Перегенерация $EXAMPLE_FILE"

    # Права на запись: существующий файл или каталог проекта (для создания).
    if [ "$EXAMPLE_EXISTS" -eq 1 ]; then
        if [ ! -w "$EXAMPLE_FILE" ]; then
            die "нет прав на запись $EXAMPLE_FILE (запустите от владельца проекта или через sudo)"
        fi
    else
        if [ ! -w "$PROJECT_DIR" ]; then
            die "нет прав на запись в каталог проекта $PROJECT_DIR (запустите от владельца проекта или через sudo)"
        fi
    fi

    tmp_file="$(mktemp "${TMPDIR:-/tmp}/env_sync_example.XXXXXX")"
    trap 'rm -f "$tmp_file"' EXIT

    if [ "$EXAMPLE_EXISTS" -eq 1 ]; then
        # Источник структуры — существующий .env.example: комментарии и порядок
        # ключей сохраняются, значения обнуляются кроме безопасных ключей.
        while IFS= read -r line || [ -n "$line" ]; do
            stripped="${line%$'\r'}"
            key="$(line_key "$stripped" || true)"
            if [ -z "$key" ]; then
                printf '%s\n' "$stripped" >>"$tmp_file"
                continue
            fi
            value="$(file_value "$ENV_FILE" "$key" || true)"
            keep=""
            if in_list "$key" "${SAFE_KEYS[@]}" && value_is_public_safe "$value"; then
                keep="$value"
            fi
            printf '%s=%s\n' "$key" "$keep" >>"$tmp_file"
        done <"$EXAMPLE_FILE"

        # Ключи из .env, которых нет в шаблоне, дописываются в конец:
        # шаблон обязан покрывать всю конфигурацию; безопасные значения
        # сохраняются по тем же правилам, что и для существующих ключей.
        for key in "${ENV_KEYS[@]}"; do
            found=0
            for candidate in "${EXAMPLE_KEYS[@]}"; do
                [ "$candidate" = "$key" ] && found=1 && break
            done
            if [ "$found" -eq 0 ]; then
                value="$(file_value "$ENV_FILE" "$key" || true)"
                keep=""
                if in_list "$key" "${SAFE_KEYS[@]}" && value_is_public_safe "$value"; then
                    keep="$value"
                fi
                printf '%s=%s\n' "$key" "$keep" >>"$tmp_file"
            fi
        done
    else
        # Шаблона нет — создаём с нуля из .env, ПЕРЕНОСЯ ВСЕ комментарии и
        # порядок ключей; значения обнуляются кроме безопасных ключей.
        generate_anonymized_from_env "$ENV_FILE" >>"$tmp_file"
    fi

    if [ "$EXAMPLE_EXISTS" -eq 1 ]; then
        chmod --reference="$EXAMPLE_FILE" "$tmp_file"
    else
        chmod 644 "$tmp_file"
    fi
    mv "$tmp_file" "$EXAMPLE_FILE"
    trap - EXIT
    if [ "$EXAMPLE_EXISTS" -eq 1 ]; then
        ok "$EXAMPLE_FILE перезаписан: комментарии сохранены, значения обнулены кроме безопасных ключей"
    else
        ok "$EXAMPLE_FILE создан из $ENV_FILE: комментарии перенесены, значения обнулены кроме безопасных ключей"
    fi

fi

# ==============================================================================
# 4. СИНХРОНИЗАЦИЯ КОНФИГУРАЦИИ В БАНДЛЕ for_docker/ (--write)
# ==============================================================================
if [ "$MODE" = "write" ]; then
    note "4. Синхронизация конфигурации в $DOCKER_DIR/"

    if [ ! -d "$DOCKER_DIR" ]; then
        die "каталог $DOCKER_DIR не найден (создайте его или укажите другой путь через DOCKER_DIR)"
    fi

    if [ ! -w "$DOCKER_DIR" ]; then
        die "нет прав на запись в $DOCKER_DIR"
    fi

    # ---------------------------------------------------------------
    # 4a. for_docker/.env.example — копия обезличенного шаблона
    # ---------------------------------------------------------------
    note "копируем $EXAMPLE_FILE → $DOCKER_EXAMPLE_FILE..."
    tmp_docker_example="$(mktemp "${TMPDIR:-/tmp}/env_sync_docker_example.XXXXXX")"
    trap 'rm -f "$tmp_docker_example"' EXIT

    cp "$EXAMPLE_FILE" "$tmp_docker_example"
    if [ -f "$DOCKER_EXAMPLE_FILE" ]; then
        chmod --reference="$DOCKER_EXAMPLE_FILE" "$tmp_docker_example"
    else
        chmod 644 "$tmp_docker_example"
    fi
    mv "$tmp_docker_example" "$DOCKER_EXAMPLE_FILE"
    trap - EXIT
    ok "$DOCKER_EXAMPLE_FILE синхронизирован с $EXAMPLE_FILE (обезличенный шаблон)"

    # ---------------------------------------------------------------
    # 4b. for_docker/.env — реальное окружение контейнера
    # ---------------------------------------------------------------
    if [ -f "$DOCKER_ENV_FILE" ]; then
        ok "$DOCKER_ENV_FILE уже существует — сохраняем (прод-специфичные значения не перезаписываются)"
    else
        note "создаём $DOCKER_ENV_FILE..."
        tmp_docker_env="$(mktemp "${TMPDIR:-/tmp}/env_sync_docker_env.XXXXXX")"
        trap 'rm -f "$tmp_docker_env"' EXIT

        if [ -r "$ENV_FILE" ]; then
            # Копируем реальные значения из проекта — контейнер сразу готов к запуску.
            cp -p "$ENV_FILE" "$tmp_docker_env"
            mv "$tmp_docker_env" "$DOCKER_ENV_FILE"
            trap - EXIT
            ok "$DOCKER_ENV_FILE создан копированием $ENV_FILE (реальные значения)"
        else
            # Проектный .env недоступен для чтения — создаём из ключей с пустыми
            # значениями, пользователь заполнит реальные значения.
            warn "$ENV_FILE недоступен для чтения — создаём $DOCKER_ENV_FILE с пустыми значениями"
            for key in "${ENV_KEYS[@]}"; do
                printf '%s=\n' "$key" >>"$tmp_docker_env"
            done
            mv "$tmp_docker_env" "$DOCKER_ENV_FILE"
            trap - EXIT
            warn "заполните реальные значения в $DOCKER_ENV_FILE перед запуском контейнера"
        fi
    fi

    # После записи проверяем оба шаблона: они обязаны оставаться обезличенными.
    for check_file in "$EXAMPLE_FILE" "$DOCKER_EXAMPLE_FILE"; do
        for key in "${PRIVATE_KEYS[@]}"; do
            value="$(file_value "$check_file" "$key" || true)"
            [ -z "$value" ] && continue
            fail "$key: в $check_file осталось значение — обезличивание не выполнено"
        done
    done
fi

# ==============================================================================
# Итог
# ==============================================================================
echo
if [ "$ERRORS" -gt 0 ]; then
    echo -e "${RED}Итог: ошибок $ERRORS, предупреждений $WARNINGS${NC}"
else
    echo -e "${GREEN}Итог: ошибок 0, предупреждений $WARNINGS${NC}"
fi

# ВСЕГДА показываем инструкцию.
show_usage

if [ "$ERRORS" -gt 0 ]; then
    exit 1
fi
