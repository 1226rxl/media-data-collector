"""创建独立库 download_standalone_db 并执行 alembic upgrade head。

用法（本机已起 docker postgres）:
  python scripts/init_standalone_db.py
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlparse, urlunparse

from dotenv import load_dotenv

_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT))
load_dotenv(_ROOT / ".env")


def _admin_url(database_url: str) -> str:
    """切到 postgres 系统库，便于 CREATE DATABASE。"""
    raw = database_url.replace("postgresql+psycopg2://", "postgresql://", 1)
    parsed = urlparse(raw)
    return urlunparse(parsed._replace(path="/postgres"))


def main() -> int:
    standalone_url = os.environ.get("STANDALONE_DATABASE_URL") or os.environ.get(
        "DATABASE_URL",
        "postgresql+psycopg2://download:download_dev_password@127.0.0.1:5434/download_standalone_db",
    )
    if "download_db" in standalone_url and "standalone" not in standalone_url:
        standalone_url = standalone_url.replace("download_db", "download_standalone_db")

    db_name = urlparse(standalone_url.replace("postgresql+psycopg2://", "postgresql://", 1)).path.lstrip("/")
    if not db_name:
        print("无法解析库名", file=sys.stderr)
        return 1

    try:
        import psycopg2
        from psycopg2.extensions import ISOLATION_LEVEL_AUTOCOMMIT
    except ImportError:
        print("需要 psycopg2", file=sys.stderr)
        return 1

    admin = _admin_url(standalone_url)
    print(f"连接 PostgreSQL 创建库 {db_name} ...")
    conn = psycopg2.connect(admin)
    conn.set_isolation_level(ISOLATION_LEVEL_AUTOCOMMIT)
    cur = conn.cursor()
    cur.execute("SELECT 1 FROM pg_database WHERE datname = %s", (db_name,))
    if cur.fetchone():
        print(f"库已存在: {db_name}")
    else:
        cur.execute(f'CREATE DATABASE "{db_name}"')
        print(f"已创建: {db_name}")
    cur.close()
    conn.close()

    env = os.environ.copy()
    env["DATABASE_URL"] = standalone_url
    print(f"alembic upgrade head -> {db_name}")
    result = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=str(_ROOT),
        env=env,
    )
    return int(result.returncode)


if __name__ == "__main__":
    raise SystemExit(main())
