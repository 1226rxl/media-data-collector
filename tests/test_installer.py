"""Offline tests of distribution contents. Never run pip, Docker or a browser."""
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import install
import run


def test_windows_length_and_override():
    root = Path("a" * 112)
    a = install.choose_environment(root, windows=True, home=Path("home"))
    b = install.choose_environment(root / "other", windows=True, home=Path("home"))
    assert a.parent == Path("home/.mdc") and a != b
    assert install.choose_environment(Path("short"), windows=True) == Path("short/.venv")
    with pytest.raises(ValueError, match="venv-dir"):
        install.choose_environment(root, root, windows=True)


def test_non_environment_preserved(tmp_path):
    user_file = tmp_path / "keep.txt"
    user_file.write_text("synthetic")
    with pytest.raises(ValueError, match="venv-dir"):
        install.prepare_python(tmp_path)
    assert user_file.read_text() == "synthetic"


def test_install_retry_and_custom_runtime(tmp_path, monkeypatch):
    service = tmp_path / "skill" / "download-service"
    service.mkdir(parents=True)
    venv = tmp_path / "runtime"
    venv.mkdir()
    (venv / "pyvenv.cfg").touch()
    python = venv / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    python.parent.mkdir()
    python.touch()
    commands = []
    def simulate(cmd, **kwargs):
        commands.append(cmd)
        if "--version" in cmd:
            return SimpleNamespace(returncode=1)
        return SimpleNamespace(returncode=0)
    monkeypatch.setattr(install.subprocess, "run", simulate)
    monkeypatch.setattr(install, "choose_environment", lambda service, override: override)
    monkeypatch.setattr(install.venv, "EnvBuilder", Mock(side_effect=AssertionError))
    install.setup_python(service, venv)
    assert sum("ensurepip" in cmd for cmd in commands) == 1
    assert any("requirements.lock.txt" in cmd for cmd in commands)
    assert any("check" in cmd for cmd in commands)
    assert (service.parent / "python-path.txt").read_text(encoding="utf-8").strip() == str(python)


def test_interrupted_environment_rebuilt_without_deleting_files(tmp_path, monkeypatch):
    env = tmp_path / "broken"
    env.mkdir()
    (env / "pyvenv.cfg").touch()
    mark = env / "keep"
    mark.touch()
    builder = Mock()
    monkeypatch.setattr(install.venv, "EnvBuilder", builder)
    monkeypatch.setattr(install.subprocess, "run", Mock(return_value=SimpleNamespace(returncode=0)))
    install.prepare_python(env)
    builder.assert_called_once_with(with_pip=False, clear=False)
    builder.return_value.create.assert_called_once_with(env)
    assert mark.exists()


def test_fresh_and_repeat_install(tmp_path, monkeypatch):
    home = tmp_path / "新用户 home"
    monkeypatch.setenv("CODEX_HOME", str(home))
    monkeypatch.setattr(sys, "argv", ["install.py"])
    install.main()
    root = home / "skills" / install.NAME
    service = root / "download-service"
    assert not (root / "service-path.txt").exists()
    assert (root / "run.py").is_file()
    assert (root / "examples/events.csv").is_file()
    assert (service / "batch/local.py").is_file()
    from dotenv import dotenv_values
    from urllib.parse import urlparse
    a = dotenv_values(service / ".env")
    b = dotenv_values(service / ".env.standalone")
    assert a["POSTGRES_PASSWORD"] == urlparse(b["DATABASE_URL"]).password
    assert a["POSTGRES_PASSWORD"] != "change-me"
    assert a["DOWNLOAD_API_KEY"] != b["STANDALONE_API_KEY"]
    assert all(not a["MELTWATER_" + key] for key in ("USERNAME", "PASSWORD", "ACCOUNT_ID", "SEARCH_ID"))
    for name in [".env", ".env.standalone", "config.yaml", "data/keep.txt"]:
        path = service / name
        path.parent.mkdir(exist_ok=True)
        path.write_text("synthetic", encoding="utf-8")
    install.main()
    for name in [".env", ".env.standalone", "config.yaml", "data/keep.txt"]:
        assert (service / name).read_text(encoding="utf-8") == "synthetic"


def test_launcher_preserves_project_and_arguments(tmp_path, monkeypatch):
    project = tmp_path / "项目 甲"
    project.mkdir()
    monkeypatch.setattr(run, "ROOT", tmp_path)
    service = install.copy_release_files(tmp_path)
    runtime = tmp_path / "fake python"
    runtime.touch()
    (tmp_path / "python-path.txt").write_text(str(runtime), encoding="utf-8")
    launch = Mock(return_value=SimpleNamespace(returncode=5))
    monkeypatch.setattr(subprocess, "run", launch)
    args = ["run", "--excel", "输入 文件.xlsx", "--out", "我的 输出"]
    assert run.main(["--project-dir", str(project), "batch", *args]) == 5
    launch.assert_called_once_with([str(runtime), "-X", "utf8", str(service / "batch/local.py"), *args],
                                   cwd=project, env=launch.call_args.kwargs["env"])
    assert launch.call_args.kwargs["env"]["MDC_AUTH_MODE"] == "browser"
    assert not launch.call_args.kwargs["env"]["MELTWATER_PASSWORD"]
    (tmp_path / "service-path.txt").write_text(str(tmp_path / "missing"), encoding="utf-8")
    assert run.main(["--bundled", "direct", "--help"]) == 5
    with pytest.raises(SystemExit):
        run.main(["--auth-mode", "env", "direct", "--help"])
