"""文献统计缓存：单批次 + 关键词并集。只写 stats 表，不改动正文/任务业务字段。"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Optional
from uuid import UUID

from loguru import logger
from sqlalchemy import func, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert

from db import documents as doc_repo
from db import tasks as task_repo
from db.models import (
    DownloadDocument,
    DownloadDocumentTask,
    DownloadTask,
    DownloadTaskStats,
    KeywordDocumentStats,
    TaskStatus,
)
from db.session import get_db_session

# 大并集超时后写 stale 近似值，避免拖垮 worker
_KEYWORD_UNION_TIMEOUT_MS = 120_000


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _media_type_dict(task_ids: list[UUID]) -> dict[str, int]:
    rows = doc_repo.count_documents_by_media_type(task_ids)
    out: dict[str, int] = {}
    for mt, n in rows:
        key = (mt or "").strip() or "(empty)"
        out[key] = int(n)
    return out


def _keyword_id_from_task(task: DownloadTask) -> Optional[str]:
    payload = task.request_payload if isinstance(task.request_payload, dict) else {}
    kid = payload.get("keywordId")
    if isinstance(kid, str) and kid.strip():
        return kid.strip()
    return None


def upsert_task_stats(
    task_id: UUID,
    *,
    document_count: int,
    by_media_type: dict[str, int],
) -> None:
    now = _now()
    stmt = (
        pg_insert(DownloadTaskStats)
        .values(
            task_id=task_id,
            document_count=int(document_count),
            by_media_type=by_media_type or {},
            computed_at=now,
        )
        .on_conflict_do_update(
            index_elements=[DownloadTaskStats.task_id],
            set_={
                "document_count": int(document_count),
                "by_media_type": by_media_type or {},
                "computed_at": now,
            },
        )
    )
    with get_db_session() as session:
        session.execute(stmt)
        session.commit()


def upsert_keyword_stats(
    keyword_id: str,
    *,
    union_count: int,
    by_media_type: dict[str, int],
    largest_task_id: Optional[UUID],
    status: str,
    display_started_at: Optional[datetime] = None,
    display_completed_at: Optional[datetime] = None,
) -> None:
    now = _now()
    stmt = (
        pg_insert(KeywordDocumentStats)
        .values(
            keyword_id=keyword_id,
            union_count=int(union_count),
            by_media_type=by_media_type or {},
            largest_task_id=largest_task_id,
            display_started_at=display_started_at,
            display_completed_at=display_completed_at,
            status=status,
            computed_at=now,
        )
        .on_conflict_do_update(
            index_elements=[KeywordDocumentStats.keyword_id],
            set_={
                "union_count": int(union_count),
                "by_media_type": by_media_type or {},
                "largest_task_id": largest_task_id,
                "display_started_at": display_started_at,
                "display_completed_at": display_completed_at,
                "status": status,
                "computed_at": now,
            },
        )
    )
    with get_db_session() as session:
        session.execute(stmt)
        session.commit()


def recompute_task_stats(task_id: UUID) -> dict[str, Any]:
    document_count = doc_repo.count_documents_for_task(task_id)
    by_media_type = _media_type_dict([task_id])
    upsert_task_stats(task_id, document_count=document_count, by_media_type=by_media_type)
    return {
        "task_id": str(task_id),
        "document_count": document_count,
        "by_media_type": by_media_type,
    }


def _pick_largest_and_display(
    task_ids: list[UUID],
) -> tuple[Optional[UUID], Optional[datetime], Optional[datetime], int]:
    """返回 largest_task_id、展示起止时间、最大 items_count。"""
    if not task_ids:
        return None, None, None, 0
    with get_db_session() as session:
        rows = session.scalars(
            select(DownloadTask).where(DownloadTask.id.in_(task_ids))
        ).all()
    if not rows:
        return None, None, None, 0
    largest = max(rows, key=lambda t: (t.items_count or 0, t.completed_at or t.created_at))
    # 展示：取最近一次完成批次的时间
    with_done = [t for t in rows if t.completed_at is not None]
    display = max(with_done, key=lambda t: t.completed_at) if with_done else largest
    return (
        largest.id,
        display.started_at,
        display.completed_at,
        int(largest.items_count or 0),
    )


def _approx_keyword_stats(keyword_id: str, task_ids: list[UUID]) -> dict[str, Any]:
    largest_id, started, completed, max_count = _pick_largest_and_display(task_ids)
    by_mt: dict[str, int] = {}
    if largest_id is not None:
        with get_db_session() as session:
            row = session.get(DownloadTaskStats, largest_id)
            if row and isinstance(row.by_media_type, dict):
                by_mt = {str(k): int(v) for k, v in row.by_media_type.items()}
        if not by_mt:
            by_mt = _media_type_dict([largest_id])
    upsert_keyword_stats(
        keyword_id,
        union_count=max_count,
        by_media_type=by_mt,
        largest_task_id=largest_id,
        status="stale",
        display_started_at=started,
        display_completed_at=completed,
    )
    return {
        "keyword_id": keyword_id,
        "union_count": max_count,
        "by_media_type": by_mt,
        "largest_task_id": str(largest_id) if largest_id else None,
        "status": "stale",
    }


def recompute_keyword_stats(keyword_id: str, *, allow_approx: bool = True) -> dict[str, Any]:
    """全量并集重算；超时/失败时可选写 stale 近似（最大批次）。"""
    kid = keyword_id.strip()
    if not kid:
        raise ValueError("keyword_id 不能为空")

    task_ids = task_repo.list_usable_task_ids_for_keyword(kid)
    if not task_ids:
        upsert_keyword_stats(
            kid,
            union_count=0,
            by_media_type={},
            largest_task_id=None,
            status="ready",
            display_started_at=None,
            display_completed_at=None,
        )
        return {
            "keyword_id": kid,
            "union_count": 0,
            "by_media_type": {},
            "largest_task_id": None,
            "status": "ready",
        }

    largest_id, started, completed, _ = _pick_largest_and_display(task_ids)

    try:
        with get_db_session() as session:
            session.execute(text(f"SET LOCAL statement_timeout = '{_KEYWORD_UNION_TIMEOUT_MS}'"))
            union_count = int(
                session.scalar(
                    select(func.count(func.distinct(DownloadDocumentTask.document_id))).where(
                        DownloadDocumentTask.task_id.in_(task_ids)
                    )
                )
                or 0
            )
            media_expr = DownloadDocument.raw_payload["media_type"].astext
            in_tasks = (
                select(DownloadDocumentTask.id)
                .where(
                    DownloadDocumentTask.document_id == DownloadDocument.document_id,
                    DownloadDocumentTask.task_id.in_(task_ids),
                )
                .exists()
            )
            media_rows = session.execute(
                select(media_expr.label("media_type"), func.count().label("n"))
                .where(in_tasks)
                .group_by(media_expr)
                .order_by(func.count().desc())
            ).all()
            session.commit()

        by_media_type: dict[str, int] = {}
        for r in media_rows:
            key = (str(r.media_type) if r.media_type is not None else "").strip() or "(empty)"
            by_media_type[key] = int(r.n)
        upsert_keyword_stats(
            kid,
            union_count=union_count,
            by_media_type=by_media_type,
            largest_task_id=largest_id,
            status="ready",
            display_started_at=started,
            display_completed_at=completed,
        )
        return {
            "keyword_id": kid,
            "union_count": union_count,
            "by_media_type": by_media_type,
            "largest_task_id": str(largest_id) if largest_id else None,
            "status": "ready",
        }
    except Exception as e:
        logger.warning(f"关键词并集统计失败 keyword={kid}: {e}")
        if not allow_approx:
            upsert_keyword_stats(
                kid,
                union_count=0,
                by_media_type={},
                largest_task_id=largest_id,
                status="failed",
                display_started_at=started,
                display_completed_at=completed,
            )
            raise
        return _approx_keyword_stats(kid, task_ids)


def refresh_after_task(task_id: UUID) -> None:
    """任务终态后：写批次统计，再刷新关联关键词并集。"""
    task = task_repo.get_task(task_id)
    if not task:
        return
    try:
        recompute_task_stats(task_id)
    except Exception as e:
        logger.warning(f"批次统计写入失败 task={task_id}: {e}")

    kid = _keyword_id_from_task(task)
    if not kid:
        return
    try:
        result = recompute_keyword_stats(kid, allow_approx=True)
        logger.info(
            f"关键词统计已更新 keyword={kid} status={result.get('status')} "
            f"union={result.get('union_count')}"
        )
    except Exception as e:
        logger.warning(f"关键词统计更新失败 keyword={kid}: {e}")


def get_keyword_stats(keyword_ids: list[str]) -> list[KeywordDocumentStats]:
    ids = [k.strip() for k in keyword_ids if isinstance(k, str) and k.strip()]
    if not ids:
        return []
    with get_db_session() as session:
        rows = session.scalars(
            select(KeywordDocumentStats).where(KeywordDocumentStats.keyword_id.in_(ids))
        ).all()
        for row in rows:
            session.expunge(row)
        return list(rows)


def list_keyword_ids_with_tasks(*, limit: int = 5000) -> list[str]:
    """从 download_tasks.request_payload 收集有文献的 keywordId（回填用）。"""
    with get_db_session() as session:
        rows = session.execute(
            text(
                """
                SELECT DISTINCT request_payload->>'keywordId' AS kid
                FROM download_tasks
                WHERE request_payload ? 'keywordId'
                  AND COALESCE(request_payload->>'keywordId', '') <> ''
                  AND status IN ('completed', 'partial')
                  AND items_count > 0
                ORDER BY kid
                LIMIT :lim
                """
            ),
            {"lim": limit},
        ).all()
        return [str(r.kid) for r in rows if r.kid]
