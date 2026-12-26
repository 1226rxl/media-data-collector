"""Download Worker：PG 轮询 + Redis 锁。步骤 4 采集内核为占位。"""
import asyncio
import os
import signal
import sys
from pathlib import Path

from dotenv import load_dotenv
from loguru import logger

_ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(_ROOT))
load_dotenv(_ROOT / ".env")

from app.constants import (
    LOCK_HEARTBEAT_SECONDS,
    LOCK_TTL_SECONDS,
    POLL_INTERVAL_SECONDS,
    STANDALONE_CALLER_ID,
    TASK_GAP_SECONDS,
    is_standalone_mode,
)
from db import documents as doc_repo
from db import redis_client as redis_ctl
from db import tasks as task_repo
from main import load_config
from services.executor import execute_task

try:
    from db import analysis as analysis_repo
except ImportError:
    analysis_repo = None  # type: ignore[assignment]

try:
    from db import stats as stats_repo
except ImportError:
    stats_repo = None  # type: ignore[assignment]


def _worker_cfg(config: dict) -> dict:
    return config.get("worker", {})


async def _heartbeat_loop(ttl_seconds: int, interval: int, stop: asyncio.Event) -> None:
    while not stop.is_set():
        redis_ctl.refresh_lock(ttl_seconds)
        try:
            await asyncio.wait_for(stop.wait(), timeout=interval)
        except asyncio.TimeoutError:
            continue


async def run_once(config: dict) -> bool:
    w = _worker_cfg(config)
    stuck = task_repo.reset_stuck_tasks()
    if stuck:
        logger.warning(f"回收卡住的 running 任务 {len(stuck)} 个（超时不重入队）")
        if stats_repo is not None:
            for tid in stuck:
                try:
                    await asyncio.to_thread(stats_repo.refresh_after_task, tid)
                except Exception as stats_err:
                    logger.warning(f"超时任务统计刷新失败 task={tid}: {stats_err}")

    recovered = task_repo.recover_failed_tasks_with_documents()
    if recovered:
        logger.warning(f"收口有文献却标失败的任务 {len(recovered)} 个")
        if stats_repo is not None:
            for tid in recovered:
                try:
                    await asyncio.to_thread(stats_repo.refresh_after_task, tid)
                except Exception as stats_err:
                    logger.warning(f"收口任务统计刷新失败 task={tid}: {stats_err}")

    if redis_ctl.is_rate_limited():
        remain = redis_ctl.cooldown_remaining_seconds()
        logger.warning(f"全局限流冷却中，剩余 {remain}s")
        return False

    ttl = int(w.get("lock_ttl_seconds", LOCK_TTL_SECONDS))
    if not redis_ctl.acquire_lock(ttl_seconds=ttl):
        return False

    stop = asyncio.Event()
    hb = asyncio.create_task(
        _heartbeat_loop(ttl, int(w.get("lock_heartbeat_seconds", LOCK_HEARTBEAT_SECONDS)), stop)
    )
    try:
        task = task_repo.claim_next_pending_task()
        if not task:
            return False

        logger.info(f"▶ 开始任务 {task.id}")
        # 独立批量按窗口连续采，不等 5 分钟；现网 A11 仍用 task_gap_seconds
        if not is_standalone_mode():
            gap = int(w.get("task_gap_seconds", TASK_GAP_SECONDS))
            remain = redis_ctl.gap_remaining_seconds(gap)
            if remain > 0:
                logger.info(f"距上一任务不足 {gap}s，剩余 {remain}s")
                await asyncio.sleep(remain)

        task_repo.mark_execute_started(task.id)

        err: BaseException | None = None
        count = 0
        try:
            count = await execute_task(task, config)
        except Exception as e:
            err = e
            logger.error(f"任务 {task.id} 失败: {e}")
            if "429" in str(e) and not isinstance(e, PermissionError):
                redis_ctl.set_rate_limit_cooldown(int(w.get("rate_limit_cooldown_minutes", 30)))

        linked = doc_repo.count_documents_for_task(task.id)
        count = max(int(count or 0), int(linked or 0))

        if err:
            code = "RATE_LIMITED" if "429" in str(err) else "ERROR"
            if isinstance(err, PermissionError):
                code = "QUOTA_EXCEEDED" if str(err).startswith("[QUOTA_EXCEEDED]") else "ACCESS_DENIED"
            if task.caller_id == STANDALONE_CALLER_ID or isinstance(err, PermissionError):
                task_repo.fail_task(task.id, str(err), error_code=code, items_count=count)
            elif count > 0:
                logger.warning(f"任务 {task.id} 异常但已有 {count} 条，标为 completed")
                task_repo.complete_task(task.id, count)
            else:
                task_repo.fail_task(task.id, str(err), error_code=code)
        elif count == 0 and task.caller_id != STANDALONE_CALLER_ID:
            task_repo.fail_task(task.id, "未获取到任何数据")
        else:
            task_repo.complete_task(task.id, count)
            logger.info(f"任务 {task.id} 完成，共 {count} 条")

        # 终态后刷新文献统计缓存（失败跳过，不影响任务状态）
        if stats_repo is not None:
            try:
                await asyncio.to_thread(stats_repo.refresh_after_task, task.id)
            except Exception as stats_err:
                logger.warning(f"文献统计刷新失败 task={task.id}: {stats_err}")

        if count > 0:
            keyword_id = (task.request_payload or {}).get("keywordId")
            if isinstance(keyword_id, str) and keyword_id.strip() and analysis_repo is not None:
                try:
                    kid = keyword_id.strip()
                    tids = task_repo.list_usable_task_ids_for_keyword(kid)
                    if tids:
                        refreshed = await asyncio.to_thread(
                            analysis_repo.refresh_all_snapshots, kid, tids
                        )
                        logger.info(f"分析快照已刷新 keyword={kid} metrics={refreshed}")
                except Exception as refresh_err:
                    logger.warning(f"分析快照刷新失败 keyword={keyword_id}: {refresh_err}")
        redis_ctl.mark_task_finished()
        return True
    finally:
        stop.set()
        hb.cancel()
        redis_ctl.release_lock()


async def main_loop():
    if not os.environ.get("DATABASE_URL"):
        logger.error("请设置 DATABASE_URL")
        sys.exit(1)

    from app.constants import LOCK_KEY, REDIS_KEY_PREFIX, is_standalone_mode

    config = load_config()
    w = _worker_cfg(config)
    poll = int(w.get("poll_interval_seconds", POLL_INTERVAL_SECONDS))
    wid = redis_ctl._worker_id()
    mode = "standalone" if is_standalone_mode() else "default"
    logger.info(f"Worker 启动 mode={mode} prefix={REDIS_KEY_PREFIX} lock={LOCK_KEY} 轮询 {poll}s 实例 {wid}")

    while True:
        try:
            processed = await run_once(config)
            if not processed:
                await asyncio.sleep(poll)
        except KeyboardInterrupt:
            logger.info("Worker 已停止")
            redis_ctl.release_lock()
            break
        except Exception as e:
            logger.exception(f"Worker 循环异常: {e}")
            await asyncio.sleep(poll)


if __name__ == "__main__":
    def _exit_release_lock(*_args):
        redis_ctl.release_lock()

    signal.signal(signal.SIGINT, _exit_release_lock)
    signal.signal(signal.SIGTERM, _exit_release_lock)
    try:
        asyncio.run(main_loop())
    finally:
        redis_ctl.release_lock()
