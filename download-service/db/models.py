import enum
import uuid
from datetime import datetime
from typing import Any, Optional

from sqlalchemy import BigInteger, DateTime, Enum, ForeignKey, Index, Integer, String, Text, func, text
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


class TaskStatus(str, enum.Enum):
    pending = "pending"
    running = "running"
    completed = "completed"
    failed = "failed"
    partial = "partial"


class DownloadTask(Base):
    __tablename__ = "download_tasks"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    caller_id: Mapped[str] = mapped_column(String(64), nullable=False, default="regional")
    external_ref: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    requested_by: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    status: Mapped[TaskStatus] = mapped_column(
        Enum(TaskStatus, name="download_task_status", values_callable=lambda x: [e.value for e in x]),
        nullable=False,
        default=TaskStatus.pending,
    )
    search_id: Mapped[str] = mapped_column(String(32), nullable=False)
    keyword_expression: Mapped[str] = mapped_column(Text, nullable=False)
    from_date: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    to_date: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    day_count: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    items_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    error_code: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    error_message: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    retry_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    request_payload: Mapped[Optional[dict[str, Any]]] = mapped_column(JSONB, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    started_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    completed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    __table_args__ = (
        Index("ix_download_tasks_status_created", "status", "created_at"),
        Index("ix_download_tasks_caller_created", "caller_id", "created_at"),
        Index("ix_download_tasks_requested_by", "requested_by", "created_at"),
        Index("ix_download_tasks_external_ref", "external_ref"),
    )


class DownloadDocument(Base):
    """融文正文：按 document_id 全局唯一，多任务共享同一行。"""

    __tablename__ = "download_documents"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    document_id: Mapped[str] = mapped_column(String(128), nullable=False)
    published_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True, index=True)
    url: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    title: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    content: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    source: Mapped[Optional[str]] = mapped_column(String(256), nullable=True)
    author_name: Mapped[Optional[str]] = mapped_column(String(256), nullable=True)
    language: Mapped[Optional[str]] = mapped_column(String(16), nullable=True)
    country: Mapped[Optional[str]] = mapped_column(String(8), nullable=True)
    sentiment: Mapped[Optional[str]] = mapped_column(String(16), nullable=True)
    reach: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    match_keywords: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    raw_payload: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    collected_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    __table_args__ = (
        Index("ix_download_documents_document_id", "document_id", unique=True),
        Index("ix_download_documents_raw_media_type", text("(raw_payload->>'media_type')")),
    )


class DownloadDocumentTask(Base):
    """文献 ↔ 采集任务关联：同一篇可挂多个 task（不同议题/不同批次）。"""

    __tablename__ = "download_document_tasks"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    task_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False, index=True)
    document_id: Mapped[str] = mapped_column(
        String(128),
        ForeignKey("download_documents.document_id", ondelete="CASCADE"),
        nullable=False,
    )
    collected_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    __table_args__ = (
        Index("ix_download_document_tasks_task_document", "task_id", "document_id", unique=True),
        Index("ix_download_document_tasks_document_id", "document_id"),
    )


class DownloadTaskStats(Base):
    """单批次文献统计缓存（篇数 + 按 media_type）。任务结束后写入，供关键词并集回退。"""

    __tablename__ = "download_task_stats"

    task_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("download_tasks.id", ondelete="CASCADE"),
        primary_key=True,
    )
    document_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    by_media_type: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    computed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class KeywordDocumentStats(Base):
    """关键词级并集统计缓存（跨批次 DISTINCT）。供任务列表篇数与平台角标读取。"""

    __tablename__ = "keyword_document_stats"

    keyword_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    union_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    by_media_type: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    largest_task_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUID(as_uuid=True), nullable=True)
    display_started_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    display_completed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="ready")
    computed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    __table_args__ = (Index("ix_keyword_document_stats_status", "status"),)


class AnalysisSnapshot(Base):
    """关键词级分析快照（按 metric + 筛选 params_hash 存储 JSON 结果）。"""

    __tablename__ = "analysis_snapshots"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    scope_type: Mapped[str] = mapped_column(String(32), nullable=False, default="keyword")
    scope_key: Mapped[str] = mapped_column(String(128), nullable=False)
    metric: Mapped[str] = mapped_column(String(32), nullable=False)
    params_hash: Mapped[str] = mapped_column(String(64), nullable=False, default="default")
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    source_task_ids: Mapped[str] = mapped_column(Text, nullable=False)
    document_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    computed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    expires_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        Index(
            "ix_analysis_snapshots_scope_metric",
            "scope_type",
            "scope_key",
            "metric",
            "params_hash",
            unique=True,
        ),
    )


class WorkerCache(Base):
    __tablename__ = "worker_cache"

    id: Mapped[str] = mapped_column(String(128), primary_key=True)
    cache_type: Mapped[str] = mapped_column(String(32), nullable=False)
    search_id: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    __table_args__ = (Index("ix_worker_cache_type", "cache_type"),)
