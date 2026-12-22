"""A11 导出：正文主表 + 尽力而为的互动表，写成 zip。

大任务不在网页请求里分页读全行。调用方用数据库游标只取导出字段，流式写入 jsonl。
"""
from __future__ import annotations

import json
import re
import zipfile
from collections.abc import Callable, Iterable
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Optional
from uuid import UUID

from sqlalchemy import bindparam, text

_BAD_NAME = re.compile(r'[<>:"/\\|?*\n\r\t]+')
_YIELD = 500

_KIND_RULES: tuple[tuple[str, str], ...] = (
    ("comment", "评论"),
    ("reply", "回复"),
    ("quote", "引用"),
    ("retweet", "转发"),
    ("repost", "转发"),
    ("share", "转发"),
)


def safe_export_stem(name: str, *, limit: int = 40) -> str:
    text = _BAD_NAME.sub("_", (name or "").strip()).strip(" .")
    text = re.sub(r"\s+", " ", text)
    return (text or "采集任务")[:limit]


def _raw(doc: Any) -> dict[str, Any]:
    raw = getattr(doc, "raw_payload", None)
    return raw if isinstance(raw, dict) else {}


def _text(value: Any) -> str:
    if value is None:
        return ""
    return str(value).replace("\x00", "")


def _iso(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.isoformat()
    return _text(value)


def interaction_kind(raw: dict[str, Any]) -> Optional[str]:
    """能识别成评论/回复/引用/转发才返回类型，否则不是互动行。"""
    media = _text(raw.get("media_type")).lower()
    info = _text(raw.get("information_type")).lower()
    discussion = _text(raw.get("discussion_type")).lower()
    blob = " ".join((media, info, discussion))
    if media == "comments" or info in {"comment", "comments"}:
        return "评论"
    for needle, label in _KIND_RULES:
        if needle in discussion or needle in info:
            return label
    if "comment" in blob:
        return "评论"
    return None


def _parent_refs(raw: dict[str, Any]) -> tuple[str, str]:
    parent_id = ""
    for key in (
        "parent_document_id",
        "parent_id",
        "in_reply_to_status_id",
        "in_reply_to",
        "thread_id",
        "quoted_status_id",
    ):
        value = _text(raw.get(key)).strip()
        if value:
            parent_id = value
            break
    parent_url = _text(raw.get("source_url") or raw.get("parent_url") or "").strip()
    own_url = _text(raw.get("url")).strip()
    if parent_url and own_url and parent_url == own_url:
        parent_url = ""
    return parent_id, parent_url


def document_row(doc: Any) -> dict[str, str]:
    raw = _raw(doc)
    title = _text(getattr(doc, "title", None) or raw.get("title"))
    body = _text(raw.get("full_content") or getattr(doc, "content", None) or raw.get("content") or raw.get("body"))
    source = _text(getattr(doc, "source", None) or raw.get("source") or raw.get("media_type"))
    return {
        "document_id": _text(getattr(doc, "document_id", None) or raw.get("document_id")),
        "来源": source,
        "国家": _text(getattr(doc, "country", None) or raw.get("country")),
        "语言": _text(getattr(doc, "language", None) or raw.get("language")),
        "标题": title,
        "正文": body,
        "URL": _text(getattr(doc, "url", None) or raw.get("url")),
        "发布时间": _iso(getattr(doc, "published_at", None) or raw.get("published_at")),
        "采集时间": _iso(getattr(doc, "collected_at", None)),
    }


def interaction_row(doc: Any) -> Optional[dict[str, str]]:
    raw = _raw(doc)
    kind = interaction_kind(raw)
    if not kind:
        return None
    parent_id, parent_url = _parent_refs(raw)
    body = _text(raw.get("full_content") or getattr(doc, "content", None) or raw.get("content") or raw.get("body"))
    author = _text(
        getattr(doc, "author_name", None) or raw.get("author_name") or raw.get("author_handle") or raw.get("author")
    )
    return {
        "interaction_id": _text(getattr(doc, "document_id", None) or raw.get("document_id")),
        "类型": kind,
        "评论正文": body,
        "评论者": author,
        "发布时间": _iso(getattr(doc, "published_at", None) or raw.get("published_at")),
        "所属原帖或视频ID": parent_id,
        "所属原帖URL": parent_url,
    }


def export_doc_from_row(row: Any) -> SimpleNamespace:
    """把只含导出列的查询行装成 document_row / interaction_row 能读的对象。"""

    def pick(*names: str) -> Any:
        for name in names:
            if isinstance(row, dict):
                value = row.get(name)
            else:
                value = getattr(row, name, None)
            if value not in (None, ""):
                return value
        return None

    url = pick("url", "raw_url")
    raw = {
        "document_id": pick("document_id"),
        "title": pick("raw_title"),
        "full_content": pick("full_content"),
        "content": pick("raw_content"),
        "body": pick("raw_body"),
        "source": pick("raw_source"),
        "media_type": pick("media_type"),
        "information_type": pick("information_type"),
        "discussion_type": pick("discussion_type"),
        "country": pick("raw_country"),
        "language": pick("raw_language"),
        "url": url,
        "author_name": pick("raw_author_name"),
        "author_handle": pick("author_handle"),
        "author": pick("raw_author"),
        "published_at": pick("raw_published_at"),
        "source_url": pick("source_url"),
        "parent_url": pick("parent_url"),
        "parent_document_id": pick("parent_document_id"),
        "parent_id": pick("parent_id"),
        "in_reply_to_status_id": pick("in_reply_to_status_id"),
        "in_reply_to": pick("in_reply_to"),
        "thread_id": pick("thread_id"),
        "quoted_status_id": pick("quoted_status_id"),
    }
    return SimpleNamespace(
        document_id=pick("document_id"),
        title=pick("title"),
        content=pick("content"),
        source=pick("source"),
        country=pick("country"),
        language=pick("language"),
        url=url,
        published_at=pick("published_at"),
        collected_at=pick("collected_at"),
        author_name=pick("author_name"),
        raw_payload=raw,
    )


_COUNT_SQL = text(
    """
    SELECT COUNT(DISTINCT document_id)
    FROM download_document_tasks
    WHERE task_id IN :task_ids
    """
).bindparams(bindparam("task_ids", expanding=True))

_STREAM_SQL = text(
    """
    SELECT
        d.document_id AS document_id,
        d.title AS title,
        d.content AS content,
        d.source AS source,
        d.country AS country,
        d.language AS language,
        d.url AS url,
        d.published_at AS published_at,
        d.collected_at AS collected_at,
        d.author_name AS author_name,
        d.raw_payload->>'full_content' AS full_content,
        d.raw_payload->>'title' AS raw_title,
        d.raw_payload->>'content' AS raw_content,
        d.raw_payload->>'body' AS raw_body,
        d.raw_payload->>'source' AS raw_source,
        d.raw_payload->>'media_type' AS media_type,
        d.raw_payload->>'information_type' AS information_type,
        d.raw_payload->>'discussion_type' AS discussion_type,
        d.raw_payload->>'country' AS raw_country,
        d.raw_payload->>'language' AS raw_language,
        d.raw_payload->>'url' AS raw_url,
        d.raw_payload->>'author_name' AS raw_author_name,
        d.raw_payload->>'author_handle' AS author_handle,
        d.raw_payload->>'author' AS raw_author,
        d.raw_payload->>'published_at' AS raw_published_at,
        d.raw_payload->>'source_url' AS source_url,
        d.raw_payload->>'parent_url' AS parent_url,
        d.raw_payload->>'parent_document_id' AS parent_document_id,
        d.raw_payload->>'parent_id' AS parent_id,
        d.raw_payload->>'in_reply_to_status_id' AS in_reply_to_status_id,
        d.raw_payload->>'in_reply_to' AS in_reply_to,
        d.raw_payload->>'thread_id' AS thread_id,
        d.raw_payload->>'quoted_status_id' AS quoted_status_id
    FROM download_documents d
    WHERE EXISTS (
        SELECT 1
        FROM download_document_tasks t
        WHERE t.document_id = d.document_id
          AND t.task_id IN :task_ids
    )
    """
).bindparams(bindparam("task_ids", expanding=True))


def count_documents(task_ids: list[UUID]) -> int:
    if not task_ids:
        return 0
    from db.session import get_engine

    with get_engine().connect() as conn:
        value = conn.execute(_COUNT_SQL, {"task_ids": list(task_ids)}).scalar_one()
    return int(value or 0)


def iter_export_documents(task_ids: list[UUID]):
    """服务端游标逐行吐出导出对象。只取导出要用的列，不读整份 raw_payload。"""
    if not task_ids:
        return
    from db.session import get_engine

    conn = get_engine().connect().execution_options(stream_results=True)
    try:
        result = conn.execute(_STREAM_SQL, {"task_ids": list(task_ids)})
        for row in result.yield_per(_YIELD):
            yield export_doc_from_row(row)
    finally:
        conn.close()


def write_a11_zip(
    docs: Iterable[Any],
    dest_zip: Path,
    *,
    on_progress: Optional[Callable[[int], None]] = None,
) -> tuple[int, int]:
    """把文献流写成 zip。互动为 0 时包内不含 interactions.jsonl。返回 (正文条数, 互动条数)。"""
    dest_zip.parent.mkdir(parents=True, exist_ok=True)
    documents_path = dest_zip.parent / "documents.jsonl"
    interactions_path = dest_zip.parent / "interactions.jsonl"
    doc_count = 0
    interaction_count = 0
    iterator = iter(docs)
    try:
        with documents_path.open("w", encoding="utf-8") as docs_file, interactions_path.open(
            "w", encoding="utf-8"
        ) as acts_file:
            for doc in iterator:
                docs_file.write(json.dumps(document_row(doc), ensure_ascii=False) + "\n")
                doc_count += 1
                act = interaction_row(doc)
                if act:
                    acts_file.write(json.dumps(act, ensure_ascii=False) + "\n")
                    interaction_count += 1
                if on_progress and doc_count % 5000 == 0:
                    on_progress(doc_count)
    finally:
        close = getattr(iterator, "close", None)
        if close:
            close()

    if doc_count <= 0:
        documents_path.unlink(missing_ok=True)
        interactions_path.unlink(missing_ok=True)
        raise ValueError("没有可导出的文献")

    with zipfile.ZipFile(dest_zip, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=1) as zf:
        zf.write(documents_path, "documents.jsonl")
        if interaction_count > 0:
            zf.write(interactions_path, "interactions.jsonl")
    documents_path.unlink(missing_ok=True)
    interactions_path.unlink(missing_ok=True)
    return doc_count, interaction_count
