"""Launch the bundled service from a project directory, without changing it."""
import argparse
import os
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parent
COMMANDS = {"auth": "account.py", "direct": "download_only.py", "batch": "batch/local.py", "queue": "batch/cli.py"}


def main(argv=None):
    parser = argparse.ArgumentParser(description="从调用项目启动融文采集")
    parser.add_argument("--project-dir", type=Path, default=Path.cwd())
    parser.add_argument("--bundled", action="store_true", help="本次只用内置服务，忽略外部服务指针")
    parser.add_argument("--auth-mode", choices=["browser", "env"],
                        help="本机默认使用内置服务的浏览器登录，env 用于兼容原服务和旧断点")
    parser.add_argument("command", choices=COMMANDS)
    parser.add_argument("arguments", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    project = args.project_dir.expanduser().resolve()
    if not project.is_dir():
        parser.error("请指定已存在的项目目录")
    pointer = ROOT / "service-path.txt"
    mode = args.auth_mode or ("env" if args.command == "queue" else "browser")
    if (args.command == "queue" and mode != "env") or (args.command == "auth" and mode != "browser"):
        parser.error("auth 仅管理本机浏览器会话，queue 仅使用服务器配置")
    external = mode == "env" and not args.bundled and pointer.is_file()
    if external and not pointer.read_text(encoding="utf-8-sig").strip():
        parser.error("外部服务路径为空")
    service = (Path(pointer.read_text(encoding="utf-8-sig").strip()).expanduser()
               if external else ROOT / "download-service")
    script = service / COMMANDS[args.command]
    if not script.is_file():
        parser.error("服务路径无效，请检查 service-path.txt 或重新安装")
    local = service / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    runtime = ROOT / "python-path.txt"
    if runtime.is_file() and not (external and local.is_file()):
        python = Path(runtime.read_text(encoding="utf-8-sig").strip())
    else:
        python = local if local.is_file() else Path(sys.executable)
    if not python.is_file():
        parser.error("解释器不存在，请重新执行 install.py --setup")
    env = dict(os.environ, MDC_AUTH_MODE=mode)
    if mode == "browser":
        for key in ("MELTWATER_USERNAME", "MELTWATER_PASSWORD", "MELTWATER_ACCOUNT_ID",
                    "MELTWATER_SEARCH_ID", "MDC_PROFILE"):
            env[key] = ""
    return subprocess.run([str(python), "-X", "utf8", str(script.resolve()), *args.arguments],
                          cwd=project, env=env).returncode


if __name__ == "__main__":
    sys.exit(main())
