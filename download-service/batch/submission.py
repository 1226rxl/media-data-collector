"""一次提交对应一个结果目录和一份说明。采集仍由独立 Worker 完成。"""
from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from batch.jobs import BEIJING, safe_filename

MANIFEST_NAME = "submission.json"
NOTE_NAME = "说明.txt"


def submission_folder_name(moment: datetime, label: str) -> str:
    stamp = moment.astimezone(BEIJING).strftime("%Y%m%d-%H%M")
    return f"{stamp}-{safe_filename(label, limit=60)}"


def allocate_submission_dir(out_root: Path, folder: str) -> Path:
    candidate = out_root / folder
    if not candidate.exists():
        return candidate
    number = 2
    while (out_root / f"{folder}-{number}").exists():
        number += 1
    return out_root / f"{folder}-{number}"


def relative_submission(path: Path, root: Path) -> str:
    try:
        return path.relative_to(root).as_posix()
    except ValueError:
        return path.as_posix()


def write_manifest(path: Path, payload: dict[str, Any]) -> None:
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def read_manifest(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def render_note(manifest: dict[str, Any], events: list[dict[str, Any]]) -> str:
    lines = [
        f"提交 {manifest.get('id')}",
        f"时间 {manifest.get('created_at')}",
        "",
    ]
    for event in events:
        lines.extend(
            [
                event["name"],
                f"文件 {event['filename']}",
                f"关键词 {event['keyword']}",
                f"时间范围 {event['start']} 至 {event['end']}",
                f"状态 {event['status']}",
                f"条数 {event['items']}",
                f"xlsx {event['xlsx']}",
            ]
        )
        if event.get("detail"):
            lines.append(f"说明 {event['detail']}")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def _window_progress_detail(windows: list[dict[str, Any]]) -> str:
    """进行中窗口的简短说明：任务态、入库数、天数、已运行时长。"""
    if not windows:
        return ""
    parts: list[str] = []
    for item in windows:
        status = str(item.get("status") or "pending")
        items = int(item.get("items") or 0)
        days = int(item.get("day_count") or 0)
        span = f"{_short_date(item.get('start'))}~{_short_date(item.get('end'))}"
        day_bit = f"{days}天" if days else ""
        age = _elapsed_label(item.get("started_at"))
        bits = [status, f"已入库{items}"]
        if day_bit:
            bits.append(day_bit)
        if span.strip("~"):
            bits.append(span)
        if age:
            bits.append(f"已跑{age}")
        err = (item.get("error") or "").strip()
        if err and status in {"failed", "partial"}:
            bits.append(err[:60])
        parts.append(" ".join(bits))
    if len(parts) == 1:
        return parts[0]
    done = sum(1 for w in windows if str(w.get("status") or "") in {"completed", "failed", "partial"})
    return f"窗{done}/{len(windows)} · " + "；".join(parts)


def _short_date(value: Any) -> str:
    text = str(value or "")
    if "T" in text:
        return text.split("T", 1)[0]
    return text[:10] if text else ""


def _elapsed_label(started_at: Any) -> str:
    if not started_at:
        return ""
    try:
        raw = str(started_at).replace("Z", "+00:00")
        started = datetime.fromisoformat(raw)
        if started.tzinfo is None:
            started = started.replace(tzinfo=BEIJING)
        now = datetime.now(tz=started.tzinfo)
        seconds = max(0, int((now - started).total_seconds()))
    except Exception:
        return ""
    if seconds < 60:
        return f"{seconds}s"
    minutes, sec = divmod(seconds, 60)
    if minutes < 60:
        return f"{minutes}m{sec:02d}s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h{minutes:02d}m"


def format_progress_line(event: dict[str, Any]) -> str:
    """终端可读进度行（local / status 共用）。"""
    name = event.get("name") or "?"
    status = event.get("status") or "?"
    items = int(event.get("items") or 0)
    xlsx = event.get("xlsx") or ""
    detail = (event.get("detail") or "").strip()
    base = f"{name}  |  {status}  |  已入库 {items}  |  {xlsx}"
    if detail:
        return f"{base}  |  {detail}"
    return base


def worker_log_hint(log_path: Path, *, max_scan: int = 120) -> str:
    """从 worker.log 末尾抽一条有信息量的阶段提示（登录/按天进度等）。"""
    if not log_path.is_file():
        return ""
    try:
        lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return ""
    markers = (
        "第 ",
        "token_ready",
        "Cached token",
        "logging in",
        "Login successful",
        "开始下载数据",
        "本页入库",
        "天新增",
        "采集结束",
        "未获取到任何数据",
        "登录失败",
        "获取 Meltwater API token",
        "Browser started",
    )
    for line in reversed(lines[-max_scan:]):
        if not any(marker in line for marker in markers):
            continue
        # 去掉 loguru 前缀，只留消息体
        msg = line
        if " - " in line:
            msg = line.split(" - ", 1)[-1].strip()
        if len(msg) > 140:
            msg = msg[:137] + "..."
        return msg
    return ""


def event_rollup(
    windows: list[dict[str, Any]],
    *,
    xlsx_exists: bool,
) -> dict[str, Any]:
    """把一个事件的各窗口收成说明里的一行状态。未全部结束时不标成已写出。"""
    if not windows:
        return {"status": "未提交", "items": 0, "xlsx": "未生成", "detail": "", "ready_ids": []}
    statuses = [str(item.get("status") or "pending") for item in windows]
    items = sum(int(item.get("items") or 0) for item in windows)
    terminal = {"completed", "failed", "partial"}
    if any(status not in terminal for status in statuses):
        return {
            "status": "进行中",
            "items": items,
            "xlsx": "尚未写出",
            "detail": _window_progress_detail(windows),
            "ready_ids": [],
        }
    ready = [
        item["task_id"]
        for item in windows
        if item.get("status") == "completed" and int(item.get("items") or 0) > 0 and item.get("task_id")
    ]
    errors = [
        f"{item.get('start')}~{item.get('end')} {item.get('status')} {item.get('error') or ''}".strip()
        for item in windows
        if not (item.get("status") == "completed" and int(item.get("items") or 0) > 0)
    ]
    if not ready:
        return {
            "status": "未获取到数据",
            "items": 0,
            "xlsx": "未生成",
            "detail": "；".join(errors),
            "ready_ids": [],
        }
    detail = "；".join(errors)
    if xlsx_exists:
        return {"status": "已完成", "items": items, "xlsx": "已写出", "detail": detail, "ready_ids": ready}
    return {"status": "已完成", "items": items, "xlsx": "待写出", "detail": detail, "ready_ids": ready}


def list_submission_dirs(out_root: Path, *, limit: int = 20) -> list[Path]:
    if not out_root.is_dir():
        return []
    found = [path.parent for path in out_root.glob(f"*/{MANIFEST_NAME}") if path.is_file()]
    found.sort(key=lambda path: path.stat().st_mtime, reverse=True)
    return found[:limit]


def cap_text(value: Optional[int]) -> str:
    return str(value) if value else "无"
