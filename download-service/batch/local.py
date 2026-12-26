"""本机独立下载。按需启动库、API 和 Worker，交付到项目的 outputs 目录。

用法:
  python -m batch.local run --excel 表.xlsx
  python -m batch.local run --name 事件 --keyword "词" --from 2024-03-06 --to 2024-03-12
"""
from __future__ import annotations

import argparse
import os
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import urlparse

import httpx
from dotenv import dotenv_values, load_dotenv

_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT))

load_dotenv(_ROOT / ".env")
load_dotenv(_ROOT / ".env.standalone", override=True)

from batch import cli as batch_cli
from utils.paths import output_root
from scraper.session_store import browser_mode


def _standalone_env() -> dict[str, str]:
    env = os.environ.copy()
    for path in (_ROOT / ".env", _ROOT / ".env.standalone"):
        if not path.is_file():
            continue
        for key, value in dotenv_values(path).items():
            if key and value is not None:
                env[key] = value
    url = env.get("STANDALONE_DATABASE_URL") or env.get("DATABASE_URL") or ""
    if "download_db" in url and "standalone" not in url:
        url = url.replace("download_db", "download_standalone_db")
    if not url:
        raise RuntimeError("请在 .env.standalone 中配置 STANDALONE_DATABASE_URL")
    env["DATABASE_URL"] = url
    env["STANDALONE_DATABASE_URL"] = url
    env["STANDALONE_MODE"] = "1"
    env["REDIS_KEY_PREFIX"] = "standalone"
    api_base = env.get("STANDALONE_API_BASE") or "http://127.0.0.1:18001"
    parsed = urlparse(api_base)
    if parsed.scheme != "http" or parsed.hostname not in {"localhost", "127.0.0.1"} or not parsed.port:
        raise RuntimeError("本机批量模式需要明确的本地 HTTP 端口，远程服务请使用 batch.cli")
    if parsed.username or parsed.password or parsed.query or parsed.fragment or parsed.path not in {"", "/"}:
        raise RuntimeError("STANDALONE_API_BASE 仅填写本机 HTTP 地址与端口")
    env["API_PORT"] = str(parsed.port)
    env["STANDALONE_API_BASE"] = api_base
    env["PYTHONUTF8"] = "1"
    if not (env.get("STANDALONE_API_KEY") or env.get("DOWNLOAD_API_KEY")):
        raise RuntimeError("请配置 STANDALONE_API_KEY 或 DOWNLOAD_API_KEY")
    if browser_mode():
        env.update(MDC_AUTH_MODE="browser", MELTWATER_USERNAME="", MELTWATER_PASSWORD="",
                   MELTWATER_SEARCH_ID="", MELTWATER_ACCOUNT_ID="", MDC_PROFILE="")
        return env
    if not (env.get("MELTWATER_USERNAME") and env.get("MELTWATER_PASSWORD")):
        raise RuntimeError("请配置 MELTWATER_USERNAME / MELTWATER_PASSWORD")
    if not env.get("MELTWATER_ACCOUNT_ID", "").strip() or not env.get("MELTWATER_SEARCH_ID", "").strip():
        raise RuntimeError("请在 .env 中配置 MELTWATER_ACCOUNT_ID / MELTWATER_SEARCH_ID")
    return env


def _port_open(host: str, port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.5)
        return sock.connect_ex((host, port)) == 0


def _ensure_docker(env: dict[str, str]) -> None:
    pg_port = int(env.get("POSTGRES_PORT") or "5434")
    redis_port = int(env.get("REDIS_PORT") or "6380")
    if _port_open("127.0.0.1", pg_port) and _port_open("127.0.0.1", redis_port):
        print("Docker 数据库与 Redis 已在运行")
        return
    print("启动 docker compose ...")
    result = subprocess.run(
        ["docker", "compose", "up", "-d"],
        cwd=str(_ROOT),
        env=env,
    )
    if result.returncode != 0:
        raise RuntimeError("docker compose up 失败，请确认已安装 Docker 且能访问镜像")
    deadline = time.time() + 90
    while time.time() < deadline:
        if _port_open("127.0.0.1", pg_port) and _port_open("127.0.0.1", redis_port):
            print("Docker 已就绪")
            return
        time.sleep(1)
    raise RuntimeError("等待 PostgreSQL / Redis 超时")


def _ensure_db(env: dict[str, str]) -> None:
    print("检查独立库 ...")
    result = subprocess.run(
        [sys.executable, str(_ROOT / "scripts" / "init_standalone_db.py")],
        cwd=str(_ROOT),
        env=env,
    )
    if result.returncode != 0:
        raise RuntimeError("初始化独立库失败")


def _api_healthy(base: str) -> bool:
    try:
        response = httpx.get(f"{base.rstrip('/')}/health", timeout=2.0)
        return response.status_code == 200 and "standalone" in response.text
    except Exception:
        return False


def _start_process(label: str, args: list[str], env: dict[str, str], log_path: Path) -> subprocess.Popen:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    handle = log_path.open("w", encoding="utf-8")
    creationflags = 0
    if sys.platform == "win32":
        creationflags = subprocess.CREATE_NEW_PROCESS_GROUP  # type: ignore[attr-defined]
    proc = subprocess.Popen(
        args,
        cwd=str(_ROOT),
        env=env,
        stdout=handle,
        stderr=subprocess.STDOUT,
        creationflags=creationflags,
    )
    proc._log_handle = handle  # type: ignore[attr-defined]
    print(f"已启动 {label} pid={proc.pid} 日志 {log_path}")
    return proc


def _stop_process(proc: subprocess.Popen | None, label: str) -> None:
    if proc is None or proc.poll() is not None:
        return
    print(f"结束 {label} pid={proc.pid}")
    try:
        if sys.platform == "win32":
            proc.send_signal(signal.CTRL_BREAK_EVENT)
            time.sleep(1)
        proc.terminate()
        proc.wait(timeout=15)
    except Exception:
        proc.kill()
    handle = getattr(proc, "_log_handle", None)
    if handle:
        handle.close()


def _wait_api(base: str, timeout: int = 60) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if _api_healthy(base):
            print(f"独立 API 就绪 {base}")
            return
        time.sleep(1)
    raise RuntimeError(f"等待独立 API 超时: {base}")


def _submission_finished(text: str) -> bool:
    for line in text.splitlines():
        parts = line.split("\t")
        if len(parts) < 2:
            continue
        status = parts[1]
        if status in {"进行中", "已提交", "未提交"}:
            return False
    return bool(text.strip())


def _print_local_progress(text: str, worker_log: Path, *, last_key: str) -> str:
    """打印可读进度；相同内容不刷屏，仅在状态变化或 worker 阶段变化时输出。"""
    from datetime import datetime

    from batch.jobs import BEIJING
    from batch.submission import worker_log_hint

    pretty_lines = []
    for line in text.splitlines():
        parts = line.split("\t")
        if len(parts) >= 5:
            pretty_lines.append(parts[4])
        elif len(parts) >= 4:
            pretty_lines.append(
                f"{parts[0]}  |  {parts[1]}  |  已入库 {parts[2]}  |  {parts[3]}"
            )
        elif line.strip():
            pretty_lines.append(line.strip())
    hint = worker_log_hint(worker_log)
    stamp = datetime.now(tz=BEIJING).strftime("%H:%M:%S")
    body = "\n".join(pretty_lines) if pretty_lines else "(无事件)"
    if hint:
        body = f"{body}\n         └ worker: {hint}"
    key = f"{body}"
    if key == last_key:
        return last_key
    print(f"[{stamp}] {body}")
    return key


def cmd_run(args: argparse.Namespace) -> int:
    env = _standalone_env()
    os.environ.update({k: v for k, v in env.items() if isinstance(v, str)})
    api_base = env["STANDALONE_API_BASE"].rstrip("/")
    out_root = output_root(args.out)
    jobs, label = batch_cli.load_submission(args)
    if browser_mode():
        if os.name != "nt" and not args.preflight_only:
            raise RuntimeError("本机浏览器批量任务需要 Windows 加密会话。其他系统请使用 direct。")
        os.environ["MELTWATER_SEARCH_ID"] = args.search_id or ""
    batch_cli.check_batch(args, jobs)
    if args.preflight_only:
        return 0
    if browser_mode():
        for key in ("MELTWATER_SEARCH_ID", "MELTWATER_ACCOUNT_ID", "MDC_PROFILE"):
            if not os.environ.get(key):
                raise RuntimeError("未能验证本机账户，未启动批量任务。")
            env[key] = os.environ[key]
    log_dir = _ROOT / "data" / "local_run"
    started_api = False
    started_worker = False
    api_proc = None
    worker_proc = None

    try:
        _ensure_docker(env)
        _ensure_db(env)

        if _api_healthy(api_base):
            print(f"复用已运行的独立 API {api_base}")
        else:
            api_proc = _start_process(
                "api",
                [
                    sys.executable,
                    "-m",
                    "uvicorn",
                    "app.main:app",
                    "--host",
                    "127.0.0.1",
                    "--port",
                    env["API_PORT"],
                ],
                env,
                log_dir / "api.log",
            )
            started_api = True
            _wait_api(api_base)

        # Worker 无独立 health；若 API 是刚起的，一并起 Worker。若复用 API，仍确保起一个本机 Worker。
        worker_proc = _start_process(
            "worker",
            [sys.executable, "worker.py"],
            env,
            log_dir / "worker.log",
        )
        started_worker = True
        time.sleep(2)
        if worker_proc.poll() is not None:
            raise RuntimeError(f"Worker 启动失败，见 {log_dir / 'worker.log'}")

        folder = batch_cli.submit_checked(jobs, label, out_root)
        worker_log = log_dir / "worker.log"
        print(f"采集中: {folder}")
        print(f"进度每 {max(5, int(args.poll))}s 刷新；worker 日志 {worker_log}")
        poll = max(5, int(args.poll))
        last_key = ""
        while True:
            with httpx.Client(timeout=120.0) as client:
                text = batch_cli._refresh_submission(
                    client,
                    api_base,
                    env.get("STANDALONE_API_KEY") or env.get("DOWNLOAD_API_KEY") or "",
                    folder,
                )
            last_key = _print_local_progress(text, worker_log, last_key=last_key)
            if _submission_finished(text):
                success = all(line.split("\t")[1] in {"已完成", "零命中"}
                              for line in text.splitlines() if "\t" in line)
                print(f"{'完成' if success else '存在采集或导出缺口'}: {folder}")
                print(f"说明: {folder / '说明.txt'}")
                return 0 if success else 1
            time.sleep(poll)
    finally:
        if started_worker:
            _stop_process(worker_proc, "worker")
        if started_api:
            _stop_process(api_proc, "api")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="本机一键独立下载（全平台，不经 spider）")
    sub = parser.add_subparsers(dest="command", required=True)
    run = sub.add_parser("run", help="起本机依赖、采集、写出 out 后退出")
    run.add_argument("--excel", help="批量 Excel")
    run.add_argument("--label", help="结果目录名，默认用 Excel 文件名")
    run.add_argument("--name", help="单任务事件名称")
    run.add_argument("--keyword", help="单任务关键词")
    run.add_argument("--from", dest="start", help="开始日期 YYYY-MM-DD")
    run.add_argument("--to", dest="end", help="结束日期 YYYY-MM-DD")
    run.add_argument("--out", default="outputs", help="结果根目录，默认当前项目的 outputs/")
    run.add_argument("--poll", type=int, default=20, help="进度轮询秒数")
    from download_only import parse_search_id
    run.add_argument("--search-id", type=parse_search_id, help="本机浏览器登录使用的保存搜索链接或数字 ID")
    batch_cli.add_options(run)
    run.set_defaults(func=cmd_run)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return int(args.func(args))
    except batch_cli.PreflightError as exc:
        print(str(exc), file=sys.stderr)
        return exc.exit_code
    except KeyboardInterrupt:
        print("已中断", file=sys.stderr)
        return 130
    except Exception as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
