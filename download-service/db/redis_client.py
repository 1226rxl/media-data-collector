"""Redis 串行锁与全局限流冷却"""
import os
import socket
import time
from typing import Optional

import redis

from app.constants import COOLDOWN_KEY, LAST_FINISH_KEY, LOCK_KEY

_client: Optional[redis.Redis] = None


def _worker_id() -> str:
    return f"{socket.gethostname()}:{os.getpid()}"


def get_redis() -> redis.Redis:
    global _client
    if _client is None:
        url = os.environ.get("REDIS_URL", "redis://localhost:6380/0")
        _client = redis.from_url(url, decode_responses=True)
    return _client


def current_lock_holder() -> Optional[str]:
    return get_redis().get(LOCK_KEY)


def acquire_lock(ttl_seconds: int = 7200) -> bool:
    return bool(get_redis().set(LOCK_KEY, _worker_id(), nx=True, ex=ttl_seconds))


def refresh_lock(ttl_seconds: int) -> bool:
    r = get_redis()
    if r.get(LOCK_KEY) != _worker_id():
        return False
    return bool(r.expire(LOCK_KEY, ttl_seconds))


def release_lock() -> None:
    r = get_redis()
    val = r.get(LOCK_KEY)
    if val == _worker_id():
        r.delete(LOCK_KEY)


def is_rate_limited() -> bool:
    until = get_redis().get(COOLDOWN_KEY)
    if not until:
        return False
    return time.time() < float(until)


def set_rate_limit_cooldown(minutes: int) -> None:
    r = get_redis()
    r.set(COOLDOWN_KEY, str(time.time() + minutes * 60), ex=minutes * 60 + 60)


def cooldown_remaining_seconds() -> int:
    until = get_redis().get(COOLDOWN_KEY)
    if not until:
        return 0
    return max(0, int(float(until) - time.time()))


def mark_task_finished() -> None:
    """记录本任务采集结束时刻，供下一任务计算是否还需间隔。"""
    get_redis().set(LAST_FINISH_KEY, str(time.time()), ex=86400)


def gap_remaining_seconds(gap: int) -> int:
    """距上一任务结束不足 gap 秒时，返回还需等待的秒数；否则 0。"""
    if gap <= 0:
        return 0
    raw = get_redis().get(LAST_FINISH_KEY)
    if not raw:
        return 0
    try:
        elapsed = time.time() - float(raw)
    except (TypeError, ValueError):
        return 0
    return max(0, int(gap - elapsed))
