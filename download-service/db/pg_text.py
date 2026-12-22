"""PostgreSQL / psycopg2 不能接受的文本：NUL、不成对代理项。"""
from __future__ import annotations

from typing import Any


def sanitize_pg_value(value: Any) -> Any:
    """递归去掉无法写入 PG text/jsonb 的字符，其它结构保持原样。"""
    if value is None:
        return None
    if isinstance(value, bytes):
        value = value.replace(b"\x00", b"").decode("utf-8", "replace")
        return sanitize_pg_text(value)
    if isinstance(value, str):
        return sanitize_pg_text(value)
    if isinstance(value, dict):
        out: dict[Any, Any] = {}
        for key, inner in value.items():
            clean_key = sanitize_pg_text(str(key)) if not isinstance(key, (int, float, bool)) else key
            out[clean_key] = sanitize_pg_value(inner)
        return out
    if isinstance(value, (list, tuple)):
        return [sanitize_pg_value(inner) for inner in value]
    return value


def sanitize_pg_text(text: str) -> str:
    cleaned = text.replace("\x00", "")
    return cleaned.encode("utf-8", "replace").decode("utf-8")


def is_unusable_text_error(exc: BaseException) -> bool:
    message = str(exc).lower()
    needles = (
        "nul",
        "0x00",
        "untranslatable",
        "unsupported unicode",
        "invalid byte sequence",
        "character not in repertoire",
    )
    return any(n in message for n in needles)
