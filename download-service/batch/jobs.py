"""读取 standalone/*.xlsx，并按最多 30 天切采集窗口。"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from openpyxl import load_workbook

from app.constants import MAX_RANGE_DAYS

BEIJING = timezone(timedelta(hours=8))
_REQUIRED = ("事件名称", "关键词表达式", "时间范围")
_NAME_ALIASES = ("事件名称", "舆情事件名称")
_RANGE = re.compile(
    r"(\d{4})-(\d{1,2})-(\d{1,2})\s*(?:至|到|~|—|–)\s*(\d{4})-(\d{1,2})-(\d{1,2})"
)
_BAD_NAME = re.compile(r'[<>:"/\\|?*\n\r\t]')


@dataclass(frozen=True)
class EventJob:
    excel_stem: str
    row_number: int
    name: str
    keyword_expression: str
    start: date
    end: date
    output_stem: str


@dataclass(frozen=True)
class Window:
    start: date
    end: date

    def bounds(self) -> tuple[datetime, datetime]:
        return (
            datetime(self.start.year, self.start.month, self.start.day, 0, 0, 0, tzinfo=BEIJING),
            datetime(self.end.year, self.end.month, self.end.day, 23, 59, 59, tzinfo=BEIJING),
        )


def safe_filename(name: str, *, limit: int = 80) -> str:
    text = _BAD_NAME.sub("_", str(name)).strip().strip(".")
    text = re.sub(r"\s+", " ", text)
    text = (text or "event")[:limit].rstrip(". ")
    if re.match(r"^(CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(\.|$)", text, re.I):
        text = "_" + text[:limit - 1]
    return text or "event"


def parse_time_range(raw: object) -> tuple[date, date]:
    text = "" if raw is None else str(raw).strip()
    match = _RANGE.search(text)
    if not match:
        raise ValueError(f"无法解析时间范围: {text!r}，需要如 2024-01-19 至 2024-02-28")
    y1, m1, d1, y2, m2, d2 = (int(x) for x in match.groups())
    start = date(y1, m1, d1)
    end = date(y2, m2, d2)
    if start > end:
        raise ValueError(f"开始日期晚于结束日期: {text}")
    return start, end


def split_windows(start: date, end: date, *, max_days: int = MAX_RANGE_DAYS) -> list[Window]:
    if max_days < 1:
        raise ValueError("max_days 必须 ≥ 1")
    windows: list[Window] = []
    cur = start
    while cur <= end:
        window_end = min(end, cur + timedelta(days=max_days - 1))
        windows.append(Window(cur, window_end))
        cur = window_end + timedelta(days=1)
    return windows


def external_ref(excel_stem: str, event_name: str, window: Window) -> str:
    raw = f"{excel_stem}|{event_name}|{window.start.isoformat()}|{window.end.isoformat()}"
    if len(raw) <= 128:
        return raw
    digest = hashlib.sha1(raw.encode("utf-8")).hexdigest()[:20]
    tail = f"|{window.start.isoformat()}|{window.end.isoformat()}"
    return (digest + tail)[:128]


def list_input_excels(inbox: Path) -> list[Path]:
    if not inbox.is_dir():
        return []
    files = [
        p
        for p in inbox.glob("*.xlsx")
        if p.is_file() and not p.name.startswith("~$")
    ]
    return sorted(files, key=lambda p: p.name)


def _header_map(row: tuple) -> dict[str, int] | None:
    found: dict[str, int] = {}
    for idx, cell in enumerate(row):
        if cell is None:
            continue
        key = str(cell).strip()
        # "最多条数" 列已废弃：存在则直接忽略（每日统一上限 DAILY_CAP）
        if key in ("关键词表达式", "时间范围"):
            found[key] = idx
        elif key in _NAME_ALIASES and "事件名称" not in found:
            found["事件名称"] = idx
    if all(name in found for name in _REQUIRED):
        return found
    return None


def load_events(path: Path) -> list[EventJob]:
    wb = load_workbook(path, data_only=True, read_only=True)
    jobs: list[EventJob] = []
    seen_names: set[str] = set()
    try:
        for ws in wb.worksheets:
            rows = ws.iter_rows(values_only=True)
            header = None
            header_row_no = 0
            for i, row in enumerate(rows, 1):
                header = _header_map(row)
                if header:
                    header_row_no = i
                    break
            if not header:
                continue
            for offset, row in enumerate(rows, header_row_no + 1):
                name = _cell(row, header["事件名称"])
                keyword = _cell(row, header["关键词表达式"])
                span = row[header["时间范围"]] if header["时间范围"] < len(row) else None
                if not name and not keyword and (span is None or str(span).strip() == ""):
                    continue
                if not name or not keyword or span is None or str(span).strip() == "":
                    raise ValueError(f"{path.name} 第 {offset} 行缺少事件名称、关键词或时间范围")
                start, end = parse_time_range(span)
                stem = safe_filename(name)
                output_stem = stem
                count = 1
                while output_stem.casefold() in seen_names:
                    count += 1
                    suffix = f"-{count}"
                    output_stem = stem[:80 - len(suffix)] + suffix
                seen_names.add(output_stem.casefold())
                jobs.append(
                    EventJob(
                        excel_stem=path.stem,
                        row_number=offset,
                        name=name,
                        keyword_expression=keyword,
                        start=start,
                        end=end,
                        output_stem=output_stem,
                    )
                )
    finally:
        wb.close()
    return jobs


def _cell(row: tuple, idx: int) -> str:
    if idx >= len(row) or row[idx] is None:
        return ""
    return str(row[idx]).strip()
