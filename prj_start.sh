#!/bin/bash
# prj_start.sh — запуск repdix из корня проекта.
#
# Запускать именно как модуль (`python -m app.main`): при запуске файла
# скриптом sys.path[0] становится каталог app/, и импорты app.core.* падают.
# Рабочий каталог — корень проекта: app/main.py загружает .env из CWD.
set -euo pipefail

PROJECT_PATH="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$PROJECT_PATH"

VENV_BIN="$PROJECT_PATH/.venv/bin"
if [ ! -x "$VENV_BIN/python" ]; then
    echo "ОШИБКА: виртуальное окружение не найдено: $VENV_BIN" >&2
    echo "Выполните: pipenv install --dev" >&2
    exit 1
fi

# pipenv сам подставляет свой venv в PATH; добавляем его явно для единообразия.
export PATH="$VENV_BIN:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"

# exec — чтобы сигналы (SIGINT/SIGTERM) доставались напрямую процессу Python
# и graceful shutdown в app/main.py отрабатывал корректно.
exec pipenv run python -m app.main "$@"
