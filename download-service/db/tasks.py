"""DownloadTask 队列与状态"""
import os
from datetime import datetime, timedelta, timezone
from typing import Any, Optional
from uuid import UUID

from sqlalchemy import func, select

from app.constants import (
    DAILY_CAP,
    DEFAULT_SEARCH_ID,
    STANDALONE_CALLER_ID,
    TIMEOUT_MINUTES_CAP,
    TIMEOUT_MINUTES_PER_DAY,
)
from app.validation import inclusive_calendar_days, validate_date_range
from db.models import DownloadDocumentTask, DownloadTask, TaskStatus
from db.session import get_db_session
from scraper.session_store import browser_mode


def create_task(
    *,
    caller_id: str,
    external_ref: str,
    requested_by: str,
    keyword_expression: str,
    from_date: datetime,
    to_date: datetime,
    search_id: str = DEFAULT_SEARCH_ID,
    request_payload: Optional[dict[str, Any]] = None,
) -> DownloadTask:
    if not search_id:
        raise ValueError("请配置 MELTWATER_SEARCH_ID，或提供 search_id")
    validate_date_range(from_date, to_date)
    task = DownloadTask(
        caller_id=caller_id,
        external_ref=external_ref,
        requested_by=requested_by,
        search_id=search_id,
        keyword_expression=keyword_expression,
        from_date=from_date,
        to_date=to_date,
        day_count=inclusive_calendar_days(from_date, to_date),
        request_payload=request_payload,
        status=TaskStatus.pending,
    )
    with get_db_session() as session:
        session.add(task)
        session.commit()
        session.refresh(task)
        session.expunge(task)
        return task


def get_task(task_id: UUID) -> Optional[DownloadTask]:
    with get_db_session() as session:
        task = session.get(DownloadTask, task_id)
        if task:
            session.expunge(task)
        return task


def list_tasks(
    *,
    status: Optional[TaskStatus] = None,
    caller_id: Optional[str] = None,
    requested_by: Optional[str] = None,
    external_ref: Optional[str] = None,
    offset: int = 0,
    limit: int = 20,
) -> tuple[list[DownloadTask], int]:
    with get_db_session() as session:
        q = select(DownloadTask)
        count_q = select(func.count()).select_from(DownloadTask)
        if status:
            q = q.where(DownloadTask.status == status)
            count_q = count_q.where(DownloadTask.status == status)
        if caller_id:
            q = q.where(DownloadTask.caller_id == caller_id)
            count_q = count_q.where(DownloadTask.caller_id == caller_id)
        if requested_by:
            q = q.where(DownloadTask.requested_by == requested_by)
            count_q = count_q.where(DownloadTask.requested_by == requested_by)
        if external_ref:
            q = q.where(DownloadTask.external_ref == external_ref)
            count_q = count_q.where(DownloadTask.external_ref == external_ref)
        total = session.scalar(count_q) or 0
        rows = session.scalars(
            q.order_by(DownloadTask.created_at.desc()).offset(offset).limit(limit)
        ).all()
        for row in rows:
            session.expunge(row)
        return list(rows), int(total)


def cancel_pending_task(task_id: UUID) -> bool:
    with get_db_session() as session:
        task = session.get(DownloadTask, task_id)
        if not task or task.status != TaskStatus.pending:
            return False
        session.delete(task)
        session.commit()
        return True


def timeout_minutes_for_days(day_count: int) -> int:
    return min(TIMEOUT_MINUTES_CAP, max(TIMEOUT_MINUTES_PER_DAY, int(day_count or 1) * TIMEOUT_MINUTES_PER_DAY))


def reset_stuck_tasks() -> list[UUID]:
    """超时不重入队。独立采集保留部分成功标记，A11 沿用原状态规则。"""
    now = datetime.now(timezone.utc)
    with get_db_session() as session:
        rows = session.scalars(
            select(DownloadTask).where(
                DownloadTask.status == TaskStatus.running,
                DownloadTask.started_at.is_not(None),
            )
        ).all()
        closed: list[UUID] = []
        for task in rows:
            started = task.started_at
            if started is None:
                continue
            if started.tzinfo is None:
                started = started.replace(tzinfo=timezone.utc)
            limit = timedelta(minutes=timeout_minutes_for_days(task.day_count))
            if now - started < limit:
                continue
            linked = (
                session.scalar(
                    select(func.count())
                    .select_from(DownloadDocumentTask)
                    .where(DownloadDocumentTask.task_id == task.id)
                )
                or 0
            )
            task.items_count = max(int(task.items_count or 0), int(linked))
            task.completed_at = now
            task.updated_at = now
            if task.items_count > 0 and task.caller_id == STANDALONE_CALLER_ID:
                task.status = TaskStatus.partial
                task.error_code = "TIMEOUT"
                task.error_message = "执行超时，仅保留已入库数据"
            elif task.items_count > 0:
                task.status = TaskStatus.completed
                task.error_code = None
                task.error_message = None
            else:
                task.status = TaskStatus.failed
                task.error_code = "TIMEOUT"
                task.error_message = "执行超时且未写入任何数据"
            closed.append(task.id)
        if closed:
            session.commit()
        return closed


def claim_next_pending_task() -> Optional[DownloadTask]:
    # Keep legacy queue jobs and desktop profiles isolated even when sharing a DB.
    profile = DownloadTask.request_payload["desktop_profile"].astext
    allowed = profile.is_(None)
    if browser_mode():
        expected = os.environ.get("MDC_PROFILE")
        if not expected:
            raise RuntimeError("未验证本机队列所属账户。")
        allowed = profile == expected
    with get_db_session() as session:
        task = session.scalars(
            select(DownloadTask)
            .where(DownloadTask.status == TaskStatus.pending, allowed)
            .order_by(DownloadTask.created_at.asc())
            .limit(1)
            .with_for_update(skip_locked=True)
        ).first()
        if not task:
            return None
        now = datetime.now(timezone.utc)
        task.status = TaskStatus.running
        # claim 时先占位；真正开采前会再刷 started_at（不含任务间隔等待）
        task.started_at = now
        task.updated_at = now
        task.error_message = None
        task.error_code = None
        session.commit()
        session.refresh(task)
        session.expunge(task)
        return task


def mark_execute_started(task_id: UUID) -> None:
    """任务间隔等待结束后调用：started_at = 真实开采时刻（日志耗时用）。"""
    now = datetime.now(timezone.utc)
    with get_db_session() as session:
        task = session.get(DownloadTask, task_id)
        if not task:
            return
        task.started_at = now
        task.updated_at = now
        session.commit()


def complete_task(task_id: UUID, items_count: int) -> None:
    now = datetime.now(timezone.utc)
    with get_db_session() as session:
        task = session.get(DownloadTask, task_id)
        if not task:
            return
        task.status = TaskStatus.completed
        task.items_count = items_count
        task.completed_at = now
        task.updated_at = now
        session.commit()


def set_items_count(task_id: UUID, items_count: int) -> None:
    now = datetime.now(timezone.utc)
    with get_db_session() as session:
        task = session.get(DownloadTask, task_id)
        if not task:
            return
        task.items_count = items_count
        task.updated_at = now
        session.commit()


def fail_task(
    task_id: UUID,
    error_message: str,
    error_code: str = "ERROR",
    items_count: Optional[int] = None,
) -> None:
    now = datetime.now(timezone.utc)
    with get_db_session() as session:
        task = session.get(DownloadTask, task_id)
        if not task:
            return
        linked = (
            session.scalar(
                select(func.count())
                .select_from(DownloadDocumentTask)
                .where(DownloadDocumentTask.task_id == task_id)
            )
            or 0
        )
        n = max(int(task.items_count or 0), int(linked), int(items_count or 0))
        # 独立采集保留缺口原因，A11 沿用原有的有数据即完成语义。
        if n > 0 and task.caller_id == STANDALONE_CALLER_ID:
            task.status = TaskStatus.partial
            task.error_code = error_code
            task.error_message = error_message[:2000]
        elif n > 0:
            task.status = TaskStatus.completed
            task.error_code = None
            task.error_message = None
        else:
            task.status = TaskStatus.failed
            task.error_code = error_code
            task.error_message = error_message[:2000]
        task.items_count = n
        task.completed_at = now
        task.updated_at = now
        session.commit()


def recover_failed_tasks_with_documents() -> list[UUID]:
    """恢复关联文献数，独立采集的失败任务仍保留部分成功状态。"""
    now = datetime.now(timezone.utc)
    with get_db_session() as session:
        rows = session.execute(
            select(DownloadTask.id, func.count(DownloadDocumentTask.document_id))
            .select_from(DownloadTask)
            .join(DownloadDocumentTask, DownloadDocumentTask.task_id == DownloadTask.id)
            .where(DownloadTask.status == TaskStatus.failed)
            .group_by(DownloadTask.id)
            .having(func.count(DownloadDocumentTask.document_id) > 0)
        ).all()
        recovered: list[UUID] = []
        for task_id, linked in rows:
            task = session.get(DownloadTask, task_id)
            if not task:
                continue
            task.items_count = max(int(task.items_count or 0), int(linked or 0))
            if task.caller_id == STANDALONE_CALLER_ID:
                task.status = TaskStatus.partial
            else:
                task.status = TaskStatus.completed
                task.error_code = None
                task.error_message = None
            task.completed_at = task.completed_at or now
            task.updated_at = now
            recovered.append(task.id)
        if recovered:
            session.commit()
        return recovered


def task_stats() -> dict[str, Any]:
    with get_db_session() as session:
        total = session.scalar(select(func.count()).select_from(DownloadTask)) or 0
        by_status = dict(
            session.execute(
                select(DownloadTask.status, func.count()).group_by(DownloadTask.status)
            ).all()
        )
        return {"total": int(total), "by_status": {k.value if hasattr(k, "value") else k: v for k, v in by_status.items()}}


def daily_cap() -> int:
    return DAILY_CAP


def list_usable_task_ids_for_keyword(keyword_id: str) -> list[UUID]:
    """同一 keywordId 下已完成且有文献的 download 任务 ID。"""
    with get_db_session() as session:
        rows = session.scalars(
            select(DownloadTask.id)
            .where(DownloadTask.status.in_([TaskStatus.completed, TaskStatus.partial, TaskStatus.failed]))
            .where(DownloadTask.items_count > 0)
            .where(DownloadTask.request_payload["keywordId"].astext == keyword_id)
            .order_by(DownloadTask.created_at)
        ).all()
        return list(rows)
