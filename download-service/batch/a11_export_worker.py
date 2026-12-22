"""单独进程执行一条 A11 导出，避免堵住下载 API。"""
from __future__ import annotations

import sys


def main() -> None:
    if len(sys.argv) != 2:
        raise SystemExit(2)
    from batch.a11_jobs import execute_job

    execute_job(sys.argv[1])


if __name__ == "__main__":
    main()
