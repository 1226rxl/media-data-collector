"""Analysis API 路由辅助"""
from datetime import datetime
from uuid import UUID

from fastapi import HTTPException, Query

from db.analysis import AnalysisParams


def parse_task_ids(task_ids: str) -> list[UUID]:
    parsed: list[UUID] = []
    for part in task_ids.split(","):
        part = part.strip()
        if not part:
            continue
        try:
            parsed.append(UUID(part))
        except ValueError as e:
            raise HTTPException(status_code=400, detail=f"无效 task_ids: {part}") from e
    if not parsed:
        raise HTTPException(status_code=400, detail="task_ids 不能为空")
    return parsed


def build_analysis_params(
    *,
    published_from: datetime | None = None,
    published_to: datetime | None = None,
    language: str | None = None,
    granularity: str = "day",
) -> AnalysisParams:
    if granularity not in ("day", "week"):
        raise HTTPException(status_code=400, detail="granularity 须为 day 或 week")
    return AnalysisParams(
        published_from=published_from,
        published_to=published_to,
        language=language.strip() if language else None,
        granularity=granularity,
    )
