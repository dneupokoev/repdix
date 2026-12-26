#!/usr/bin/env bash

# ==============================================================================
# Скрипт: env_sync.sh
#
# Назначение:
#   1. Проверяет наличие конфигурационных файлов и выводит понятный статус.
#   2. Сверяет НАБОРЫ КЛЮЧЕЙ: .env, .env.example и for_docker/.env.
#   3. Проверяет, что значения секретных и адресных переменных из .env
#      не попали в файлы, которые попадают в git (.env.example, документация,
#      тесты, скрипты), а также в файлы бандла for_docker/.
#   4. По требованию (--write) создаёт/перегенерирует обезличенный .env.example:
#      переносит ВСЕ комментарии и порядок ключей из .env (или из существующего
#      шаблона), обнуляет значения, кроме безопасных ключей из белого списка.
#   5. По требованию (--write) обеспечивает наличие for_docker/.env и
#      for_docker/.env.example: создаёт их, если отсутствуют.
#
# Режим по умолчанию — только проверка, файлы не меняются.
#
# Структура каталогов (dev-проект и бандл деплоя):
#   PROJECT_DIR — исходный dev-проект (git-репозиторий, .env, .env.example)
#   DOCKER_DIR  — бандл for_docker/ (прод-специфичный .env; docker_update.sh
#                 разворачивает его в docker/)
#
# .env.example и for_docker/.env.example — обезличенные шаблоны: при --write
# значения обнуляются (кроме безопасных ключей). Реальные адреса и пароли
# живут только в .env (в .gitignore).
# ==============================================================================

set -euo pipefail

# Единая локаль для сортировки и сравнения строк: иначе сравнение отсортированных
# списков даёт «input is not in sorted order» и ложные различия ключей.
export LC_ALL=C

# ---------------------------------------------------------------
# Пути проекта и сборочного контекста
# ---------------------------------------------------------------
PROJECT_DIR="${PROJECT_DIR:-/home/pydev/opt/dix/repdix}"
DOCKER_DIR="${DOCKER_DIR:-/home/pydev/opt/dix/repdix/for_docker}"

ENV_FILE="$PROJECT_DIR/.env"
EXAMPLE_FILE="$PROJECT_DIR/.env.example"
DOCKER_ENV_FILE="$DOCKER_DIR/.env"
DOCKER_EXAMPLE_FILE="$DOCKER_DIR/.env.example"

# Ключи, значение которых безопасно публиковать в .env.example: перечислимые
# значения и числа, не содержащие адресов, имён доменов, DN, SID и секретов.
SAFE_KEYS=(
    "ENVIRONMENT"
    "LOG_LEVEL"
    "COOKIE_SECURE"
    "COOKIE_SAMESITE"
    "SESSION_LIFETIME_SECONDS"
    "SESSION_RECHECK_SECONDS"
    "RECHECK_CACHE_SECONDS"
    "LOGIN_MAX_ATTEMPTS"
    "LOGIN_WINDOW_SECONDS"
    "LDAP_CONNECT_TIMEOUT"
    "LDAP_SEARCH_TIMEOUT"
    "LDAP_VALIDATE_CERT"
)

# Ключи, чьи значения обязаны остаться только в .env: секреты, адреса, DN, SID,
# домены. Их значения не должны встречаться ни в одном отслеживаемом файле.
PRIVATE_KEYS=(
    "SECRET_KEY"
    "BASE_URL"
    "COOKIE_DOMAIN"
    "ALLOWED_REDIRECT_SUFFIXES"
    "LDAP_URL"
    "LDAP_URL_FALLBACK"
    "LDAP_SERVER_NAMES"
    "LDAP_BASE_DN"
    "LDAP_BIND_DN"
    "LDAP_BIND_PASSWORD"
    "LDAP_AD_DOMAIN"
    "LDAP_USER_BIND_FORMAT"
    "ACCESS_GATE_GROUP_SIDS"
    "ACCESS_GATE_GROUP_DN"
)

# Каталоги и файлы проекта, проверяемые на утечку значений из .env. Пути
# относительные — от корня PROJECT_DIR. В git-репозитории проверяются только
# отслеживаемые файлы (git grep): .env в .gitignore, поэтому не является
# утечкой, но и не сканируется как «git-файлы». Контекст сборки (DOCKER_DIR)
# лежит вне репозитория и сканируется отдельно обычным grep.
SCAN_PATHS=(
    ".env.example"
    "README.md"
    "TZ.md"
    "CHANGELOG.md"
    "AGENTS.md"
    "app"
    "static"
    "templates"
    "tests"
    "scripts"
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
    echo "  ./env_sync.sh --write  # создаст все недостающие файлы:"
    echo "                         #   - .env.example (если нет)"
    echo "                         #   - for_docker/.env.example (если нет)"
    echo "                         #   - for_docker/.env (если нет)"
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
                         Также создаёт for_docker/.env и for_docker/.env.example, если их нет.
  env_sync.sh --check    явная проверка (то же, что режим по умолчанию)

Переменные окружения:
  PROJECT_DIR  исходный dev-проект (по умолчанию: /home/pydev/opt/dix/repdix)
  DOCKER_DIR   бандл for_docker/ (по умолчанию: /home/pydev/opt/dix/repdix/for_docker)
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

if [ -f "$DOCKER_ENV_FILE" ]; then
    ok "$DOCKER_ENV_FILE — найден"
else
    warn "$DOCKER_ENV_FILE — отсутствует (создайте: $0 --write)"
fi

if [ -f "$DOCKER_EXAMPLE_FILE" ]; then
    ok "$DOCKER_EXAMPLE_FILE — найден"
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

missing_in_example=()
extra_in_example=()
if [ "$EXAMPLE_EXISTS" -eq 1 ]; then
    for key in "${ENV_KEYS[@]}"; do
        found=0
        for candidate in "${EXAMPLE_KEYS[@]}"; do
            [ "$candidate" = "$key" ] && found=1 && break
        done
        [ "$found" -eq 0 ] && missing_in_example+=("$key")
    done
    for key in "${EXAMPLE_KEYS[@]}"; do
        found=0
        for candidate in "${ENV_KEYS[@]}"; do
            [ "$candidate" = "$key" ] && found=1 && break
        done
        [ "$found" -eq 0 ] && extra_in_example+=("$key")
    done
fi

if [ "$EXAMPLE_EXISTS" -eq 0 ]; then
    fail "шаблон $EXAMPLE_FILE отсутствует — создайте его командой: $0 --write"
elif [ "${#missing_in_example[@]}" -gt 0 ]; then
    fail "в $EXAMPLE_FILE нет ключей (шаблон неполон): ${missing_in_example[*]}"
else
    ok "$EXAMPLE_FILE покрывает все ${#ENV_KEYS[@]} ключей $ENV_FILE"
fi
if [ "$EXAMPLE_EXISTS" -eq 1 ] && [ "${#extra_in_example[@]}" -gt 0 ]; then
    warn "в $EXAMPLE_FILE есть ключи, отсутствующие в $ENV_FILE: ${extra_in_example[*]}"
fi

if [ -f "$DOCKER_ENV_FILE" ]; then
    mapfile -t DOCKER_KEYS < <(file_keys "$DOCKER_ENV_FILE")
    docker_missing=()
    docker_extra=()
    for key in "${ENV_KEYS[@]}"; do
        found=0
        for candidate in "${DOCKER_KEYS[@]}"; do
            [ "$candidate" = "$key" ] && found=1 && break
        done
        [ "$found" -eq 0 ] && docker_missing+=("$key")
    done
    for key in "${DOCKER_KEYS[@]}"; do
        found=0
        for candidate in "${ENV_KEYS[@]}"; do
            [ "$candidate" = "$key" ] && found=1 && break
        done
        [ "$found" -eq 0 ] && docker_extra+=("$key")
    done
    if [ "${#docker_missing[@]}" -gt 0 ]; then
        warn "в $DOCKER_ENV_FILE нет ключей из $ENV_FILE: ${docker_missing[*]}"
    else
        ok "$DOCKER_ENV_FILE покрывает все ${#ENV_KEYS[@]} ключей $ENV_FILE"
    fi
    if [ "${#docker_extra[@]}" -gt 0 ]; then
        warn "в $DOCKER_ENV_FILE есть посторонние ключи: ${docker_extra[*]}"
    fi
    # Одинаковые ключи с разными значениями — источник «тихих» различий dev/prod.
    for key in "${ENV_KEYS[@]}"; do
        root_value="$(file_value "$ENV_FILE" "$key" || true)"
        docker_value="$(file_value "$DOCKER_ENV_FILE" "$key" || true)"
        [ "$root_value" = "$docker_value" ] && continue
        # Значения различаются: это нормально для dev/prod, но секрет и адрес
        # не должны различаться «случайно» — показываем факт, не само значение.
        case "$key" in
            SECRET_KEY | LDAP_BIND_PASSWORD)
                warn "$key: значения $ENV_FILE и $DOCKER_ENV_FILE различаются"
                ;;
            *)
                note "различие значения: $key (в $ENV_FILE и $DOCKER_ENV_FILE)"
                ;;
        esac
    done
else
    note "$DOCKER_ENV_FILE отсутствует — сверка контейнерного окружения пропущена"
fi

# ==============================================================================
# 2. ПРОВЕРКА НА УТЕЧКУ ЗНАЧЕНИЙ В ФАЙЛЫ РЕПОЗИТОРИЯ И КОНТЕКСТА СБОРКИ
# ==============================================================================
note "2. Проверка: значения из $ENV_FILE не попали в файлы репозитория и контекста сборки"

USE_GIT_GREP=0
if command -v git >/dev/null 2>&1 && git -C "$PROJECT_DIR" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
    USE_GIT_GREP=1
fi

scan_targets=()
for path in "${SCAN_PATHS[@]}"; do
    [ -e "$PROJECT_DIR/$path" ] && scan_targets+=("$path")
done

# Поиск значения в файлах, попадающих в git, и в контексте сборки.
# git grep видит только отслеживаемые файлы репозитория, поэтому .env
# (в .gitignore) не даёт ложных срабатываний. Контекст сборки лежит вне
# репозитория: сканируется обычным grep с исключением .env и *.env
# (в for_docker/.env секреты легитимны).
find_value_in_tracked() {
    local value="$1" path abs
    if [ "$USE_GIT_GREP" -eq 1 ]; then
        for path in "${scan_targets[@]}"; do
            if git -C "$PROJECT_DIR" grep -l -F -e "$value" -- "$path" 2>/dev/null | grep -q .; then
                printf '%s\n' "$path"
            fi
        done
    else
        for path in "${scan_targets[@]}"; do
            abs="$PROJECT_DIR/$path"
            if grep -rFq -e "$value" --exclude=".env" --exclude="*.env" -- "$abs" 2>/dev/null; then
                printf '%s\n' "$path"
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
    checked=$((checked + 1))
    hits="$(find_value_in_tracked "$value")"
    if [ -n "$hits" ]; then
        fail "$key: значение найдено в файлах: $(printf '%s' "$hits" | tr '\n' ' ')"
        leaks=$((leaks + 1))
    fi
done

if [ "$leaks" -eq 0 ]; then
    ok "значения $checked секретных/адресных ключей не найдены в файлах репозитория и контекста сборки"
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

        # Ключи из .env, которых нет в шаблоне, дописываются с пустым значением:
        # шаблон обязан покрывать всю конфигурацию.
        for key in "${ENV_KEYS[@]}"; do
            found=0
            for candidate in "${EXAMPLE_KEYS[@]}"; do
                [ "$candidate" = "$key" ] && found=1 && break
            done
            [ "$found" -eq 0 ] && printf '%s=\n' "$key" >>"$tmp_file"
        done
    else
        # Шаблона нет — создаём с нуля из .env, ПЕРЕНОСЯ ВСЕ комментарии и
        # порядок ключей; значения обнуляются кроме безопасных ключей.
        generate_anonymized_from_env "$ENV_FILE" >>"$tmp_file"
    fi

    mv "$tmp_file" "$EXAMPLE_FILE"
    trap - EXIT
    if [ "$EXAMPLE_EXISTS" -eq 1 ]; then
        ok "$EXAMPLE_FILE перезаписан: комментарии сохранены, значения обнулены кроме безопасных ключей"
    else
        ok "$EXAMPLE_FILE создан из $ENV_FILE: комментарии перенесены, значения обнулены кроме безопасных ключей"
    fi

    # После записи проверка повторяется: шаблон обязан оставаться обезличенным.
    mapfile -t EXAMPLE_KEYS < <(file_keys "$EXAMPLE_FILE")
    for key in "${PRIVATE_KEYS[@]}"; do
        value="$(file_value "$EXAMPLE_FILE" "$key" || true)"
        [ -z "$value" ] && continue
        fail "$key: в $EXAMPLE_FILE осталось значение — обезличивание не выполнено"
    done
fi

# ==============================================================================
# 4. ОБЕСПЕЧЕНИЕ КОНФИГУРАЦИИ В БАНДЛЕ for_docker/ (--write)
# ==============================================================================
if [ "$MODE" = "write" ]; then
    note "4. Обеспечение конфигурации в $DOCKER_DIR/"

    if [ ! -d "$DOCKER_DIR" ]; then
        die "каталог $DOCKER_DIR не найден (создайте его или укажите другой путь через DOCKER_DIR)"
    fi

    if [ ! -w "$DOCKER_DIR" ]; then
        die "нет прав на запись в $DOCKER_DIR"
    fi

    # ---------------------------------------------------------------
    # 4a. for_docker/.env.example — обезличенный шаблон С комментариями
    # ---------------------------------------------------------------
    if [ -f "$DOCKER_EXAMPLE_FILE" ]; then
        ok "$DOCKER_EXAMPLE_FILE уже существует — пропускаем"
    else
        note "создаём $DOCKER_EXAMPLE_FILE..."
        tmp_docker_example="$(mktemp "${TMPDIR:-/tmp}/env_sync_docker_example.XXXXXX")"
        trap 'rm -f "$tmp_docker_example"' EXIT

        # Переносим ВСЕ комментарии и порядок ключей из .env, значения
        # обнуляются кроме безопасных ключей.
        generate_anonymized_from_env "$ENV_FILE" >>"$tmp_docker_example"

        mv "$tmp_docker_example" "$DOCKER_EXAMPLE_FILE"
        trap - EXIT
        ok "$DOCKER_EXAMPLE_FILE создан: комментарии перенесены, значения обнулены кроме безопасных ключей"
    fi

    # ---------------------------------------------------------------
    # 4b. for_docker/.env — реальное окружение контейнера
    # ---------------------------------------------------------------
    if [ -f "$DOCKER_ENV_FILE" ]; then
        ok "$DOCKER_ENV_FILE уже существует — пропускаем"
    else
        note "создаём $DOCKER_ENV_FILE..."

        if [ -r "$ENV_FILE" ]; then
            # Копируем реальные значения из проекта — контейнер сразу готов к запуску.
            cp "$ENV_FILE" "$DOCKER_ENV_FILE"
            ok "$DOCKER_ENV_FILE создан копированием $ENV_FILE (реальные значения)"
        else
            # Проектный .env недоступен для чтения — создаём из шаблона (значения
            # пустые, комментарии сохранены), пользователь заполнит реальные значения.
            warn "$ENV_FILE недоступен для чтения — создаём $DOCKER_ENV_FILE из шаблона (значения пустые)"
            generate_anonymized_from_env "$ENV_FILE" >"$DOCKER_ENV_FILE" 2>/dev/null || {
                # Если .env вообще не читается — создаём из ключей с пустыми значениями.
                tmp_docker_env="$(mktemp "${TMPDIR:-/tmp}/env_sync_docker_env.XXXXXX")"
                trap 'rm -f "$tmp_docker_env"' EXIT
                for key in "${ENV_KEYS[@]}"; do
                    printf '%s=\n' "$key" >>"$tmp_docker_env"
                done
                mv "$tmp_docker_env" "$DOCKER_ENV_FILE"
                trap - EXIT
            }
            warn "заполните реальные значения в $DOCKER_ENV_FILE перед запуском контейнера"
        fi
    fi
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
