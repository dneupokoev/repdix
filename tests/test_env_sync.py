# tests/test_env_sync.py
dv_file_version = '261226.01'
"""Тесты env_sync.sh: сверка ключей, поиск утечек и синхронизация for_docker/."""

import os
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "env_sync.sh"

BASE_ENV = (
    "# Заголовок конфигурации\n"
    "ADAPTER=telegram\n"
    "TELEGRAM_TOKEN=secret-telegram-value-123\n"
    "DB_MAIN_HOST=db.internal.example\n"
    "DB_MAIN_PASSWORD=secret-main-value-456\n"
    "LLM_TOOL_URL=https://opencode.ai/inference/openai/v1\n"
    "SQL_QUERY_TIMEOUT=15\n"
)

BASE_EXAMPLE = (
    "# Заголовок конфигурации\n"
    "ADAPTER=\n"
    "TELEGRAM_TOKEN=\n"
    "DB_MAIN_HOST=\n"
    "DB_MAIN_PASSWORD=\n"
    "LLM_TOOL_URL=\n"
    "SQL_QUERY_TIMEOUT=\n"
)


def _make_project(
    tmp_path: Path,
    *,
    env_text: str = BASE_ENV,
    example_text: str = BASE_EXAMPLE,
    docker_example_text: str | None = None,
    docker_env_text: str | None = None,
    readme_text: str = "# Тестовый проект\n",
) -> tuple[Path, Path]:
    """Создаёт изолированный проект с .env, шаблонами и бандлом for_docker/."""
    project = tmp_path / "project"
    docker_dir = project / "for_docker"
    docker_dir.mkdir(parents=True)
    (project / ".env").write_text(env_text, encoding="utf-8")
    (project / ".env.example").write_text(example_text, encoding="utf-8")
    (project / "README.md").write_text(readme_text, encoding="utf-8")
    if docker_example_text is not None:
        (docker_dir / ".env.example").write_text(
            docker_example_text, encoding="utf-8",
        )
    if docker_env_text is not None:
        (docker_dir / ".env").write_text(docker_env_text, encoding="utf-8")
    return project, docker_dir


def _run_script(
    project: Path,
    docker_dir: Path,
    *args: str,
) -> subprocess.CompletedProcess[str]:
    """Запускает env_sync.sh на изолированном проекте."""
    env = dict(os.environ)
    env["PROJECT_DIR"] = str(project)
    env["DOCKER_DIR"] = str(docker_dir)
    return subprocess.run(
        ["bash", str(SCRIPT), *args],
        cwd=str(ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


def test_check_mode_reports_leak_without_exposing_value(tmp_path: Path) -> None:
    """Режим проверки находит утечку пароля и не печатает его значение."""
    secret = "secret-main-value-456"
    project, docker_dir = _make_project(
        tmp_path,
        docker_example_text=BASE_EXAMPLE,
        readme_text=f"Утечка: {secret}\n",
    )
    example_before = (project / ".env.example").read_text(encoding="utf-8")

    result = _run_script(project, docker_dir)

    assert result.returncode == 1
    assert "DB_MAIN_PASSWORD" in result.stdout
    assert secret not in result.stdout
    assert secret not in result.stderr
    assert (project / ".env.example").read_text(encoding="utf-8") == example_before


def test_check_mode_detects_leak_in_for_docker_bundle(tmp_path: Path) -> None:
    """Режим проверки сканирует файлы бандла for_docker/ (кроме .env)."""
    secret = "secret-telegram-value-123"
    project, docker_dir = _make_project(
        tmp_path,
        docker_example_text=BASE_EXAMPLE,
    )
    (docker_dir / "compose.yaml").write_text(
        f"services:\n  app:\n    environment:\n      TOKEN: {secret}\n",
        encoding="utf-8",
    )

    result = _run_script(project, docker_dir)

    assert result.returncode == 1
    assert "TELEGRAM_TOKEN" in result.stdout
    assert str(docker_dir) in result.stdout
    assert secret not in result.stdout
    assert secret not in result.stderr


def test_check_mode_fails_when_example_misses_key(tmp_path: Path) -> None:
    """Неполный .env.example — ошибка в режиме проверки."""
    incomplete = "\n".join(
        line for line in BASE_EXAMPLE.splitlines() if not line.startswith("ADAPTER=")
    ) + "\n"
    project, docker_dir = _make_project(
        tmp_path,
        example_text=incomplete,
        docker_example_text=incomplete,
    )

    result = _run_script(project, docker_dir)

    assert result.returncode == 1
    assert "ADAPTER" in result.stdout


def test_write_regenerates_templates_and_creates_docker_env(
    tmp_path: Path,
) -> None:
    """--write обезличивает шаблон, синхронизирует его и создаёт for_docker/.env."""
    env_with_extra = BASE_ENV + "SQL_MAX_JOINS=7\n"
    project, docker_dir = _make_project(
        tmp_path,
        env_text=env_with_extra,
        example_text=BASE_EXAMPLE,
        docker_example_text="# устаревший шаблон\nADAPTER=\n",
    )

    result = _run_script(project, docker_dir, "--write")

    assert result.returncode == 0, result.stdout + result.stderr
    example_text = (project / ".env.example").read_text(encoding="utf-8")
    assert "# Заголовок конфигурации" in example_text
    assert "ADAPTER=telegram" in example_text
    assert "SQL_QUERY_TIMEOUT=15" in example_text
    assert "SQL_MAX_JOINS=7" in example_text
    assert "TELEGRAM_TOKEN=\n" in example_text
    assert "DB_MAIN_HOST=\n" in example_text
    assert "DB_MAIN_PASSWORD=\n" in example_text
    assert "LLM_TOOL_URL=\n" in example_text
    assert "secret-main-value-456" not in example_text
    assert (docker_dir / ".env.example").read_text(
        encoding="utf-8",
    ) == example_text
    assert (docker_dir / ".env").read_text(encoding="utf-8") == env_with_extra


def test_write_preserves_existing_docker_env_and_syncs_example(
    tmp_path: Path,
) -> None:
    """--write не перезаписывает существующий for_docker/.env (прод-значения)."""
    prod_env = "ADAPTER=telegram\nTELEGRAM_TOKEN=prod-token\n"
    project, docker_dir = _make_project(
        tmp_path,
        docker_example_text=BASE_EXAMPLE,
        docker_env_text=prod_env,
    )
    (docker_dir / ".env.example").write_text("# старый\nADAPTER=\n", encoding="utf-8")

    result = _run_script(project, docker_dir, "--write")

    assert result.returncode == 0, result.stdout + result.stderr
    assert (docker_dir / ".env").read_text(encoding="utf-8") == prod_env
    assert (docker_dir / ".env.example").read_text(
        encoding="utf-8",
    ) == (project / ".env.example").read_text(encoding="utf-8")
