#!/usr/bin/env python3
"""Install the media collection skill and its bundled download service."""

import argparse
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
                     "references/direct.md", "README.md"):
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
    if env.exists() or standalone.exists():
        for path in (env, standalone):
            if not path.exists():
                shutil.copy2(service / (path.name + ".example"), path)
                print(f"Created {path.name}; align its database password with your existing configuration.")
        return

    db_password = secrets.token_hex(24)
    for path in (env, standalone):
        contents = (service / (path.name + ".example")).read_text(encoding="utf-8")
        contents = contents.replace("change-me", db_password)
        contents = contents.replace("replace-with-a-long-random-key", secrets.token_hex(32))
        contents = contents.replace("replace-with-another-long-random-key", secrets.token_hex(32))
        with path.open("x", encoding="utf-8") as file:
            file.write(contents)
        if os.name != "nt":
            path.chmod(0o600)


def setup_python(service):
    environment = service / ".venv"
    python = environment / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    if not python.is_file():
        venv.EnvBuilder(with_pip=True).create(environment)
    subprocess.run([str(python), "-m", "pip", "install", "-r", "requirements.lock.txt"], cwd=service, check=True)
    subprocess.run([str(python), "-m", "playwright", "install", "chromium"], cwd=service, check=True)
    subprocess.run([str(python), "download_only.py", "--help"], cwd=service, check=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    codex_root = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    parser.add_argument("--skills-dir", type=Path, default=codex_root / "skills")
    parser.add_argument("--setup", action="store_true", help="also install Python dependencies and Chromium")
    parser.add_argument("--service-dir", type=Path, help="prefer an existing configured download-service")
    args = parser.parse_args()
    if sys.version_info < (3, 11):
        parser.error("Python 3.11 or newer is required; Python 3.11 is recommended.")
    if args.service_dir:
        existing = args.service_dir.expanduser().resolve()
        if not all((existing / path).is_file() for path in ("download_only.py", "batch/local.py", "config.yaml")):
            parser.error("--service-dir must point to a download-service directory")

    destination = (args.skills_dir.expanduser() / NAME).resolve()
    if destination == ROOT:
        parser.error("Choose a skills directory outside the release checkout.")
    destination.mkdir(parents=True, exist_ok=True)
    service = copy_release_files(destination)
    create_environment_files(service)
    if args.service_dir:
        (destination / "service-path.txt").write_text(str(existing) + "\n", encoding="utf-8")
    if args.setup:
        setup_python(service)

    print(f"Skill installed: {destination}")
    print(f"Bundled download service: {service}")
    print("Fill MELTWATER_USERNAME, MELTWATER_PASSWORD, MELTWATER_ACCOUNT_ID and MELTWATER_SEARCH_ID in download-service/.env.")
    print("Reopen Codex or start a new conversation and use $media-data-collector.")


if __name__ == "__main__":
    main()
