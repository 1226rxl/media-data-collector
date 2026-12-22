"""DownloadDocument 写入与查询（正文按 document_id 全局唯一 + 任务关联表）"""
from datetime import datetime
from typing import Any, Optional
from uuid import UUID

from loguru import logger
from sqlalchemy import Float, Integer, cast, func, select
from sqlalchemy.dialects.postgresql import insert

from db.models import DownloadDocument, DownloadDocumentTask
from db.pg_text import is_unusable_text_error, sanitize_pg_text, sanitize_pg_value
from db.session import get_db_session


def _relevance_order_exprs():
    """与采集侧一致：score 高优先，同 score 时 rank 小优先，再退回发布时间。"""
    score = cast(DownloadDocument.raw_payload["relevance_score"].astext, Float)
    rank = cast(DownloadDocument.raw_payload["relevance_rank"].astext, Integer)
    return (
        score.desc().nulls_last(),
        rank.asc().nulls_last(),
        DownloadDocument.published_at.desc().nulls_last(),
        DownloadDocument.id.desc(),
    )


_UPSERT_CHUNK = 500
_INSERT_FIELDS = (
    "document_id",
    "published_at",
    "url",
    "title",
    "content",
    "source",
    "author_name",
    "language",
    "country",
    "sentiment",
    "reach",
    "match_keywords",
    "raw_payload",
)
_UPDATE_FIELDS = tuple(f for f in _INSERT_FIELDS if f != "document_id")


def _parse_published_at(raw: Any) -> Optional[datetime]:
    if not raw or not isinstance(raw, str):
        return None
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None


def _clip(value: Any, limit: int) -> Optional[str]:
    if value is None or value == "":
        return None
    text = sanitize_pg_text(str(value))
    return text[:limit] or None


def _map_item(item: dict[str, Any]) -> dict[str, Any]:
    item = sanitize_pg_value(item)
    if not isinstance(item, dict):
        raise ValueError("文献不是对象")
    document_id = sanitize_pg_text(str(item.get("document_id") or item.get("id") or ""))[:128]
    if not document_id:
        raise ValueError("缺少 document_id")

    reach_raw = item.get("reach")
    reach = None
    if isinstance(reach_raw, (int, float)):
        reach = int(reach_raw)
    elif isinstance(reach_raw, str) and reach_raw.isdigit():
        reach = int(reach_raw)

    return {
        "document_id": document_id,
        "published_at": _parse_published_at(item.get("published_at")),
        "url": sanitize_pg_text(str(item["url"])) if item.get("url") else None,
        "title": sanitize_pg_text(str(item.get("title") or item.get("headline") or "")) or None,
        "content": sanitize_pg_text(
            str(item.get("full_content") or item.get("content") or item.get("body") or "")
        )
        or None,
        "source": _clip(item.get("source") or item.get("media_type") or "", 256),
        "author_name": _clip(item.get("author_name") or item.get("author") or "", 256),
        "language": _clip(item.get("language"), 16),
        "country": _clip(item.get("country"), 8),
        "sentiment": _clip(item.get("sentiment"), 16),
        "reach": reach,
        "match_keywords": sanitize_pg_text(str(item["keywords"])) if item.get("keywords") else None,
        "raw_payload": item,
    }


def _dedupe_mapped_items(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """同一批内按 document_id 去重，避免 flush 时撞唯一约束。"""
    seen: set[str] = set()
    out: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        try:
            mapped = _map_item(item)
        except Exception as exc:
            logger.warning(f"跳过无法映射的文献: {exc}")
            continue
        doc_id = mapped["document_id"]
        if not doc_id or doc_id in seen:
            continue
        seen.add(doc_id)
        out.append(mapped)
    return out


def upsert_documents(task_id: UUID, items: list[dict[str, Any]]) -> int:
    """正文按 document_id upsert；同时写入 task 关联。返回本批处理条数。"""
    if not items:
        return 0
    mapped_items = _dedupe_mapped_items(items)
    if not mapped_items:
        return 0

    doc_table = DownloadDocument.__table__
    link_table = DownloadDocumentTask.__table__
    try:
        with get_db_session() as session:
            written = 0
            for offset in range(0, len(mapped_items), _UPSERT_CHUNK):
                chunk = mapped_items[offset : offset + _UPSERT_CHUNK]
                written += _execute_upsert_chunk(session, task_id, chunk, doc_table, link_table)
            session.commit()
        return written
    except Exception as exc:
        if not is_unusable_text_error(exc) and "DataError" not in type(exc).__name__:
            raise
        logger.warning(f"整批入库失败，改为逐条写入 task={task_id}: {exc}")
        return _upsert_chunk_one_by_one(task_id, mapped_items, doc_table, link_table)


def _execute_upsert_chunk(session, task_id: UUID, chunk: list[dict[str, Any]], doc_table, link_table) -> int:
    doc_rows = [{k: row[k] for k in _INSERT_FIELDS} for row in chunk]
    doc_stmt = insert(doc_table).values(doc_rows)
    doc_stmt = doc_stmt.on_conflict_do_update(
        index_elements=["document_id"],
        set_={field: getattr(doc_stmt.excluded, field) for field in _UPDATE_FIELDS},
    )
    session.execute(doc_stmt)

    link_rows = [{"task_id": task_id, "document_id": row["document_id"]} for row in chunk]
    link_stmt = insert(link_table).values(link_rows)
    link_stmt = link_stmt.on_conflict_do_nothing(
        index_elements=["task_id", "document_id"],
    )
    session.execute(link_stmt)
    return len(chunk)


def _upsert_chunk_one_by_one(
    task_id: UUID,
    chunk: list[dict[str, Any]],
    doc_table,
    link_table,
) -> int:
    written = 0
    for row in chunk:
        try:
            with get_db_session() as session:
                _execute_upsert_chunk(session, task_id, [row], doc_table, link_table)
                session.commit()
            written += 1
        except Exception as exc:
            logger.warning(
                f"跳过无法入库的文献 document_id={row.get('document_id')}: {exc}"
            )
    return written


def count_documents_for_task(task_id: UUID) -> int:
    with get_db_session() as session:
        return int(
            session.scalar(
                select(func.count())
                .select_from(DownloadDocumentTask)
                .where(DownloadDocumentTask.task_id == task_id)
            )
            or 0
        )


def count_documents_for_tasks(task_ids: list[UUID]) -> int:
    """多任务并集篇数（关联表上 DISTINCT document_id，成本远低于正文表去重）。"""
    ids = [tid for tid in task_ids if tid is not None]
    if not ids:
        return 0
    with get_db_session() as session:
        return int(
            session.scalar(
                select(func.count(func.distinct(DownloadDocumentTask.document_id))).where(
                    DownloadDocumentTask.task_id.in_(ids)
                )
            )
            or 0
        )


def list_documents_by_task(
    task_id: UUID,
    *,
    offset: int = 0,
    limit: int = 50,
) -> tuple[list[DownloadDocument], int]:
    return list_documents_by_tasks([task_id], offset=offset, limit=limit)


def list_documents_by_tasks(
    task_ids: list[UUID],
    *,
    offset: int = 0,
    limit: int = 50,
    published_from: Optional[datetime] = None,
    published_to: Optional[datetime] = None,
    language: Optional[str] = None,
    country: Optional[str] = None,
    media_type: Optional[str] = None,
    source: Optional[str] = None,
    sort_by: str = "reach",
) -> tuple[list[DownloadDocument], int]:
    """按任务关联查正文；多任务时自然按 document_id 并集（关联表去重）。"""
    ids = [tid for tid in task_ids if tid is not None]
    if not ids:
        return [], 0

    media_types = [p.strip() for p in (media_type or "").split(",") if p.strip()]
    payload_media = DownloadDocument.raw_payload["media_type"].astext
    in_tasks = (
        select(DownloadDocumentTask.id)
        .where(
            DownloadDocumentTask.document_id == DownloadDocument.document_id,
            DownloadDocumentTask.task_id.in_(ids),
        )
        .exists()
    )

    with get_db_session() as session:
        q = select(DownloadDocument).where(in_tasks)
        count_q = select(func.count()).select_from(DownloadDocument).where(in_tasks)

        if published_from:
            q = q.where(DownloadDocument.published_at >= published_from)
            count_q = count_q.where(DownloadDocument.published_at >= published_from)
        if published_to:
            q = q.where(DownloadDocument.published_at <= published_to)
            count_q = count_q.where(DownloadDocument.published_at <= published_to)
        if language:
            q = q.where(DownloadDocument.language == language)
            count_q = count_q.where(DownloadDocument.language == language)
        if country:
            q = q.where(DownloadDocument.country == country)
            count_q = count_q.where(DownloadDocument.country == country)
        if media_types:
            q = q.where(payload_media.in_(media_types))
            count_q = count_q.where(payload_media.in_(media_types))
        if source:
            q = q.where(DownloadDocument.source == source)
            count_q = count_q.where(DownloadDocument.source == source)

        total = session.scalar(count_q) or 0

        if sort_by == "published_at":
            order = (DownloadDocument.published_at.desc().nulls_last(), DownloadDocument.id.desc())
        elif sort_by == "relevance":
            order = _relevance_order_exprs()
        else:
            order = (
                DownloadDocument.reach.desc().nulls_last(),
                DownloadDocument.published_at.desc().nulls_last(),
                DownloadDocument.id.desc(),
            )

        rows = session.scalars(q.order_by(*order).offset(offset).limit(limit)).all()
        return list(rows), int(total)


def count_documents_by_media_type(task_ids: list[UUID]) -> list[tuple[str, int]]:
    ids = [tid for tid in task_ids if tid is not None]
    if not ids:
        return []

    in_tasks = (
        select(DownloadDocumentTask.id)
        .where(
            DownloadDocumentTask.document_id == DownloadDocument.document_id,
            DownloadDocumentTask.task_id.in_(ids),
        )
        .exists()
    )
    media_expr = DownloadDocument.raw_payload["media_type"].astext

    with get_db_session() as session:
        rows = session.execute(
            select(media_expr.label("media_type"), func.count().label("n"))
            .where(in_tasks)
            .group_by(media_expr)
            .order_by(func.count().desc())
        ).all()
        return [(str(r.media_type or ""), int(r.n)) for r in rows]


def get_document(doc_id: int) -> Optional[DownloadDocument]:
    with get_db_session() as session:
        return session.get(DownloadDocument, doc_id)


def get_any_task_id_for_document(document_id: str) -> Optional[UUID]:
    with get_db_session() as session:
        return session.scalar(
            select(DownloadDocumentTask.task_id)
            .where(DownloadDocumentTask.document_id == document_id)
            .order_by(DownloadDocumentTask.id.desc())
            .limit(1)
        )


def list_documents(
    *,
    task_id: Optional[UUID] = None,
    task_ids: Optional[list[UUID]] = None,
    published_from: Optional[datetime] = None,
    published_to: Optional[datetime] = None,
    offset: int = 0,
    limit: int = 50,
) -> tuple[list[DownloadDocument], int]:
    ids: list[UUID] = []
    if task_ids:
        ids.extend(task_ids)
    if task_id and task_id not in ids:
        ids.append(task_id)

    if ids and published_from is None and published_to is None:
        return list_documents_by_tasks(ids, offset=offset, limit=limit)

    with get_db_session() as session:
        q = select(DownloadDocument)
        count_q = select(func.count()).select_from(DownloadDocument)
        if ids:
            linked = (
                select(DownloadDocumentTask.document_id)
                .where(DownloadDocumentTask.task_id.in_(ids))
                .distinct()
            )
            q = q.where(DownloadDocument.document_id.in_(linked))
            count_q = select(func.count()).select_from(DownloadDocument).where(
                DownloadDocument.document_id.in_(linked)
            )
        if published_from:
            q = q.where(DownloadDocument.published_at >= published_from)
            count_q = count_q.where(DownloadDocument.published_at >= published_from)
        if published_to:
            q = q.where(DownloadDocument.published_at <= published_to)
            count_q = count_q.where(DownloadDocument.published_at <= published_to)
        total = session.scalar(count_q) or 0
        rows = session.scalars(
            q.order_by(*_relevance_order_exprs()).offset(offset).limit(limit)
        ).all()
        return list(rows), int(total)


def document_stats_by_month() -> list[dict[str, Any]]:
    with get_db_session() as session:
        month = func.date_trunc("month", DownloadDocument.published_at)
        rows = session.execute(
            select(month, func.count())
            .where(DownloadDocument.published_at.is_not(None))
            .group_by(month)
            .order_by(month.desc())
        ).all()
        return [{"month": m.isoformat() if m else None, "count": c} for m, c in rows]
