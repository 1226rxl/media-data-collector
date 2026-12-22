"""关键贴文 / 关键账号 / 关键节点。

纯函数，不访问数据库。快照保存完整结果；返回给页面时去掉下载用的 id 列表。
"""
from __future__ import annotations

import re
from collections import Counter, defaultdict
from typing import Any, Optional

from batch.a11_export import _parent_refs, interaction_kind

PRECOMPUTE_LIMIT = 100
ACCOUNT_POST_LIMIT = 20
DUP_SEAT_MIN = 3
MIN_BODY_LEN = 20
SOURCE_BUCKETS = 8

_URL = re.compile(r"https?://\S+|www\.\S+", re.IGNORECASE)
_RT = re.compile(r"^(?:rt\s+@\S+\s*)+", re.IGNORECASE)
_WS = re.compile(r"\s+")

TW_ENGAGEMENT = ("tw_retweets", "tw_likes", "tw_replies")
FB_ENGAGEMENT = ("fb_likes", "fb_shares", "fb_post_reactions")


def normalize_body(text: Optional[str]) -> str:
    raw = _URL.sub(" ", text or "")
    raw = _WS.sub(" ", raw).strip()
    raw = _RT.sub("", raw).strip()
    return _WS.sub(" ", raw).strip()


def engagement_from_raw(media_type: str, raw: dict[str, Any]) -> Optional[int]:
    kind = (media_type or "").strip().lower()
    keys = TW_ENGAGEMENT if kind == "twitter" else FB_ENGAGEMENT if kind == "facebook" else None
    if not keys:
        return None
    present = False
    total = 0
    for key in keys:
        if key not in raw or raw.get(key) in (None, ""):
            continue
        present = True
        try:
            total += int(raw.get(key) or 0)
        except (TypeError, ValueError):
            continue
    return total if present else None


def account_identity(handle: Optional[str], name: Optional[str]) -> str:
    cleaned_handle = (handle or "").strip().lstrip("@")
    cleaned_name = (name or "").strip()
    if cleaned_handle and not cleaned_handle.lower().startswith("gh_"):
        return cleaned_handle
    if cleaned_name and not cleaned_name.lower().startswith("gh_"):
        return cleaned_name
    return ""


def _source_label(source: Optional[str], author_name: Optional[str], handle: Optional[str]) -> str:
    return (source or "").strip() or (author_name or "").strip() or (handle or "").strip() or "未知来源"


def _signal_value(record: dict[str, Any], signal: str) -> Optional[int]:
    value = record.get("engagement") if signal == "engagement" else record.get("reach")
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def allocate_platform_seats(
    platforms: list[dict[str, Any]],
    top_n: int,
) -> dict[str, int]:
    """有条目的平台平分 top_n。余数给去重前文献更多的平台。多于 top_n 个时各 1 席。"""
    if top_n <= 0:
        return {}
    eligible = [p for p in platforms if p.get("items")]
    if not eligible:
        return {}
    ordered = sorted(
        eligible,
        key=lambda p: (-int(p.get("document_count") or 0), str(p.get("media_type") or "")),
    )
    if len(ordered) > top_n:
        return {str(p["media_type"]): 1 for p in ordered[:top_n]}
    base, rem = divmod(top_n, len(ordered))
    seats: dict[str, int] = {}
    for index, platform in enumerate(ordered):
        seats[str(platform["media_type"])] = base + (1 if index < rem else 0)
    return seats


def seat_post_items(items: list[dict[str, Any]], seats: int) -> list[dict[str, Any]]:
    """items 已按主指标从高到低。席位多于 1 时留 1 席给同文至少 3 篇的最高簇。"""
    if seats <= 0 or not items:
        return []
    if seats == 1 or len(items) == 1:
        chosen = items[:seats]
        return [_with_reason(item, "signal") for item in chosen]
    main = items[: seats - 1]
    main_ids = {item["document_id"] for item in main}
    dup_pool = [item for item in items if int(item.get("dup_count") or 0) >= DUP_SEAT_MIN]
    if not dup_pool:
        return [_with_reason(item, "signal") for item in items[:seats]]
    best = max(dup_pool, key=lambda item: (int(item["dup_count"]), int(item.get("signal_value") or 0)))
    if best["document_id"] in main_ids:
        return [_with_reason(item, "signal") for item in items[:seats]]
    return [_with_reason(item, "signal") for item in main] + [_with_reason(best, "dup")]


def _with_reason(item: dict[str, Any], reason: str) -> dict[str, Any]:
    copy = dict(item)
    copy["seat_reason"] = reason
    return copy


def assemble_key_objects(records: list[dict[str, Any]]) -> dict[str, Any]:
    prepared = [_prepare(record) for record in records]
    posts, accounts = _posts_and_accounts(prepared)
    nodes = _nodes(prepared)
    return {
        "document_count": len(prepared),
        "precompute_limit": PRECOMPUTE_LIMIT,
        "posts": {"platforms": posts},
        "accounts": {"platforms": accounts},
        "nodes": {"platforms": nodes},
    }


def slim_key_objects_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """页面不接收节点的全部入边 id，也不接收账号名下的帖子明细。"""
    if not isinstance(payload, dict):
        return payload
    slim = dict(payload)
    for block in ("posts", "accounts", "nodes"):
        section = payload.get(block)
        if not isinstance(section, dict):
            continue
        platforms = []
        for platform in section.get("platforms") or []:
            if not isinstance(platform, dict):
                continue
            next_platform = dict(platform)
            items = []
            for item in platform.get("items") or []:
                if not isinstance(item, dict):
                    continue
                copy = dict(item)
                copy.pop("inbound_ids", None)
                copy.pop("posts", None)
                items.append(copy)
            next_platform["items"] = items
            platforms.append(next_platform)
        slim[block] = {**section, "platforms": platforms}
    return slim


def seated_download_plan(payload: dict[str, Any], block: str, top_n: int) -> list[dict[str, str]]:
    """按与页面相同的席位，列出要下载的文献及命中原因。"""
    limit = max(1, min(int(top_n or 20), PRECOMPUTE_LIMIT))
    section = payload.get(block) if isinstance(payload, dict) else None
    platforms = (section or {}).get("platforms") or []
    seats = allocate_platform_seats(platforms, limit)
    rows: list[dict[str, str]] = []
    for platform in platforms:
        media_type = str(platform.get("media_type") or "")
        count = seats.get(media_type, 0)
        if count <= 0:
            continue
        items = platform.get("items") or []
        chosen = seat_post_items(items, count) if block == "posts" else items[:count]
        for item in chosen:
            rows.extend(_plan_rows(block, platform, item))
    return rows


def _plan_rows(block: str, platform: dict[str, Any], item: dict[str, Any]) -> list[dict[str, str]]:
    signal = str(platform.get("signal") or "")
    media_type = str(platform.get("media_type") or "")
    if block == "posts":
        return [
            _row(
                item.get("document_id"),
                "代表帖",
                media_type,
                signal,
                item.get("signal_value"),
                item.get("dup_count"),
                item.get("source_count"),
                "",
                item.get("seat_reason") or "signal",
            )
        ]
    if block == "accounts":
        planned = []
        for post in (item.get("posts") or [])[:ACCOUNT_POST_LIMIT]:
            planned.append(
                _row(
                    post.get("document_id"),
                    "账号代表帖",
                    media_type,
                    signal,
                    post.get("signal_value"),
                    post.get("dup_count"),
                    "",
                    "",
                    item.get("account_key") or "",
                )
            )
        return planned
    planned = []
    parent_id = item.get("parent_document_id")
    if parent_id:
        planned.append(
            _row(parent_id, "原帖", media_type, "", "", "", "", item.get("inbound_count"), item.get("node_id"))
        )
    for inbound_id in item.get("inbound_ids") or []:
        planned.append(
            _row(inbound_id, "入边", media_type, "", "", "", "", item.get("inbound_count"), item.get("node_id"))
        )
    return planned


def _row(
    document_id: Any,
    role: str,
    media_type: str,
    signal: str,
    signal_value: Any,
    dup_count: Any,
    source_count: Any,
    inbound_count: Any,
    note: str,
) -> dict[str, str]:
    return {
        "document_id": "" if document_id is None else str(document_id),
        "角色": role,
        "平台": media_type,
        "指标": signal,
        "指标值": "" if signal_value in (None, "") else str(signal_value),
        "同文篇数": "" if dup_count in (None, "") else str(dup_count),
        "来源数": "" if source_count in (None, "") else str(source_count),
        "入边数": "" if inbound_count in (None, "") else str(inbound_count),
        "说明": note,
    }


def _prepare(record: dict[str, Any]) -> dict[str, Any]:
    raw = {
        "media_type": record.get("media_type") or "",
        "information_type": record.get("information_type") or "",
        "discussion_type": record.get("discussion_type") or "",
        "url": record.get("url") or "",
        "source_url": record.get("source_url") or "",
        "parent_url": record.get("parent_url") or "",
        "parent_document_id": record.get("parent_document_id") or "",
        "parent_id": record.get("parent_id") or "",
        "in_reply_to_status_id": record.get("in_reply_to_status_id") or "",
        "in_reply_to": record.get("in_reply_to") or "",
        "thread_id": record.get("thread_id") or "",
        "quoted_status_id": record.get("quoted_status_id") or "",
    }
    parent_id, parent_url = _parent_refs(raw)
    media_type = str(record.get("media_type") or "").strip().lower() or "unknown"
    content = record.get("content") or ""
    return {
        "document_id": str(record.get("document_id") or ""),
        "title": record.get("title") or "",
        "content": content,
        "url": record.get("url") or "",
        "source": record.get("source") or "",
        "author_name": record.get("author_name") or "",
        "author_handle": record.get("author_handle") or "",
        "published_at": record.get("published_at") or "",
        "reach": record.get("reach"),
        "media_type": media_type,
        "engagement": record.get("engagement"),
        "interaction": interaction_kind(raw),
        "parent_id": parent_id,
        "parent_url": parent_url,
        "body_key": normalize_body(str(content)),
    }


def _posts_and_accounts(
    prepared: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    by_platform: dict[str, list[dict[str, Any]]] = defaultdict(list)
    volume: Counter[str] = Counter()
    for record in prepared:
        volume[record["media_type"]] += 1
        if record["interaction"]:
            continue
        by_platform[record["media_type"]].append(record)

    post_platforms: list[dict[str, Any]] = []
    account_platforms: list[dict[str, Any]] = []
    for media_type in sorted(volume):
        originals = by_platform.get(media_type, [])
        clusters = _clusters(originals)
        signal, coverage = _choose_signal(clusters)
        items = []
        for cluster in clusters:
            ranked = _representative(cluster, signal)
            if ranked is None:
                continue
            items.append(ranked)
        items.sort(key=lambda item: (-int(item["signal_value"]), -int(item["dup_count"]), item["document_id"]))
        post_platforms.append(
            {
                "media_type": media_type,
                "signal": signal,
                "coverage": coverage,
                "document_count": int(volume[media_type]),
                "rankable_count": len(items),
                "items": items[:PRECOMPUTE_LIMIT],
            }
        )
        account_platforms.append(
            {
                "media_type": media_type,
                "signal": signal,
                "coverage": coverage,
                "document_count": int(volume[media_type]),
                "rankable_count": 0,
                "items": _account_items(items, signal),
            }
        )
        account_platforms[-1]["rankable_count"] = len(account_platforms[-1]["items"])
    return post_platforms, account_platforms


def _clusters(records: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    singles: list[list[dict[str, Any]]] = []
    for record in records:
        key = record["body_key"]
        if len(key) < MIN_BODY_LEN:
            singles.append([record])
            continue
        groups[key].append(record)
    return list(groups.values()) + singles


def _choose_signal(clusters: list[list[dict[str, Any]]]) -> tuple[str, float]:
    if not clusters:
        return "reach", 0.0
    filled = 0
    for cluster in clusters:
        if any(_signal_value(record, "engagement") is not None for record in cluster):
            filled += 1
    coverage = filled / len(clusters)
    if coverage >= 0.5:
        return "engagement", round(coverage, 4)
    return "reach", round(coverage, 4)


def _representative(cluster: list[dict[str, Any]], signal: str) -> Optional[dict[str, Any]]:
    scored = [(record, _signal_value(record, signal)) for record in cluster]
    scored = [(record, value) for record, value in scored if value is not None]
    if not scored:
        return None
    best_value = max(value for _, value in scored)
    record = min(
        (item for item, value in scored if value == best_value),
        key=lambda item: item["document_id"],
    )
    value = best_value
    sources = {
        _source_label(member["source"], member["author_name"], member["author_handle"])
        for member in cluster
    }
    return {
        "document_id": record["document_id"],
        "title": record["title"] or record["body_key"][:80],
        "url": record["url"],
        "excerpt": (record["content"] or "")[:180],
        "content_lead": (record["content"] or "")[:400],
        "source": record["source"],
        "author_name": record["author_name"],
        "author_handle": record["author_handle"],
        "published_at": record["published_at"],
        "signal_value": value,
        "reach": record["reach"],
        "engagement": record["engagement"],
        "dup_count": len(cluster),
        "source_count": len(sources),
        "account_key": account_identity(record["author_handle"], record["author_name"]),
    }


def _account_items(post_items: list[dict[str, Any]], signal: str) -> list[dict[str, Any]]:
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for item in post_items:
        key = item.get("account_key") or ""
        if not key:
            continue
        grouped[key].append(item)
    accounts = []
    for key, posts in grouped.items():
        ordered = sorted(posts, key=lambda item: (-int(item["signal_value"]), item["document_id"]))
        kept = ordered[:ACCOUNT_POST_LIMIT]
        accounts.append(
            {
                "account_key": key,
                "document_id": key,
                "author_name": kept[0].get("author_name") or "",
                "author_handle": kept[0].get("author_handle") or "",
                "post_count": len(ordered),
                "signal_value": sum(int(item["signal_value"]) for item in ordered),
                "signal_sum": sum(int(item["signal_value"]) for item in ordered),
                "max_dup_count": max(int(item["dup_count"]) for item in ordered),
                "dup_count": max(int(item["dup_count"]) for item in ordered),
                "sample_title": kept[0].get("title") or "",
                "url": kept[0].get("url") or "",
                "posts": [
                    {
                        "document_id": item["document_id"],
                        "title": item.get("title") or "",
                        "url": item.get("url") or "",
                        "signal_value": item["signal_value"],
                        "dup_count": item["dup_count"],
                        "published_at": item.get("published_at") or "",
                        "source": item.get("source") or "",
                        "author_name": item.get("author_name") or "",
                    }
                    for item in kept
                ],
            }
        )
    accounts.sort(key=lambda item: (-int(item["signal_sum"]), -int(item["post_count"]), item["account_key"]))
    return accounts[:PRECOMPUTE_LIMIT]


def _nodes(prepared: list[dict[str, Any]]) -> list[dict[str, Any]]:
    by_id = {record["document_id"]: record for record in prepared if record["document_id"]}
    by_url = {record["url"]: record for record in prepared if record.get("url")}
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for record in prepared:
        if not record["interaction"]:
            continue
        node_id = record["parent_url"] or record["parent_id"]
        if not node_id:
            continue
        grouped[node_id].append(record)

    by_platform: dict[str, list[dict[str, Any]]] = defaultdict(list)
    volume: Counter[str] = Counter(record["media_type"] for record in prepared)
    for node_id, inbound in grouped.items():
        parent = by_url.get(node_id) or by_id.get(node_id)
        if parent is not None:
            media_type = parent["media_type"]
        else:
            media_type = _majority_media(inbound)
        sources = Counter(
            _source_label(item["source"], item["author_name"], item["author_handle"]) for item in inbound
        )
        top_sources = [{"name": name, "count": count} for name, count in sources.most_common(SOURCE_BUCKETS)]
        rest = sum(sources.values()) - sum(item["count"] for item in top_sources)
        if rest > 0:
            top_sources.append({"name": "其他来源", "count": rest})
        by_platform[media_type].append(
            {
                "node_id": node_id,
                "document_id": node_id,
                "title": (parent or {}).get("title") or node_id,
                "url": (parent or {}).get("url") or (node_id if str(node_id).startswith("http") else ""),
                "in_corpus": parent is not None,
                "inbound_count": len(inbound),
                "signal_value": len(inbound),
                "dup_count": 1,
                "sources": top_sources,
                "parent_document_id": None if parent is None else parent["document_id"],
                "inbound_ids": [item["document_id"] for item in inbound if item["document_id"]],
            }
        )

    platforms = []
    seen = set(by_platform) | set(volume)
    for media_type in sorted(seen):
        items = by_platform.get(media_type, [])
        items.sort(key=lambda item: (-int(item["inbound_count"]), str(item["node_id"])))
        platforms.append(
            {
                "media_type": media_type,
                "signal": "inbound",
                "coverage": None,
                "document_count": int(volume.get(media_type, 0)),
                "rankable_count": len(items),
                "items": items[:PRECOMPUTE_LIMIT],
            }
        )
    return platforms


def _majority_media(inbound: list[dict[str, Any]]) -> str:
    counts = Counter(item["media_type"] for item in inbound)
    return sorted(counts, key=lambda name: (-counts[name], name))[0]
