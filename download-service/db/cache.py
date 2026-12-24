"""Worker token / intercept 缓存（PostgreSQL；PG 不可用时自动降级为 data/cache_*.json）"""
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from loguru import logger

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

from db.models import WorkerCache
from db.session import get_db_session
from utils.paths import account_scope, get_data_path


def _fallback_path(cache_id: str) -> Path:
    safe = cache_id.replace(":", "_").replace("/", "_")
    return get_data_path(f"cache_{safe}.json")


def _read_fallback(cache_id: str) -> Optional[dict[str, Any]]:
    path = _fallback_path(cache_id)
    try:
        if not path.is_file():
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, json.JSONDecodeError) as e:
        logger.debug(f"读取文件降级缓存失败 {path.name}: {e}")
        return None


def _write_fallback(cache_id: str, payload: dict[str, Any]) -> None:
    path = _fallback_path(cache_id)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        logger.info(f"💾 缓存已降级写入文件: {path.name}")
    except OSError as e:
        logger.warning(f"写入文件降级缓存失败 {path.name}: {e}")


def _log_pg_degraded(verb: str, cache_id: str, exc: Exception) -> None:
    action = "读取" if verb == "get" else "写入"
    logger.warning(
        f"PostgreSQL 缓存不可用（{type(exc).__name__}），"
        f"{action}降级为文件缓存 cache_{cache_id.replace(':', '_')}.json"
    )


def get_cache(cache_id: str) -> Optional[dict[str, Any]]:
    try:
        with get_db_session() as session:
            row = session.get(WorkerCache, cache_id)
            return row.payload if row else None
    except Exception as e:
        _log_pg_degraded("get", cache_id, e)
        return _read_fallback(cache_id)


def set_cache(cache_id: str, cache_type: str, payload: dict[str, Any], search_id: Optional[str] = None) -> None:
    now = datetime.now(timezone.utc)
    try:
        with get_db_session() as session:
            row = session.get(WorkerCache, cache_id)
            if row:
                row.cache_type = cache_type
                row.search_id = search_id
                row.payload = payload
                row.updated_at = now
            else:
                session.add(
                    WorkerCache(
                        id=cache_id,
                        cache_type=cache_type,
                        search_id=search_id,
                        payload=payload,
                        updated_at=now,
                    )
                )
            session.commit()
    except Exception as e:
        _log_pg_degraded("set", cache_id, e)
        _write_fallback(cache_id, payload)


def get_token() -> Optional[dict[str, Any]]:
    return get_cache(f"token:{account_scope()}")


def set_token(payload: dict[str, Any]) -> None:
    set_cache(f"token:{account_scope()}", "token", payload)


def get_intercept(search_id: str) -> Optional[dict[str, Any]]:
    return get_cache(f"intercept:{account_scope()}:{search_id}")


def set_intercept(search_id: str, payload: dict[str, Any]) -> None:
    set_cache(f"intercept:{account_scope()}:{search_id}", "intercept", payload, search_id=search_id)
