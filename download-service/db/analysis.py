"""A11 关键词级分析聚合与快照"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Optional
from uuid import UUID

from sqlalchemy import Date, cast, func, literal, select
from sqlalchemy.dialects.postgresql import insert

from db.models import AnalysisSnapshot, DownloadDocument, DownloadDocumentTask, DownloadTask, TaskStatus
from db.session import get_db_session


@dataclass(frozen=True)
class AnalysisParams:
    published_from: Optional[datetime] = None
    published_to: Optional[datetime] = None
    language: Optional[str] = None
    granularity: str = "day"

    def params_hash(self) -> str:
        raw = {
            "from": self.published_from.isoformat() if self.published_from else None,
            "to": self.published_to.isoformat() if self.published_to else None,
            "language": self.language or None,
            "granularity": self.granularity or "day",
        }
        digest = hashlib.sha256(json.dumps(raw, sort_keys=True).encode()).hexdigest()
        return digest[:16]


def task_ids_key(task_ids: list[UUID]) -> str:
    return ",".join(sorted(str(t) for t in task_ids))


def _media_type_expr():
    return func.coalesce(
        DownloadDocument.raw_payload["media_type"].astext,
        DownloadDocument.source,
        "unknown",
    )


def url_host_key(url: str | None) -> str | None:
    """Normalize a document URL to hostname with www. stripped."""
    if not url or not str(url).strip():
        return None
    raw = str(url).strip()
    try:
        from urllib.parse import urlparse

        parsed = urlparse(raw if "://" in raw else f"https://{raw}")
        host = (parsed.hostname or "").lower().strip(".")
    except Exception:
        return None
    if host.startswith("www."):
        host = host[4:]
    return host or None


def _source_site_expr():
    """Group 主体排行 by URL host (fallback: raw source / unknown)."""
    host = func.lower(
        func.regexp_replace(
            func.regexp_replace(
                func.regexp_replace(
                    func.coalesce(DownloadDocument.url, ""),
                    r"^.*://",
                    "",
                ),
                r"[:/?#].*$",
                "",
            ),
            r"^www\.",
            "",
        )
    )
    return func.coalesce(
        func.nullif(host, ""),
        func.nullif(DownloadDocument.source, ""),
        literal("unknown"),
    )


def _linked_document_ids_subquery(task_ids: list[UUID]):
    return (
        select(DownloadDocumentTask.document_id)
        .where(DownloadDocumentTask.task_id.in_(task_ids))
        .distinct()
        .subquery()
    )


def _base_doc_query(task_ids: list[UUID], params: AnalysisParams):
    linked = _linked_document_ids_subquery(task_ids)
    q = select(DownloadDocument).where(DownloadDocument.document_id.in_(select(linked.c.document_id)))
    if params.published_from:
        q = q.where(DownloadDocument.published_at >= params.published_from)
    if params.published_to:
        q = q.where(DownloadDocument.published_at <= params.published_to)
    if params.language:
        q = q.where(DownloadDocument.language == params.language)
    return q


def _count_documents(task_ids: list[UUID], params: AnalysisParams) -> int:
    if not task_ids:
        return 0
    linked = _linked_document_ids_subquery(task_ids)
    with get_db_session() as session:
        q = select(func.count()).select_from(DownloadDocument).where(
            DownloadDocument.document_id.in_(select(linked.c.document_id))
        )
        if params.published_from:
            q = q.where(DownloadDocument.published_at >= params.published_from)
        if params.published_to:
            q = q.where(DownloadDocument.published_at <= params.published_to)
        if params.language:
            q = q.where(DownloadDocument.language == params.language)
        return int(session.scalar(q) or 0)


def compute_summary(task_ids: list[UUID], params: AnalysisParams) -> dict[str, Any]:
    if not task_ids:
        return {
            "document_count": 0,
            "task_count": 0,
            "date_range": None,
            "field_coverage": {},
            "batch_markers": [],
            "dominant_country": None,
            "reaction_lag_eligible": False,
        }

    linked = _linked_document_ids_subquery(task_ids)
    doc_filter = DownloadDocument.document_id.in_(select(linked.c.document_id))
    with get_db_session() as session:
        base = select(DownloadDocument).where(doc_filter)
        if params.published_from:
            base = base.where(DownloadDocument.published_at >= params.published_from)
        if params.published_to:
            base = base.where(DownloadDocument.published_at <= params.published_to)
        if params.language:
            base = base.where(DownloadDocument.language == params.language)

        sub = base.subquery()
        total = int(session.scalar(select(func.count()).select_from(sub)) or 0)

        min_pub, max_pub = session.execute(
            select(func.min(sub.c.published_at), func.max(sub.c.published_at)).select_from(sub)
        ).one()

        def coverage(col, *, numeric: bool = False) -> dict[str, Any]:
            q = select(func.count()).select_from(sub).where(col.is_not(None))
            if numeric:
                q = q.where(col > 0)
            else:
                q = q.where(col != "")
            filled = int(session.scalar(q) or 0)
            pct = round(100.0 * filled / total, 1) if total else 0.0
            return {"filled": filled, "total": total, "pct": pct}

        country_rows = session.execute(
            select(sub.c.country, func.count())
            .where(sub.c.country.is_not(None))
            .where(sub.c.country != "")
            .group_by(sub.c.country)
            .order_by(func.count().desc())
            .limit(1)
        ).all()
        dominant = None
        if country_rows and total:
            c_country, c_count = country_rows[0]
            dominant = {"country": c_country, "pct": round(100.0 * c_count / total, 1)}

        non_dom = session.execute(
            select(sub.c.country, func.count())
            .where(sub.c.country.is_not(None))
            .where(sub.c.country != "")
            .group_by(sub.c.country)
            .order_by(func.count().desc())
        ).all()
        reaction_eligible = False
        if non_dom and total:
            top_country, top_count = non_dom[0]
            others = [(c, n) for c, n in non_dom if c != top_country and n >= 10]
            reaction_eligible = len(others) >= 3

        tasks = session.scalars(
            select(DownloadTask).where(DownloadTask.id.in_(task_ids)).order_by(DownloadTask.created_at)
        ).all()
        batch_markers = [
            {
                "task_id": str(t.id),
                "at": t.created_at.isoformat() if t.created_at else None,
                "items_count": t.items_count,
            }
            for t in tasks
        ]

    return {
        "document_count": total,
        "task_count": len(task_ids),
        "date_range": {
            "min": min_pub.isoformat() if min_pub else None,
            "max": max_pub.isoformat() if max_pub else None,
        },
        "field_coverage": {
            "country": coverage(sub.c.country),
            "reach": coverage(sub.c.reach, numeric=True),
            "sentiment": coverage(sub.c.sentiment),
            "language": coverage(sub.c.language),
        },
        "batch_markers": batch_markers,
        "dominant_country": dominant,
        "reaction_lag_eligible": reaction_eligible,
    }


def compute_timeline(task_ids: list[UUID], params: AnalysisParams) -> dict[str, Any]:
    if not task_ids:
        return {"granularity": params.granularity, "buckets": []}

    linked = _linked_document_ids_subquery(task_ids)
    bucket = func.date_trunc(params.granularity, DownloadDocument.published_at)
    with get_db_session() as session:
        q = (
            select(
                bucket.label("bucket"),
                func.count().label("count"),
                func.coalesce(func.sum(DownloadDocument.reach), 0).label("reach_sum"),
            )
            .where(DownloadDocument.document_id.in_(select(linked.c.document_id)))
            .where(DownloadDocument.published_at.is_not(None))
        )
        if params.published_from:
            q = q.where(DownloadDocument.published_at >= params.published_from)
        if params.published_to:
            q = q.where(DownloadDocument.published_at <= params.published_to)
        if params.language:
            q = q.where(DownloadDocument.language == params.language)
        rows = session.execute(q.group_by(bucket).order_by(bucket)).all()

    buckets = []
    for b, count, reach_sum in rows:
        if b is None:
            continue
        date_str = b.date().isoformat() if hasattr(b, "date") else str(b)[:10]
        buckets.append({"date": date_str, "count": int(count), "reach_sum": int(reach_sum or 0)})
    return {"granularity": params.granularity, "buckets": buckets}


# 图表可读性约 8～12 条；过大的 daily_by_source 会撑爆分析页 RSC
SOURCE_DAILY_HOST_LIMIT = 12
OTHERS_SOURCE_KEY = "__others__"


def bucket_daily_by_source(
    rows: list[tuple[Any, Any, Any]],
    top_hosts: set[str],
    others_key: str = OTHERS_SOURCE_KEY,
) -> list[dict[str, Any]]:
    """Keep top hosts as-is; fold the rest into one 其他 bucket per day."""
    acc: dict[tuple[str, str], int] = {}
    for day, host, count in rows:
        if day is None:
            continue
        date_str = day.date().isoformat() if hasattr(day, "date") else str(day)[:10]
        key = host if host in top_hosts else others_key
        acc[(date_str, key)] = acc.get((date_str, key), 0) + int(count)
    return [
        {"date": date, "source": key, "count": n}
        for (date, key), n in sorted(acc.items())
    ]


def compute_platforms(task_ids: list[UUID], params: AnalysisParams) -> dict[str, Any]:
    if not task_ids:
        return {"totals": [], "daily": [], "daily_by_source": []}

    linked = _linked_document_ids_subquery(task_ids)
    media = _media_type_expr()
    site = _source_site_expr()
    with get_db_session() as session:
        totals_q = (
            select(
                media.label("media_type"),
                func.count().label("count"),
                func.coalesce(func.sum(DownloadDocument.reach), 0).label("reach_sum"),
            )
            .where(DownloadDocument.document_id.in_(select(linked.c.document_id)))
        )
        if params.published_from:
            totals_q = totals_q.where(DownloadDocument.published_at >= params.published_from)
        if params.published_to:
            totals_q = totals_q.where(DownloadDocument.published_at <= params.published_to)
        if params.language:
            totals_q = totals_q.where(DownloadDocument.language == params.language)
        totals = [
            {"media_type": mt or "unknown", "count": int(c), "reach_sum": int(r or 0)}
            for mt, c, r in session.execute(
                totals_q.group_by(media).order_by(func.count().desc()).limit(10)
            ).all()
        ]

        day = func.date_trunc("day", DownloadDocument.published_at)
        daily_q = (
            select(
                day.label("day"),
                media.label("media_type"),
                func.count().label("count"),
            )
            .where(DownloadDocument.document_id.in_(select(linked.c.document_id)))
            .where(DownloadDocument.published_at.is_not(None))
        )
        if params.published_from:
            daily_q = daily_q.where(DownloadDocument.published_at >= params.published_from)
        if params.published_to:
            daily_q = daily_q.where(DownloadDocument.published_at <= params.published_to)
        if params.language:
            daily_q = daily_q.where(DownloadDocument.language == params.language)
        daily = []
        for d, mt, c in session.execute(daily_q.group_by(day, media).order_by(day)).all():
            if d is None:
                continue
            daily.append(
                {
                    "date": d.date().isoformat() if hasattr(d, "date") else str(d)[:10],
                    "media_type": mt or "unknown",
                    "count": int(c),
                }
            )

        top_q = (
            select(site)
            .where(DownloadDocument.document_id.in_(select(linked.c.document_id)))
            .group_by(site)
            .order_by(func.count().desc())
            .limit(SOURCE_DAILY_HOST_LIMIT)
        )
        if params.published_from:
            top_q = top_q.where(DownloadDocument.published_at >= params.published_from)
        if params.published_to:
            top_q = top_q.where(DownloadDocument.published_at <= params.published_to)
        if params.language:
            top_q = top_q.where(DownloadDocument.language == params.language)
        top_hosts = {h for h, in session.execute(top_q).all() if h}

        source_daily_q = (
            select(
                day.label("day"),
                site.label("source"),
                func.count().label("count"),
            )
            .where(DownloadDocument.document_id.in_(select(linked.c.document_id)))
            .where(DownloadDocument.published_at.is_not(None))
        )
        if params.published_from:
            source_daily_q = source_daily_q.where(DownloadDocument.published_at >= params.published_from)
        if params.published_to:
            source_daily_q = source_daily_q.where(DownloadDocument.published_at <= params.published_to)
        if params.language:
            source_daily_q = source_daily_q.where(DownloadDocument.language == params.language)
        daily_by_source = bucket_daily_by_source(
            session.execute(source_daily_q.group_by(day, site).order_by(day)).all(),
            top_hosts,
        )

    return {"totals": totals, "daily": daily, "daily_by_source": daily_by_source}


def compute_countries(task_ids: list[UUID], params: AnalysisParams) -> dict[str, Any]:
    if not task_ids:
        return {"items": [], "reaction_lag": [], "note": "country 为来源国家及地区字段，非议题讨论对象"}

    linked = _linked_document_ids_subquery(task_ids)
    with get_db_session() as session:
        q = (
            select(
                DownloadDocument.country,
                func.count().label("count"),
                func.coalesce(func.sum(DownloadDocument.reach), 0).label("reach_sum"),
                func.min(DownloadDocument.published_at).label("first_at"),
            )
            .where(DownloadDocument.document_id.in_(select(linked.c.document_id)))
            .where(DownloadDocument.country.is_not(None))
            .where(DownloadDocument.country != "")
        )
        if params.published_from:
            q = q.where(DownloadDocument.published_at >= params.published_from)
        if params.published_to:
            q = q.where(DownloadDocument.published_at <= params.published_to)
        if params.language:
            q = q.where(DownloadDocument.language == params.language)
        rows = session.execute(q.group_by(DownloadDocument.country).order_by(func.count().desc())).all()

    items = [
        {"country": c, "count": int(n), "reach_sum": int(r or 0)}
        for c, n, r, _ in rows[:15]
    ]

    reaction_lag: list[dict[str, Any]] = []
    if rows:
        top_country = rows[0][0]
        total = sum(r[1] for r in rows)
        others = [(c, n, r, first) for c, n, r, first in rows if c != top_country and n >= 10]
        if len(others) >= 3:
            for c, n, r, first_at in others[:15]:
                peak_day = _country_peak_day(task_ids, c, params)
                reaction_lag.append(
                    {
                        "country": c,
                        "count": int(n),
                        "first_at": first_at.isoformat() if first_at else None,
                        "peak_date": peak_day,
                    }
                )

    return {
        "items": items,
        "reaction_lag": reaction_lag,
        "note": "country 为来源国家及地区字段，非议题讨论对象",
    }


def _country_peak_day(task_ids: list[UUID], country: str, params: AnalysisParams) -> Optional[str]:
    linked = _linked_document_ids_subquery(task_ids)
    day = cast(DownloadDocument.published_at, Date)
    with get_db_session() as session:
        row = session.execute(
            select(day, func.count())
            .where(DownloadDocument.document_id.in_(select(linked.c.document_id)))
            .where(DownloadDocument.country == country)
            .where(DownloadDocument.published_at.is_not(None))
            .group_by(day)
            .order_by(func.count().desc())
            .limit(1)
        ).first()
    if not row or row[0] is None:
        return None
    return row[0].isoformat() if hasattr(row[0], "isoformat") else str(row[0])


def compute_actors(task_ids: list[UUID], params: AnalysisParams) -> dict[str, Any]:
    if not task_ids:
        return {
            "by_source": [],
            "by_author": [],
            "by_source_total": 0,
            "by_author_total": 0,
        }

    linked = _linked_document_ids_subquery(task_ids)

    def _top_group(col, limit: int = 20) -> tuple[list[dict[str, Any]], int]:
        with get_db_session() as session:
            filters = [
                DownloadDocument.document_id.in_(select(linked.c.document_id)),
                col.is_not(None),
                col != "",
            ]
            if params.published_from:
                filters.append(DownloadDocument.published_at >= params.published_from)
            if params.published_to:
                filters.append(DownloadDocument.published_at <= params.published_to)
            if params.language:
                filters.append(DownloadDocument.language == params.language)

            total = int(session.scalar(select(func.count(func.distinct(col))).where(*filters)) or 0)
            rows = session.execute(
                select(
                    col.label("name"),
                    func.count().label("count"),
                    func.coalesce(func.sum(DownloadDocument.reach), 0).label("reach_sum"),
                )
                .where(*filters)
                .group_by(col)
                .order_by(func.count().desc())
                .limit(limit)
            ).all()
        items = [{"name": n or "unknown", "count": int(c), "reach_sum": int(r or 0)} for n, c, r in rows]
        return items, total

    by_source, source_total = _top_group(_source_site_expr(), limit=40)
    by_author, author_total = _top_group(DownloadDocument.author_name)
    return {
        "by_source": by_source,
        "by_author": by_author,
        "by_source_total": source_total,
        "by_author_total": author_total,
    }


def map_sentiment_by_country(
    grouped_rows: list[tuple[Any, Any, Any]],
) -> list[dict[str, Any]]:
    """按来源国家及地区汇总情感。必须保留篇数最多的来源，不得套用反应时间差的剔除逻辑。"""
    out: list[dict[str, Any]] = []
    for country, sentiment, n in grouped_rows:
        code = (str(country).strip() if country else "") or "unknown"
        out.append({"country": code, "sentiment": sentiment, "count": int(n)})
    return out


def compute_sentiment(task_ids: list[UUID], params: AnalysisParams) -> dict[str, Any]:
    if not task_ids:
        return {"overall": [], "by_media_type": [], "by_country": [], "daily": []}

    linked = _linked_document_ids_subquery(task_ids)
    media = _media_type_expr()

    with get_db_session() as session:
        def _sentiment_groups(*group_cols):
            q = (
                select(
                    *group_cols,
                    func.count().label("count"),
                )
                .where(DownloadDocument.document_id.in_(select(linked.c.document_id)))
                .where(DownloadDocument.sentiment.is_not(None))
                .where(DownloadDocument.sentiment != "")
            )
            if params.published_from:
                q = q.where(DownloadDocument.published_at >= params.published_from)
            if params.published_to:
                q = q.where(DownloadDocument.published_at <= params.published_to)
            if params.language:
                q = q.where(DownloadDocument.language == params.language)
            return session.execute(q.group_by(*group_cols).order_by(func.count().desc())).all()

        overall = [
            {"sentiment": s, "count": int(c)}
            for s, c in _sentiment_groups(DownloadDocument.sentiment)
        ]
        by_media = [
            {"media_type": mt or "unknown", "sentiment": s, "count": int(c)}
            for mt, s, c in _sentiment_groups(media, DownloadDocument.sentiment)
        ]
        by_country = map_sentiment_by_country(
            _sentiment_groups(DownloadDocument.country, DownloadDocument.sentiment)
        )
        day = func.date_trunc("day", DownloadDocument.published_at)
        daily = []
        for bucket, sentiment, count in _sentiment_groups(day, DownloadDocument.sentiment):
            if bucket is None or not sentiment:
                continue
            date_str = bucket.date().isoformat() if hasattr(bucket, "date") else str(bucket)[:10]
            daily.append({"date": date_str, "sentiment": sentiment, "count": int(count)})

    return {
        "overall": overall,
        "by_media_type": by_media,
        "by_country": by_country,
        "daily": daily,
    }


def compute_key_objects(task_ids: list[UUID], params: AnalysisParams) -> dict[str, Any]:
    """关键贴文、账号、节点。快照含下载所需 id，HTTP 返回前再裁剪。"""
    from db.key_objects import PRECOMPUTE_LIMIT, assemble_key_objects, engagement_from_raw

    if not task_ids:
        return assemble_key_objects([])

    raw = DownloadDocument.raw_payload
    linked = _linked_document_ids_subquery(task_ids)
    def raw_text(key: str):
        return raw[key].astext.label(key)

    selected = select(
        DownloadDocument.document_id,
        DownloadDocument.title,
        DownloadDocument.content,
        DownloadDocument.url,
        DownloadDocument.source,
        DownloadDocument.author_name,
        DownloadDocument.published_at,
        DownloadDocument.reach,
        raw_text("author_handle"),
        raw_text("media_type"),
        raw_text("information_type"),
        raw_text("discussion_type"),
        raw_text("source_url"),
        raw_text("parent_url"),
        raw_text("parent_document_id"),
        raw_text("parent_id"),
        raw_text("in_reply_to_status_id"),
        raw_text("in_reply_to"),
        raw_text("thread_id"),
        raw_text("quoted_status_id"),
        raw_text("tw_retweets"),
        raw_text("tw_likes"),
        raw_text("tw_replies"),
        raw_text("fb_likes"),
        raw_text("fb_shares"),
        raw_text("fb_post_reactions"),
    ).where(DownloadDocument.document_id.in_(select(linked.c.document_id)))
    if params.published_from:
        selected = selected.where(DownloadDocument.published_at >= params.published_from)
    if params.published_to:
        selected = selected.where(DownloadDocument.published_at <= params.published_to)
    if params.language:
        selected = selected.where(DownloadDocument.language == params.language)

    records: list[dict[str, Any]] = []
    with get_db_session() as session:
        for row in session.execute(selected).yield_per(1000):
            media_type = (row.media_type or "").strip().lower()
            engagement_raw = {
                "tw_retweets": row.tw_retweets,
                "tw_likes": row.tw_likes,
                "tw_replies": row.tw_replies,
                "fb_likes": row.fb_likes,
                "fb_shares": row.fb_shares,
                "fb_post_reactions": row.fb_post_reactions,
            }
            published = row.published_at
            records.append(
                {
                    "document_id": row.document_id,
                    "title": row.title or "",
                    "content": row.content or "",
                    "url": row.url or "",
                    "source": row.source or "",
                    "author_name": row.author_name or "",
                    "published_at": published.isoformat() if published is not None else "",
                    "reach": None if row.reach is None else int(row.reach),
                    "author_handle": row.author_handle or "",
                    "media_type": media_type,
                    "information_type": row.information_type or "",
                    "discussion_type": row.discussion_type or "",
                    "source_url": row.source_url or "",
                    "parent_url": row.parent_url or "",
                    "parent_document_id": row.parent_document_id or "",
                    "parent_id": row.parent_id or "",
                    "in_reply_to_status_id": row.in_reply_to_status_id or "",
                    "in_reply_to": row.in_reply_to or "",
                    "thread_id": row.thread_id or "",
                    "quoted_status_id": row.quoted_status_id or "",
                    "engagement": engagement_from_raw(media_type, engagement_raw),
                }
            )
    payload = assemble_key_objects(records)
    payload["precompute_limit"] = PRECOMPUTE_LIMIT
    return payload


def load_document_export_fields(document_ids: list[str]) -> dict[str, dict[str, str]]:
    """按 document_id 取导出列。缺失的 id 不出现。"""
    if not document_ids:
        return {}
    found: dict[str, dict[str, str]] = {}
    with get_db_session() as session:
        rows = session.execute(
            select(
                DownloadDocument.document_id,
                DownloadDocument.title,
                DownloadDocument.content,
                DownloadDocument.url,
                DownloadDocument.source,
                DownloadDocument.author_name,
                DownloadDocument.published_at,
                DownloadDocument.country,
                DownloadDocument.language,
            ).where(DownloadDocument.document_id.in_(document_ids))
        ).all()
    for row in rows:
        published = row[6]
        found[str(row[0])] = {
            "标题": row[1] or "",
            "正文": (row[2] or "")[:2000],
            "URL": row[3] or "",
            "来源": row[4] or "",
            "作者": row[5] or "",
            "发布时间": published.isoformat() if published is not None else "",
            "国家": row[7] or "",
            "语言": row[8] or "",
        }
    return found


METRIC_COMPUTERS = {
    "summary": compute_summary,
    "timeline": compute_timeline,
    "platforms": compute_platforms,
    "countries": compute_countries,
    "actors": compute_actors,
    "sentiment": compute_sentiment,
    "key_objects": compute_key_objects,
}


def get_snapshot(
    keyword_id: str,
    metric: str,
    params: AnalysisParams,
) -> Optional[AnalysisSnapshot]:
    ph = params.params_hash()
    with get_db_session() as session:
        return session.scalar(
            select(AnalysisSnapshot).where(
                AnalysisSnapshot.scope_type == "keyword",
                AnalysisSnapshot.scope_key == keyword_id,
                AnalysisSnapshot.metric == metric,
                AnalysisSnapshot.params_hash == ph,
            )
        )


def upsert_snapshot(
    keyword_id: str,
    metric: str,
    params: AnalysisParams,
    payload: dict[str, Any],
    task_ids: list[UUID],
) -> None:
    ph = params.params_hash()
    doc_count = payload.get("document_count") if metric == "summary" else _count_documents(task_ids, params)
    if metric == "summary" and isinstance(payload.get("document_count"), int):
        doc_count = payload["document_count"]

    row = {
        "scope_type": "keyword",
        "scope_key": keyword_id,
        "metric": metric,
        "params_hash": ph,
        "payload": payload,
        "source_task_ids": task_ids_key(task_ids),
        "document_count": int(doc_count),
        "computed_at": datetime.now(timezone.utc),
        "expires_at": None,
    }
    table = AnalysisSnapshot.__table__
    stmt = insert(table).values(row)
    stmt = stmt.on_conflict_do_update(
        index_elements=["scope_type", "scope_key", "metric", "params_hash"],
        set_={
            "payload": stmt.excluded.payload,
            "source_task_ids": stmt.excluded.source_task_ids,
            "document_count": stmt.excluded.document_count,
            "computed_at": stmt.excluded.computed_at,
            "expires_at": stmt.excluded.expires_at,
        },
    )
    with get_db_session() as session:
        session.execute(stmt)
        session.commit()


def slim_platforms_payload(payload: dict[str, Any], *, include_daily_by_source: bool) -> dict[str, Any]:
    """默认不把 daily_by_source 回给客户端；快照里仍可保留完整字段。"""
    if include_daily_by_source or not isinstance(payload, dict):
        return payload
    if "daily_by_source" not in payload:
        return payload
    slim = dict(payload)
    slim.pop("daily_by_source", None)
    return slim


def refresh_snapshots(
    keyword_id: str,
    task_ids: list[UUID],
    params: Optional[AnalysisParams] = None,
    metrics: Optional[list[str]] = None,
) -> int:
    """重算并写入指定（或全部）metric 快照。返回写入 metric 数。"""
    p = params or AnalysisParams()
    names = list(METRIC_COMPUTERS.keys()) if not metrics else metrics
    written = 0
    for metric in names:
        fn = METRIC_COMPUTERS.get(metric)
        if fn is None:
            continue
        payload = fn(task_ids, p)
        upsert_snapshot(keyword_id, metric, p, payload, task_ids)
        written += 1
    return written


def refresh_all_snapshots(keyword_id: str, task_ids: list[UUID], params: Optional[AnalysisParams] = None) -> int:
    """重算并写入全部 metric 快照。返回写入 metric 数。"""
    return refresh_snapshots(keyword_id, task_ids, params)


def get_or_compute_metric(
    keyword_id: str,
    metric: str,
    task_ids: list[UUID],
    params: AnalysisParams,
    *,
    force_refresh: bool = False,
) -> tuple[dict[str, Any], datetime, bool]:
    """返回 (payload, computed_at, from_cache)。"""
    if metric not in METRIC_COMPUTERS:
        raise ValueError(f"未知 metric: {metric}")

    current_key = task_ids_key(task_ids)
    if not force_refresh:
        snap = get_snapshot(keyword_id, metric, params)
        if snap and snap.source_task_ids == current_key:
            return snap.payload, snap.computed_at, True

    payload = METRIC_COMPUTERS[metric](task_ids, params)
    upsert_snapshot(keyword_id, metric, params, payload, task_ids)
    snap = get_snapshot(keyword_id, metric, params)
    computed_at = snap.computed_at if snap else datetime.now(timezone.utc)
    return payload, computed_at, False


def delete_snapshots_for_keyword(keyword_id: str) -> None:
    with get_db_session() as session:
        session.query(AnalysisSnapshot).filter(
            AnalysisSnapshot.scope_type == "keyword",
            AnalysisSnapshot.scope_key == keyword_id,
        ).delete()
        session.commit()
