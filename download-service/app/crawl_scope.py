"""采集范围：仅独立任务去掉平台过滤；现网仍用配置里的来源白名单。"""
from __future__ import annotations

from typing import Optional


def resolve_sources(
    caller_id: str,
    request_payload: Optional[dict],
    configured_sources: list[str],
) -> Optional[list[str]]:
    """返回 None 表示不注入来源过滤（融文全平台，含微信/微博等）。"""
    payload = request_payload or {}
    if caller_id == "standalone" or payload.get("all_platforms"):
        return None
    return list(configured_sources)
