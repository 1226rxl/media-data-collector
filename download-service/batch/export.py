"""独立下载导出。批量结果只写一个 xlsx；表头仍是字段对比第二列。"""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from itertools import chain, islice
from pathlib import Path
from typing import Any, Iterable, Optional
from uuid import UUID

import openpyxl
from loguru import logger
from openpyxl.styles import Font
from openpyxl.cell import WriteOnlyCell
from openpyxl.utils import get_column_letter

from db import documents as doc_repo
from db import tasks as task_repo
from transfer.transform import FIELD_MAP, transform_row


def project_root() -> Path:
    return Path(__file__).resolve().parent.parent


def default_export_root() -> Path:
    root = os.environ.get("STANDALONE_EXPORT_ROOT", "").strip()
    if root:
        return Path(root)
    return project_root() / "out" / "_api"


def document_to_src_row(doc: Any) -> dict[str, Any]:
    raw = doc.raw_payload if isinstance(getattr(doc, "raw_payload", None), dict) else {}
    row: dict[str, Any] = dict(raw)

    def _set(key: str, value: Any) -> None:
        if value is None or value == "":
            return
        if key not in row or row.get(key) in (None, ""):
            row[key] = value

    _set("document_id", getattr(doc, "document_id", None))
    _set("id", getattr(doc, "document_id", None))
    _set("title", getattr(doc, "title", None))
    _set("content", getattr(doc, "content", None))
    _set("url", getattr(doc, "url", None))
    _set("source", getattr(doc, "source", None))
    _set("author_name", getattr(doc, "author_name", None))
    _set("language", getattr(doc, "language", None))
    _set("country", getattr(doc, "country", None))
    _set("sentiment", getattr(doc, "sentiment", None))
    if getattr(doc, "reach", None) is not None:
        row.setdefault("reach", doc.reach)
    if getattr(doc, "match_keywords", None):
        row.setdefault("keywords", doc.match_keywords)
    pub = getattr(doc, "published_at", None)
    if pub is not None and not row.get("published_at"):
        row["published_at"] = pub.isoformat() if hasattr(pub, "isoformat") else str(pub)
    return row


def iter_task_documents(task_id: UUID, *, page_size: int = 200):
    offset = 0
    while True:
        rows, total = doc_repo.list_documents_by_task(task_id, offset=offset, limit=page_size)
        if not rows:
            break
        for row in rows:
            yield row
        offset += len(rows)
        if offset >= total:
            break


def write_merged_excel(task_ids: Iterable[UUID], xlsx_path: Path, *, input_name: str) -> int:
    """多个窗口任务去重后写成一个 Excel。0 条时不创建文件。"""
    headers = [col for col, _, _ in FIELD_MAP]
    seen: set[str] = set()

    def rows():
        for task_id in task_ids:
            for doc in iter_task_documents(task_id):
                doc_id = str(getattr(doc, "document_id", "") or "")
                if doc_id and doc_id in seen:
                    continue
                if doc_id:
                    seen.add(doc_id)
                yield transform_row(document_to_src_row(doc), input_name=input_name)

    remaining = rows()
    sample = list(islice(remaining, 99))
    if not sample:
        return 0

    xlsx_path.parent.mkdir(parents=True, exist_ok=True)
    wb = openpyxl.Workbook(write_only=True)
    row_count = 0
    sheet = None
    temporary = xlsx_path.with_suffix(".tmp.xlsx")
    try:
        for target in chain(sample, remaining):
            if row_count % 1_048_575 == 0:
                sheet_name = "data" if row_count == 0 else f"data{row_count // 1_048_575 + 1}"
                sheet = wb.create_sheet(sheet_name)
                for column, header in enumerate(headers, 1):
                    width = max([len(str(header))] + [
                        min(len(str(row.get(header))), 40)
                        for row in sample if row.get(header)
                    ])
                    sheet.column_dimensions[get_column_letter(column)].width = min(width + 2, 60)
                cells = [WriteOnlyCell(sheet, value=header) for header in headers]
                for cell in cells:
                    cell.font = Font(bold=True)
                sheet.append(cells)
            sheet.append([target.get(header) for header in headers])
            row_count += 1
        wb.save(temporary)
        temporary.replace(xlsx_path)
    finally:
        for worksheet in wb.worksheets:
            if not worksheet.closed:
                worksheet.close()
        wb.close()
        temporary.unlink(missing_ok=True)
    logger.info(f"批量导出 {row_count} 行 -> {xlsx_path}")
    return row_count


def export_task_files(
    task_id: UUID,
    *,
    out_dir: Optional[Path | str] = None,
    input_name: str = "",
    formats: Optional[list[str]] = None,
) -> dict[str, Any]:
    task = task_repo.get_task(task_id)
    if not task:
        raise FileNotFoundError(f"任务不存在: {task_id}")

    formats = [item.lower() for item in (formats or ["json", "xlsx"])]
    want_json = "json" in formats or "jsonl" in formats
    want_xlsx = "xlsx" in formats or "excel" in formats
    base = Path(out_dir) if out_dir else default_export_root() / str(task_id)
    base.mkdir(parents=True, exist_ok=True)
    if not input_name:
        payload = task.request_payload or {}
        input_name = str(payload.get("job_name") or task.external_ref or "")

    count = write_merged_excel([task_id], base / "result.xlsx", input_name=input_name) if want_xlsx else 0
    jsonl_path = base / "result.jsonl"
    if want_json:
        with jsonl_path.open("w", encoding="utf-8") as handle:
            written = 0
            for doc in iter_task_documents(task_id):
                target = transform_row(document_to_src_row(doc), input_name=input_name)
                handle.write(json.dumps(target, ensure_ascii=False, default=str) + "\n")
                written += 1
            count = written
    elif jsonl_path.exists():
        jsonl_path.unlink(missing_ok=True)

    meta = {
        "task_id": str(task_id),
        "external_ref": task.external_ref,
        "caller_id": task.caller_id,
        "export_row_count": count,
        "input_name": input_name,
        "excel_headers": [col for col, _, _ in FIELD_MAP],
        "files": {
            "jsonl": str(jsonl_path) if want_json else None,
            "xlsx": str(base / "result.xlsx") if want_xlsx else None,
        },
        "computed_at": datetime.now(timezone.utc).isoformat(),
    }
    (base / "meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    return meta


