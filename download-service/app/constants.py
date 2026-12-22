"""全局业务常量"""
import os
from pathlib import Path

from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parent.parent / ".env")

# 每日采集上限：唯一定义在 utils/helpers.py，此处 re-export 保持既有引用兼容
from utils.helpers import DAILY_CAP  # noqa: E402,F401

PAGE_LIMIT = 250
PAGE_LIMIT_FALLBACK = 100
MAX_RANGE_DAYS = 30
# X / 新闻 / 论坛 / 评论 / 博客 / Facebook / Instagram / YouTube / TikTok
# 地点仍全世界；一条 msearch，不循环国家或平台
DEFAULT_SOURCES = [
    "twitter",
    "news",
    "blogs",
    "forums",
    "comments",
    "facebook",
    "instagram",
    "youtube",
    "tiktok",
]
DEFAULT_SORT_BY = "relevance"
TASK_GAP_SECONDS = 60
DEFAULT_CALLER_ID = "regional"
STANDALONE_CALLER_ID = "standalone"
DEFAULT_SEARCH_ID = os.environ.get("MELTWATER_SEARCH_ID", "").strip()

# Redis key 前缀：现网 download；独立队列设 REDIS_KEY_PREFIX=standalone
REDIS_KEY_PREFIX = os.environ.get("REDIS_KEY_PREFIX", "download").strip().rstrip(":") or "download"
LOCK_KEY = f"{REDIS_KEY_PREFIX}:worker:lock"
LAST_FINISH_KEY = f"{REDIS_KEY_PREFIX}:worker:last_finish_at"
# 融文账号共用：限流冷却始终共享，避免双 Worker 打穿同一账号
COOLDOWN_KEY = "download:rate_limit_until"

POLL_INTERVAL_SECONDS = 5
LOCK_TTL_SECONDS = 600
LOCK_HEARTBEAT_SECONDS = 60
TIMEOUT_MINUTES_PER_DAY = 180
TIMEOUT_MINUTES_CAP = 48 * 60
RATE_LIMIT_COOLDOWN_MINUTES = 30
INTERCEPT_WAIT_SECONDS = 120


def is_standalone_mode() -> bool:
    return os.environ.get("STANDALONE_MODE", "").strip().lower() in {"1", "true", "yes", "on"}
