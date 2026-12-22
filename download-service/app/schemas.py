from datetime import datetime
from typing import Any, Optional
from uuid import UUID

from pydantic import BaseModel, Field

from db.models import TaskStatus

_LIST_EXCERPT_MAX = 400


class CreateTaskRequest(BaseModel):
    caller_id: str = Field(default="regional", max_length=64)
    external_ref: str = Field(..., min_length=1, max_length=128)
    requested_by: str = Field(..., min_length=1, max_length=128)
    keyword_expression: str = Field(..., min_length=1)
    from_date: datetime
    to_date: datetime
    search_id: Optional[str] = Field(default=None, max_length=32)
    request_payload: Optional[dict[str, Any]] = None


class TaskResponse(BaseModel):
    id: UUID
    caller_id: str
    external_ref: Optional[str]
    requested_by: Optional[str]
    status: TaskStatus
    search_id: str
    keyword_expression: str
    from_date: datetime
    to_date: datetime
    day_count: int
    items_count: int
    error_code: Optional[str]
    error_message: Optional[str]
    request_payload: Optional[dict[str, Any]]
    created_at: datetime
    started_at: Optional[datetime]
    completed_at: Optional[datetime]
    updated_at: datetime

    model_config = {"from_attributes": True}


class TaskListResponse(BaseModel):
    total: int
    items: list[TaskResponse]


class DocumentResponse(BaseModel):
    """详情完整字段。task_id 为任一关联任务（兼容旧客户端）。"""

    id: int
    task_id: Optional[UUID] = None
    document_id: str
    published_at: Optional[datetime]
    url: Optional[str]
    title: Optional[str]
    content: Optional[str]
    source: Optional[str]
    author_name: Optional[str]
    language: Optional[str]
    country: Optional[str]
    sentiment: Optional[str]
    reach: Optional[int]
    match_keywords: Optional[str]
    raw_payload: dict[str, Any]
    collected_at: datetime

    model_config = {"from_attributes": True}


class DocumentListItem(BaseModel):
    """列表卡片字段：只传展示所需，不含全文 / 完整 raw / keywords。"""

    id: int
    published_at: Optional[datetime] = None
    url: Optional[str] = None
    title: Optional[str] = None
    excerpt: str
    source: Optional[str] = None
    author_name: Optional[str] = None
    sentiment: Optional[str] = None
    reach: Optional[int] = None
    # 供前端解析站点角标（非展示正文）
    media_type: Optional[str] = None
    information_type: Optional[str] = None
    author_handle: Optional[str] = None
    provider: Optional[str] = None


class DocumentListResponse(BaseModel):
    total: int
    items: list[DocumentListItem]


def document_to_list_item(row: Any) -> DocumentListItem:
    raw = row.raw_payload if isinstance(getattr(row, "raw_payload", None), dict) else {}
    body = (row.content or row.title or "")[:_LIST_EXCERPT_MAX] or "(无正文)"
    return DocumentListItem(
        id=row.id,
        published_at=row.published_at,
        url=row.url,
        title=row.title,
        excerpt=body,
        source=row.source,
        author_name=row.author_name,
        sentiment=row.sentiment,
        reach=row.reach,
        media_type=raw.get("media_type") if isinstance(raw.get("media_type"), str) else None,
        information_type=raw.get("information_type") if isinstance(raw.get("information_type"), str) else None,
        author_handle=raw.get("author_handle") if isinstance(raw.get("author_handle"), str) else None,
        provider=raw.get("provider") if isinstance(raw.get("provider"), str) else None,
    )


def document_to_detail_response(row: Any, task_id: Optional[UUID] = None) -> DocumentResponse:
    return DocumentResponse(
        id=row.id,
        task_id=task_id,
        document_id=row.document_id,
        published_at=row.published_at,
        url=row.url,
        title=row.title,
        content=row.content,
        source=row.source,
        author_name=row.author_name,
        language=row.language,
        country=row.country,
        sentiment=row.sentiment,
        reach=row.reach,
        match_keywords=row.match_keywords,
        raw_payload=row.raw_payload if isinstance(row.raw_payload, dict) else {},
        collected_at=row.collected_at,
    )


class TaskStatsResponse(BaseModel):
    total: int
    by_status: dict[str, int]


class DocumentStatsResponse(BaseModel):
    by_month: list[dict[str, Any]]


class MediaTypeCountItem(BaseModel):
    media_type: str
    count: int


class MediaTypeCountResponse(BaseModel):
    items: list[MediaTypeCountItem]


class AnalysisMetricResponse(BaseModel):
    metric: str
    keyword_id: str
    computed_at: datetime
    from_cache: bool
    payload: dict[str, Any]


class AnalysisRefreshResponse(BaseModel):
    keyword_id: str
    metrics_refreshed: int
    task_ids: list[str]
    document_count: int


class KeywordDocumentStatsItem(BaseModel):
    keyword_id: str
    union_count: int
    by_media_type: dict[str, int]
    largest_task_id: Optional[UUID] = None
    display_started_at: Optional[datetime] = None
    display_completed_at: Optional[datetime] = None
    status: str
    computed_at: datetime


class KeywordDocumentStatsListResponse(BaseModel):
    items: list[KeywordDocumentStatsItem]


class KeywordDocumentStatsRefreshResponse(BaseModel):
    keyword_id: str
    union_count: int
    by_media_type: dict[str, int]
    largest_task_id: Optional[str] = None
    status: str
