#!/usr/bin/env python3
"""Install the media collection skill and its bundled download service."""

import argparse
import hashlib
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import sys
import venv


ROOT = Path(__file__).resolve().parent
NAME = "media-data-collector"
SERVICE_FILES = (
    "main.py", "api.py", "download_only.py", "worker.py", "config.yaml",
    "environment.yml", "requirements.txt", "requirements.lock.txt",
    "requirements-dev.txt", "alembic.ini", "docker-compose.yml",
    ".env.example", ".env.standalone.example", "scripts/init_standalone_db.py",
)
SERVICE_PACKAGES = (
    "app", "batch", "db", "scraper", "services", "storage", "transfer",
    "utils", "alembic", "tests",
)


def copy_release_files(destination):
    for relative in ("SKILL.md", "agents/openai.yaml", "references/batch.md",
                     "references/direct.md", "README.md", "run.py",
                     "examples/events.csv", "examples/make_events.py"):
        target = destination / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / relative, target)

    source = ROOT / "download-service"
    service = destination / "download-service"
    for relative in SERVICE_FILES:
        target = service / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        # A previous installation may contain local configuration changes.
        if relative == "config.yaml" and target.exists():
            continue
        shutil.copy2(source / relative, target)
    for package in SERVICE_PACKAGES:
        for file in (source / package).rglob("*"):
            if file.is_file() and file.suffix in {".py", ".mako"}:
                target = service / file.relative_to(source)
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(file, target)
    return service


def create_environment_files(service):
    env = service / ".env"
    standalone = service / ".env.standalone"
    partial = env.exists() != standalone.exists()
    db_password = secrets.token_hex(24)
    for path in (env, standalone):
        if path.exists():
            continue
        contents = (service / (path.name + ".example")).read_text(encoding="utf-8")
        contents = contents.replace("change-me", db_password)
        contents = contents.replace("replace-with-a-long-random-key", secrets.token_hex(32))
        contents = contents.replace("replace-with-another-long-random-key", secrets.token_hex(32))
        with open(path, "x", encoding="utf-8", opener=lambda name, flags: os.open(name, flags, 0o600)) as file:
            file.write(contents)
        if partial:
            print(f"Created {path.name}; align its database password with the existing file before batch use.")


def choose_environment(service, override=None, *, windows=None, home=None):
    """Keep deep Windows installs below legacy path limits, including ensurepip."""
    windows = os.name == "nt" if windows is None else windows
    environment = service / ".venv"
    if override:
        environment = override.expanduser().resolve()
    elif windows and len(str(environment)) > 95:
        key = hashlib.sha256(str(service).encode()).hexdigest()[:12]
        environment = (home or Path.home()) / ".mdc" / key
    if windows and len(str(environment)) > 95:
        raise ValueError("虚拟环境路径过长，请用 --venv-dir 指定较短的独立空目录")
    return environment


def prepare_python(environment):
    python = environment / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    marker = environment / ".mdc-venv"
    if not (environment / "pyvenv.cfg").is_file() and not marker.exists():
        if environment.exists() and any(environment.iterdir()):
            raise ValueError("虚拟环境目录非空且不是 venv，请另选 --venv-dir")
        environment.mkdir(parents=True, exist_ok=True)
        marker.touch()

    def works(*args):
        try:
            return subprocess.run([str(python), "-I", *args], stdout=subprocess.DEVNULL,
                                  stderr=subprocess.DEVNULL).returncode == 0
        except OSError:
            return False

    probe = ("-c", "import sys; assert sys.prefix != sys.base_prefix and sys.version_info >= (3,11)")
    if not python.is_file() or not works(*probe):
        venv.EnvBuilder(with_pip=False, clear=False).create(environment)
        if not works(*probe):
            raise ValueError("无法启动虚拟环境，请用 --venv-dir 指定新的空目录")
    if not works("-m", "pip", "--version"):
        subprocess.run([str(python), "-I", "-m", "ensurepip", "--upgrade", "--default-pip"], check=True)
    return python


def setup_python(service, override=None):
    python = prepare_python(choose_environment(service, override))
    for args in (["-m", "pip", "install", "-r", "requirements.lock.txt"],
                 ["-m", "pip", "check"], ["-m", "playwright", "install", "chromium"],
                 ["download_only.py", "--help"], ["-m", "batch.local", "run", "--help"]):
        subprocess.run([str(python), "-X", "utf8", *args], cwd=service, check=True)
    (service.parent / "python-path.txt").write_text(str(python) + "\n", encoding="utf-8")
    print(f"Python: {python}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    codex_root = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    parser.add_argument("--skills-dir", type=Path, default=codex_root / "skills")
    parser.add_argument("--venv-dir", type=Path, help="dedicated virtual environment for --setup")
    parser.add_argument("--setup", action="store_true", help="also install Python dependencies and Chromium")
    parser.add_argument("--service-dir", type=Path, help="prefer an existing configured download-service")
    args = parser.parse_args()
    if args.venv_dir and not args.setup:
        parser.error("--venv-dir requires --setup")
    if sys.version_info < (3, 11):
        parser.error("Python 3.11 or newer is required; Python 3.11 is recommended.")
    if args.service_dir:
        existing = args.service_dir.expanduser().resolve()
        if not all((existing / path).is_file() for path in ("download_only.py", "batch/local.py", "scraper/api_client.py", "config.yaml")):
            parser.error("--service-dir must point to a download-service directory")

    destination = (args.skills_dir.expanduser() / NAME).resolve()
    if destination == ROOT or ROOT in destination.parents:
        parser.error("Choose a skills directory outside the release checkout.")
    if os.name == "nt" and len(str(destination)) > 175:
        parser.error("Skill 路径过长，请用 --skills-dir 或 CODEX_HOME 选择更短路径")
    destination.mkdir(parents=True, exist_ok=True)
    service = copy_release_files(destination)
    create_environment_files(service)
    if args.service_dir:
        (destination / "service-path.txt").write_text(str(existing) + "\n", encoding="utf-8")
    if args.setup:
        try:
            setup_python(service, args.venv_dir)
        except (ValueError, OSError, subprocess.CalledProcessError) as exc:
            parser.error(f"环境准备失败 ({exc})。修复错误后重跑 --setup，路径过长可加 --venv-dir 指定短路径。")

    print(f"Skill installed: {destination}")
    print(f"Bundled download service: {service}")
    print("Fill MELTWATER_USERNAME, MELTWATER_PASSWORD, MELTWATER_ACCOUNT_ID and MELTWATER_SEARCH_ID in download-service/.env.")
    print("Reopen Codex or start a new conversation and use $media-data-collector.")


if __name__ == "__main__":
    main()
