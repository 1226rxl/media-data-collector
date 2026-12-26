"""批量采集。默认将结果写入项目的 outputs/<批次>/<事件名>.xlsx。

用法（需已启动独立 API 与 Worker）:
  python -m batch.cli run
  python -m batch.cli run --inbox standalone --out out
"""
from __future__ import annotations

import argparse
import os
import sys
from functools import lru_cache
from pathlib import Path
from uuid import UUID, uuid4

import httpx
from dotenv import load_dotenv

_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT))
load_dotenv(_ROOT / ".env")
load_dotenv(_ROOT / ".env.standalone", override=True)

from app.constants import STANDALONE_CALLER_ID, DEFAULT_SEARCH_ID, DEFAULT_SORT_BY
from scraper.session_store import browser_mode
from scraper.preflight import Event, PreflightError, add_options, check_daily_totals
from batch.export import write_merged_excel
from utils.paths import output_root, run_directory
from batch.jobs import BEIJING, EventJob, external_ref, list_input_excels, load_events, safe_filename, split_windows


def _api() -> tuple[str, str]:
    base = (os.environ.get("STANDALONE_API_BASE") or "http://127.0.0.1:18001").rstrip("/")
    key = os.environ.get("STANDALONE_API_KEY") or os.environ.get("DOWNLOAD_API_KEY") or ""
    if not key:
        raise RuntimeError("请在 .env 或 .env.standalone 中设置 STANDALONE_API_KEY")
    return base, key


def _headers(api_key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}


def _find_task(client: httpx.Client, api_base: str, api_key: str, ref: str) -> dict | None:
    response = client.get(
        f"{api_base}/v1/tasks",
        params={"caller_id": STANDALONE_CALLER_ID, "external_ref": ref, "limit": 1},
        headers=_headers(api_key),
    )
    response.raise_for_status()
    body = response.json()
    items = body.get("items") or []
    return items[0] if items else None


def _create_task(client: httpx.Client, api_base: str, api_key: str, body: dict) -> dict:
    response = client.post(f"{api_base}/v1/tasks", headers=_headers(api_key), json=body)
    if response.status_code >= 400:
        raise RuntimeError(f"创建任务失败 {response.status_code}: {response.text}")
    return response.json()


def _submit_window(
    client: httpx.Client,
    api_base: str,
    api_key: str,
    job: EventJob,
    window,
    *,
    ref_prefix: str,
) -> dict:
    start, end = window.bounds()
    ref = external_ref(ref_prefix, job.name, window)
    payload = {
        "mode": "standalone",
        "all_platforms": True,
        "batch": True,
        "job_name": job.name,
        "excel": job.excel_stem,
        "submission": ref_prefix,
    }
    body = {
        "caller_id": STANDALONE_CALLER_ID,
        "external_ref": ref,
        "requested_by": "batch",
        "keyword_expression": job.keyword_expression,
        "from_date": start.isoformat(),
        "to_date": end.isoformat(),
        "request_payload": payload,
    }
    if browser_mode():
        body["search_id"] = os.environ["MELTWATER_SEARCH_ID"]
        payload["desktop_profile"] = os.environ["MDC_PROFILE"]
    existing = _find_task(client, api_base, api_key, ref)
    if existing and existing.get("status") in {"pending", "running", "completed", "partial"}:
        return existing
    if existing and existing.get("status") == "failed":
        body["external_ref"] = f"{ref[:100]}-{uuid4().hex[:8]}"
    return _create_task(client, api_base, api_key, body)


def _enqueue(client: httpx.Client, api_base: str, api_key: str, jobs: list[EventJob], label: str, out_root: Path) -> Path:
    from datetime import datetime

    from batch.jobs import BEIJING

    from batch.submission import (
        MANIFEST_NAME,
        NOTE_NAME,
        render_note,
        submission_folder_name,
        write_manifest,
    )

    folder = run_directory(out_root, submission_folder_name(datetime.now(tz=BEIJING), label))
    submission_id = uuid4().hex
    created_at = datetime.now(tz=BEIJING).strftime("%Y-%m-%d %H:%M")
    events: list[dict] = []
    for job in jobs:
        windows = []
        for window in split_windows(job.start, job.end):
            task = _submit_window(client, api_base, api_key, job, window,
                                  ref_prefix=f"{submission_id}-{job.row_number}-{len(events)}")
            windows.append(
                {
                    "task_id": task["id"],
                    "start": window.start.isoformat(),
                    "end": window.end.isoformat(),
                    "status": task.get("status") or "pending",
                    "items": int(task.get("items_count") or 0),
                    "error": task.get("error_message") or "",
                }
            )
        events.append(
            {
                "name": job.name,
                "keyword": job.keyword_expression,
                "start": job.start.isoformat(),
                "end": job.end.isoformat(),
                "filename": f"{job.output_stem}.xlsx",
                "windows": windows,
            }
        )
    manifest = {"id": folder.name, "submission_id": submission_id, "created_at": created_at, "label": label, "events": events}
    write_manifest(folder / MANIFEST_NAME, manifest)
    note_events = []
    for event in events:
        note_events.append(
            {
                **{key: event[key] for key in ("name", "filename", "keyword", "start", "end")},
                "status": "已提交",
                "items": 0,
                "xlsx": "尚未写出",
                "detail": "",
            }
        )
    (folder / NOTE_NAME).write_text(render_note(manifest, note_events), encoding="utf-8")
    print(f"SUBMISSION={folder.resolve()}")
    return folder


def _refresh_submission(client: httpx.Client, api_base: str, api_key: str, folder: Path) -> str:
    """同步任务状态并返回可读进度（兼容 local 用 tab 判定是否结束）。"""
    events = _sync_submission(client, api_base, api_key, folder)
    from batch.submission import format_progress_line

    lines = []
    for event in events:
        # 首列仍用 tab，供 _submission_finished 解析 status
        pretty = format_progress_line(event)
        lines.append(f"{event['name']}\t{event['status']}\t{event['items']}\t{event['xlsx']}\t{pretty}")
    return "\n".join(lines)


@lru_cache(maxsize=512)
def _count_export(path: Path, size: int, mtime_ns: int) -> int:
    """按文件版本缓存实际行数，轮询时避免重复读取已完成的大表。"""
    from openpyxl import load_workbook

    book = load_workbook(path, read_only=True)
    try:
        return sum(max(0, sum(1 for _ in sheet.values) - 1) for sheet in book)
    finally:
        book.close()


def _sync_submission(client: httpx.Client, api_base: str, api_key: str, folder: Path) -> list[dict]:
    from batch.submission import MANIFEST_NAME, NOTE_NAME, event_rollup, read_manifest, render_note

    manifest = read_manifest(folder / MANIFEST_NAME)
    note_events = []
    for event in manifest["events"]:
        windows = []
        for window in event["windows"]:
            response = client.get(f"{api_base}/v1/tasks/{window['task_id']}", headers=_headers(api_key))
            response.raise_for_status()
            task = response.json()
            windows.append(
                {
                    "task_id": window["task_id"],
                    "start": window["start"],
                    "end": window["end"],
                    "status": task.get("status") or "pending",
                    "items": int(task.get("items_count") or 0),
                    "error": task.get("error_message") or "",
                    "day_count": int(task.get("day_count") or 0),
                    "started_at": task.get("started_at"),
                }
            )
        xlsx_path = folder / event["filename"]
        rolled = event_rollup(windows, xlsx_exists=xlsx_path.exists())
        count = 0
        if rolled["ready_ids"]:
            if xlsx_path.exists():
                stat = xlsx_path.stat()
                count = _count_export(xlsx_path, stat.st_size, stat.st_mtime_ns)
            else:
                count = write_merged_excel([UUID(item) for item in rolled["ready_ids"]], xlsx_path, input_name=event["name"])
            if count > 0:
                rolled["xlsx"] = "已写出"
            else:
                rolled["xlsx"] = "未生成"
                rolled["status"] = "导出失败"
                rolled["detail"] = (rolled["detail"] + " 入库非零但导出为空").strip()
        note_events.append(
            {
                "name": event["name"],
                "filename": event["filename"],
                "keyword": event["keyword"],
                "start": event["start"],
                "end": event["end"],
                "status": rolled["status"],
                "items": rolled["items"],
                "exported": count,
                "xlsx": rolled["xlsx"],
                "detail": rolled["detail"],
            }
        )
    (folder / NOTE_NAME).write_text(render_note(manifest, note_events), encoding="utf-8")
    return note_events


def load_submission(args):
    import json
    from datetime import date

    spec = (json.loads(Path(args.spec).read_text(encoding="utf-8-sig"))
            if getattr(args, "spec", None) else vars(args))
    if spec.get("excel"):
        path = Path(spec["excel"])
        jobs = load_events(path)
        if not jobs:
            raise ValueError(f"{path.name} 没有可提交的事件")
        return jobs, spec.get("label") or path.stem
    if not all(spec.get(k) for k in ("name", "keyword", "start", "end")):
        raise ValueError("单任务需要 --name --keyword --from --to，或提供 --spec")
    start, end = date.fromisoformat(spec["start"]), date.fromisoformat(spec["end"])
    if start > end:
        raise ValueError("开始日期晚于结束日期")
    name = spec["name"]
    job = EventJob(name, 1, name, spec["keyword"], start, end, safe_filename(name))
    return [job], name


async def preflight_jobs(jobs, accepted):
    from contextlib import AsyncExitStack
    from datetime import datetime, time
    from download_only import load_config, open_search

    sid = os.environ.get("MELTWATER_SEARCH_ID") if browser_mode() else DEFAULT_SEARCH_ID
    if not browser_mode() and not sid:
        raise PreflightError("缺少批量任务的默认 Search ID，预检已停止")
    config = load_config()
    settings = config.get("worker", {})
    async with AsyncExitStack() as stack:
        client, template = await open_search(stack, config, settings, sid)
        if browser_mode():
            sid = client.verification_search_id
        events = [Event(
            job.name, datetime.combine(job.start, time.min), datetime.combine(job.end, time(23, 59, 59)),
            dict(search_id=sid, custom_query=template, keywords=job.keyword_expression,
                 sources=None, countries=None, sort_by=settings.get("sort_by") or DEFAULT_SORT_BY),
        ) for job in jobs]
        await check_daily_totals(client, events, accepted=accepted)


def check_batch(args, jobs):
    import asyncio

    asyncio.run(preflight_jobs(jobs, args.accept_daily_cap))


def submit_checked(jobs, label, out_root):
    api_base, api_key = _api()
    with httpx.Client(timeout=120.0) as client:
        return _enqueue(client, api_base, api_key, jobs, label, out_root)


def cmd_submit(args: argparse.Namespace) -> int:
    jobs, label = load_submission(args)
    check_batch(args, jobs)
    if not args.preflight_only:
        args.submission = submit_checked(jobs, label, output_root(args.out))
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    folder = _submission_path(args.submission)
    api_base, api_key = _api()
    with httpx.Client(timeout=120.0) as client:
        print(_refresh_submission(client, api_base, api_key, folder))
    return 0


def cmd_list(args: argparse.Namespace) -> int:
    from batch.submission import MANIFEST_NAME, list_submission_dirs, read_manifest

    out_root = output_root(args.out)
    found = list_submission_dirs(out_root)
    if not found:
        print(f"没有提交: {out_root}")
        return 0
    for folder in found:
        manifest = read_manifest(folder / MANIFEST_NAME)
        print(f"{folder.name}\t{manifest.get('created_at')}\t{len(manifest.get('events') or [])} 个事件")
    return 0


def _submission_path(raw: str) -> Path:
    path = Path(raw).expanduser().resolve()
    if not (path / "submission.json").is_file():
        raise RuntimeError(f"找不到提交目录: {path}")
    return path


def cmd_run(args: argparse.Namespace) -> int:
    inbox = Path(args.inbox)
    files = list_input_excels(inbox)
    if not files:
        print(f"输入目录没有 xlsx: {inbox}", file=sys.stderr)
        return 1
    batches = [(path, *load_submission(argparse.Namespace(excel=str(path)))) for path in files]
    check_batch(args, [job for _, jobs, _ in batches for job in jobs])
    if args.preflight_only:
        return 0
    failed = 0
    for path, jobs, label in batches:
        try:
            submit_checked(jobs, label, output_root(args.out))
        except Exception as exc:
            failed += 1
            print(f"[ERROR] {path.name}: {exc}", file=sys.stderr)
    return 1 if failed else 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="独立下载：提交到服务器队列，完成后写出 xlsx 和说明")
    sub = parser.add_subparsers(dest="command", required=True)
    submit = sub.add_parser("submit", help="逐日预检通过后提交单任务或一个 Excel")
    submit.add_argument("--excel", help="批量 Excel 路径")
    submit.add_argument("--label", help="批量结果目录名，默认用 Excel 文件名")
    submit.add_argument("--spec", help="JSON 提交说明，供本机脚本传入，避免命令行转义")
    submit.add_argument("--name", help="单任务事件名称")
    submit.add_argument("--keyword", help="单任务关键词表达式")
    submit.add_argument("--from", dest="start", help="单任务开始日期 YYYY-MM-DD")
    submit.add_argument("--to", dest="end", help="单任务结束日期 YYYY-MM-DD")
    submit.add_argument("--out", default="outputs")
    add_options(submit)
    submit.set_defaults(func=cmd_submit)
    status = sub.add_parser("status", help="查看提交进度；已完成的事件会写出 xlsx")
    status.add_argument("--submission", required=True, help="提交目录，如 outputs/20260921-1505-事件名")
    status.set_defaults(func=cmd_status)
    listing = sub.add_parser("list", help="列出最近的提交目录")
    listing.add_argument("--out", default="outputs")
    listing.set_defaults(func=cmd_list)
    run = sub.add_parser("run", help="提交输入目录中的全部 xlsx，不等待采集结束")
    run.add_argument("--inbox", default=str(_ROOT / "standalone"))
    run.add_argument("--out", default="outputs")
    add_options(run)
    run.set_defaults(func=cmd_run)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return int(args.func(args))
    except PreflightError as exc:
        print(str(exc), file=sys.stderr)
        return exc.exit_code
    except Exception as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
