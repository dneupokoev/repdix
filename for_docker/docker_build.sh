#!/bin/bash
# for_docker/docker_build.sh
#
# В развёрнутой папке docker/ (копия бандла for_docker/ от docker_update.sh)
# путь к compose.yaml резолвится относительно самого скрипта.
#
# DOCKER_BUILDKIT=0 — чтобы pip install мог достучаться до github.com
# (BuildKit игнорирует network: host в build).
# -f "$(dirname "$0")/compose.yaml" — запуск из любой директории,
# путь к compose.yaml резолвится относительно самого скрипта.
set -euo pipefail

# DOCKER_BUILDKIT=0 обязателен: BuildKit игнорирует `network: host` в build,
# и `pip install` не достучится до github.com (см. шапку скрипта и compose.yaml).
DOCKER_BUILDKIT=0 docker compose -f "$(dirname "$0")/compose.yaml" up -d --build