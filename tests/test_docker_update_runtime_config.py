# tests/test_docker_update_runtime_config.py
dv_file_version = '261225.01'
"""Тесты docker_update.sh: runtime-users.yaml не перезаписывается релизом.

Регрессия инцидента: админ-панель сохраняет ограничения в
docker/config/users.yaml на проде, а следующий релиз не должен
затирать его шаблоном из for_docker/config/users.yaml.
"""

import os
import stat
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "docker_update.sh"


def _make_source(tmp_path: Path) -> tuple[Path, Path]:
    """Минимальный SRC_DIR с бандлом for_docker и заглушкой pipenv."""
    src = tmp_path / "src"
    bundle = src / "for_docker"
    (bundle / "dockerfiles").mkdir(parents=True)
    (bundle / "config").mkdir(parents=True)
    (src / "app").mkdir(parents=True)
    (src / "migrations").mkdir(parents=True)

    (bundle / "compose.yaml").write_text("services: {}\n", encoding="utf-8")
    (bundle / ".dockerignore").write_text("", encoding="utf-8")
    (bundle / ".env").write_text("EXAMPLE=1\n", encoding="utf-8")
    for name in ("app.dockerfile", "redis.dockerfile", "redis.conf"):
        (bundle / "dockerfiles" / name).write_text("", encoding="utf-8")
    (bundle / "config" / "users.yaml").write_text(
        "users: [template]\n", encoding="utf-8",
    )
    (bundle / "config" / "restrictions.yaml").write_text(
        "fields: [old]\n", encoding="utf-8",
    )
    (src / "app" / "main.py").write_text("", encoding="utf-8")
    (src / "README.md").write_text("# test\n", encoding="utf-8")

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    pipenv = bin_dir / "pipenv"
    pipenv.write_text(
        "#!/bin/bash\n"
        "if [ \"$1\" = \"requirements\" ]; then exit 0; fi\n"
        "exit 1\n",
        encoding="utf-8",
    )
    pipenv.chmod(pipenv.stat().st_mode | stat.S_IEXEC)

    return src, bin_dir


def _run_script(src: Path, dest: Path, bin_dir: Path) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    env["SRC_DIR"] = str(src)
    env["DEST_DIR"] = str(dest)
    env["PATH"] = f"{bin_dir}:{env.get('PATH', '')}"
    return subprocess.run(
        ["bash", str(SCRIPT)],
        cwd=str(ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


def test_existing_runtime_users_yaml_is_preserved(tmp_path: Path) -> None:
    """Существующий docker/config/users.yaml не перезаписывается бандлом."""
    src, bin_dir = _make_source(tmp_path)
    dest = tmp_path / "dest"

    first = _run_script(src, dest, bin_dir)
    assert first.returncode == 0, first.stderr
    deploy_dir = dest / "docker"
    users = deploy_dir / "config" / "users.yaml"
    assert users.read_text(encoding="utf-8") == "users: [template]\n"

    # Сымитировали runtime-сохранение ограничений админ-панелью на проде.
    runtime_content = "users:\n- id: '8925565111'\n  meta:\n    restrictions: {}\n"
    users.write_text(runtime_content, encoding="utf-8")

    # В бандле обновили шаблон users.yaml и restrictions.yaml.
    bundle = src / "for_docker"
    (bundle / "config" / "users.yaml").write_text(
        "users: [new-template]\n", encoding="utf-8",
    )
    (bundle / "config" / "restrictions.yaml").write_text(
        "fields: [newest]\n", encoding="utf-8",
    )

    second = _run_script(src, dest, bin_dir)
    assert second.returncode == 0, second.stderr
    assert users.read_text(encoding="utf-8") == runtime_content
    # Остальные конфиги бандла по-прежнему обновляются.
    assert (deploy_dir / "config" / "restrictions.yaml").read_text(
        encoding="utf-8",
    ) == "fields: [newest]\n"
    assert "ВАЖНО" in second.stderr
