"""A11 导出任务：网页请求只登记，真正写文件在单独进程里完成。"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from uuid import UUID, uuid4

from loguru import logger

from batch.a11_export import safe_export_stem

IMMEDIATE_MAX_DOCUMENTS = 20_000
_STALE_SECONDS = 120
_KEEP_HOURS = 24
_SCOPE = re.compile(r"^[A-Za-z0-9_-]{1,80}$")
_JOB = re.compile(r"^[0-9a-f]{32}$")

_PUBLIC_KEYS = (
    "job_id",
    "scope_key",
    "status",
    "mode",
    "document_count",
    "interaction_count",
    "interactions",
    "filename",
    "error",
    "created_at",
    "written",
)


class A11ExportError(Exception):
    def __init__(self, message: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.status_code = status_code


def export_mode(document_count: int) -> str:
    """大约 2 万条以内点了就下；更大的登记后即可离开页面。"""
    if document_count <= IMMEDIATE_MAX_DOCUMENTS:
        return "immediate"
    return "background"


def a11_export_root() -> Path:
    raw = os.environ.get("A11_EXPORT_ROOT", "").strip()
    if raw:
        return Path(raw)
    return Path(__file__).resolve().parent.parent / "out" / "a11-exports"


def normalize_scope_key(scope_key: str, task_ids: list[UUID]) -> str:
    key = (scope_key or "").strip()
    if _SCOPE.fullmatch(key):
        return key
    if not task_ids:
        raise A11ExportError("无效的导出范围", 400)
    raw = ",".join(sorted(str(item) for item in task_ids))
    return hashlib.sha1(raw.encode()).hexdigest()[:24]


def start_a11_export(task_ids: list[UUID], task_name: str, scope_key: str = "") -> dict:
    if not task_ids:
        raise A11ExportError("task_ids 不能为空", 400)
    from batch.a11_export import count_documents

    scope = normalize_scope_key(scope_key, task_ids)
    total = count_documents(task_ids)
    if total <= 0:
        raise A11ExportError("没有可导出的文献", 404)

    digest = _task_hash(task_ids)
    current = _latest_job(scope)
    if current and current.get("task_hash") == digest and current.get("status") in {"pending", "running"}:
        current = note_if_dead(current)
        if current.get("status") in {"pending", "running"}:
            return public_job(current)

    job_id = uuid4().hex
    now = _now()
    job = {
        "job_id": job_id,
        "scope_key": scope,
        "task_name": task_name or "",
        "task_ids": [str(item) for item in task_ids],
        "task_hash": digest,
        "filename": f"A11-{safe_export_stem(task_name)}.zip",
        "status": "pending",
        "mode": export_mode(total),
        "document_count": total,
        "interaction_count": None,
        "interactions": None,
        "written": 0,
        "error": None,
        "pid": None,
        "created_at": now,
        "updated_at": now,
        "finished_at": None,
    }
    _save(job)
    _write_json(_scope_path(scope), {"job_id": job_id})
    try:
        _spawn(job_id)
    except Exception as exc:
        job["status"] = "failed"
        job["error"] = "导出进程没有启动"
        _save(job)
        logger.exception("A11 导出进程启动失败 {}", job_id)
        raise A11ExportError("导出进程没有启动", 500) from exc
    return public_job(job)


def get_job_public(job_id: str) -> dict | None:
    job = _load(job_id)
    if not job:
        return None
    return public_job(note_if_dead(job))


def get_latest_public(scope_key: str) -> dict | None:
    key = (scope_key or "").strip()
    if not _SCOPE.fullmatch(key):
        return None
    job = _latest_job(key)
    if not job:
        return None
    return public_job(note_if_dead(job))


def export_file(job_id: str) -> tuple[Path, str] | None:
    job = _load(job_id)
    if not job or job.get("status") != "ready":
        return None
    path = _job_dir(job_id) / "export.zip"
    if not path.is_file():
        return None
    filename = str(job.get("filename") or "A11-采集任务.zip")
    return path, filename


def execute_job(job_id: str) -> None:
    job = _load(job_id)
    if not job or job.get("status") in {"ready", "failed"}:
        return
    job["status"] = "running"
    job["pid"] = os.getpid()
    _save(job)
    try:
        cleanup_old_jobs(keep_job_id=job_id)
        task_ids = [UUID(item) for item in job.get("task_ids") or []]
        dest = _job_dir(job_id) / "export.zip"

        def on_progress(written: int) -> None:
            current = _load(job_id) or job
            current["status"] = "running"
            current["pid"] = os.getpid()
            current["written"] = written
            _save(current)

        from batch.a11_export import iter_export_documents, write_a11_zip

        doc_count, interaction_count = write_a11_zip(
            iter_export_documents(task_ids),
            dest,
            on_progress=on_progress,
        )
        done = _load(job_id) or job
        done["status"] = "ready"
        done["document_count"] = doc_count
        done["written"] = doc_count
        done["interaction_count"] = interaction_count
        done["interactions"] = "included" if interaction_count else "empty"
        done["error"] = None
        done["pid"] = os.getpid()
        done["finished_at"] = _now()
        _save(done)
    except ValueError as exc:
        _fail(job_id, job, str(exc) or "导出失败")
    except Exception:
        logger.exception("A11 导出任务失败 {}", job_id)
        _fail(job_id, job, "导出失败，请稍后重试")


def note_if_dead(job: dict) -> dict:
    if job.get("status") not in {"pending", "running"}:
        return job
    pid = int(job.get("pid") or 0)
    age = _age_seconds(str(job.get("updated_at") or job.get("created_at") or ""))
    if pid and not _pid_alive(pid):
        job["status"] = "failed"
        job["error"] = "导出进程已中断"
        job["finished_at"] = _now()
        _save(job)
    elif not pid and age > _STALE_SECONDS:
        job["status"] = "failed"
        job["error"] = "导出进程没有启动"
        job["finished_at"] = _now()
        _save(job)
    return job


def public_job(job: dict) -> dict:
    return {key: job.get(key) for key in _PUBLIC_KEYS}


def cleanup_old_jobs(keep_job_id: str, max_age_hours: int = _KEEP_HOURS) -> None:
    root = a11_export_root() / "jobs"
    if not root.exists():
        return
    cutoff = time.time() - max_age_hours * 3600
    for child in root.iterdir():
        if not child.is_dir() or child.name == keep_job_id:
            continue
        try:
            data = _read_json(child / "status.json")
            if data and data.get("status") in {"pending", "running"}:
                continue
            if child.stat().st_mtime >= cutoff:
                continue
            shutil.rmtree(child, ignore_errors=True)
        except OSError:
            continue


def _spawn(job_id: str) -> None:
    log_path = _job_dir(job_id) / "worker.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_fp = open(log_path, "a", encoding="utf-8", buffering=1)
    kwargs: dict = {
        "cwd": str(Path(__file__).resolve().parent.parent),
        "env": os.environ.copy(),
        "stdin": subprocess.DEVNULL,
        "stdout": log_fp,
        "stderr": subprocess.STDOUT,
    }
    if os.name == "nt":
        kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        kwargs["start_new_session"] = True
    try:
        subprocess.Popen([sys.executable, "-m", "batch.a11_export_worker", job_id], **kwargs)
    finally:
        log_fp.close()


def _fail(job_id: str, fallback: dict, message: str) -> None:
    failed = _load(job_id) or fallback
    failed["status"] = "failed"
    failed["error"] = message[:200]
    failed["finished_at"] = _now()
    _save(failed)


def _latest_job(scope_key: str) -> dict | None:
    pointer = _read_json(_scope_path(scope_key))
    if not pointer:
        return None
    return _load(str(pointer.get("job_id") or ""))


def _load(job_id: str) -> dict | None:
    if not _JOB.fullmatch(job_id or ""):
        return None
    data = _read_json(_job_dir(job_id) / "status.json")
    if not data or data.get("job_id") != job_id:
        return None
    return data


def _save(job: dict) -> None:
    job["updated_at"] = _now()
    _write_json(_job_dir(str(job["job_id"])) / "status.json", job)


def _job_dir(job_id: str) -> Path:
    return a11_export_root() / "jobs" / job_id


def _scope_path(scope_key: str) -> Path:
    return a11_export_root() / "scopes" / f"{scope_key}.json"


def _write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)


def _read_json(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _task_hash(task_ids: list[UUID]) -> str:
    raw = ",".join(sorted(str(item) for item in task_ids))
    return hashlib.sha1(raw.encode()).hexdigest()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _age_seconds(stamp: str) -> float:
    if not stamp:
        return 0
    try:
        moment = datetime.fromisoformat(stamp)
    except ValueError:
        return 0
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - moment).total_seconds()


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes

        process_query = 0x1000
        still_active = 259
        handle = ctypes.windll.kernel32.OpenProcess(process_query, False, pid)
        if not handle:
            return False
        code = ctypes.c_ulong()
        ok = ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
        ctypes.windll.kernel32.CloseHandle(handle)
        return bool(ok) and code.value == still_active
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True
