"""Exercise actual exporters with synthetic input and in-process transports."""
import asyncio
from contextlib import asynccontextmanager, nullcontext
from datetime import datetime
import json
from pathlib import Path
import pytest
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import openpyxl

import download_only
from batch import cli, export, local
from batch.jobs import load_events
from db import cache
from utils import paths


def check_excel(path, doc_id):
    book = openpyxl.load_workbook(path, read_only=True)
    try:
        header, record = list(book.active.values)
        assert len(header) == 51 and header[0] == "Date" and header[-1] == "Document ID"
        assert record[-1] == doc_id
    finally:
        book.close()


def test_direct_two_projects_and_override(tmp_path, monkeypatch):
    monkeypatch.setattr(download_only, "check_daily_totals", AsyncMock())
    @asynccontextmanager
    async def browser(config):
        yield SimpleNamespace(login=AsyncMock(return_value=True))

    @asynccontextmanager
    async def runtime(*args):
        yield SimpleNamespace(ensure_token=AsyncMock(return_value=True))

    monkeypatch.setattr(paths, "_project_root", tmp_path / "service")
    paths.get_data_path("intercepted_msearch_12345.json").write_text('{"requests":[]}')
    monkeypatch.setattr(download_only, "BrowserSession", browser)
    monkeypatch.setattr(download_only, "open_api_client", runtime)
    monkeypatch.setattr(download_only, "load_config", lambda: {
        "output": {"dir": "data", "format": "excel", "filename": "sample"},
        "scraper": {"search_id": "12345"},
    })
    start = datetime(2025, 1, 1)
    for name, out in [("项目 A", None), ("项目 B", None), ("项目 B", "指定目录")]:
        project = tmp_path / name
        project.mkdir(exist_ok=True)
        monkeypatch.chdir(project)
        doc_id = name + (out or "")
        items = [{"title": "synthetic", "document_id": doc_id}]
        monkeypatch.setattr(download_only, "collect_day", AsyncMock(return_value=items))
        asyncio.run(download_only.download_data(from_date=start, to_date=start, out=out))
        folder, = (project / (out or "outputs")).iterdir()
        assert json.loads(next(folder.glob("*.json")).read_text(encoding="utf-8")) == items
        check_excel(next(folder.glob("*.xlsx")), doc_id)
    assert not list((tmp_path / "service").rglob("*.xlsx"))


def test_batch_submission_and_export(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "preflight_jobs", AsyncMock())
    monkeypatch.setattr(cli, "_api", lambda: ("https://example.invalid", "synthetic"))
    refs = set()
    real_client = httpx.Client
    def transport(request):
        if request.method == "POST":
            ref = json.loads(request.content)["external_ref"]
            assert ref not in refs
            refs.add(ref)
            return httpx.Response(200, json={"id": str(uuid4())})
        if request.url.path.endswith("/tasks"):
            return httpx.Response(200, json={"items": []})
        return httpx.Response(200, json={"status": "completed", "items_count": 1})
    monkeypatch.setattr(httpx, "Client", lambda **kw: real_client(
        transport=httpx.MockTransport(transport), trust_env=False))
    monkeypatch.setattr(export, "iter_task_documents", lambda task: [SimpleNamespace(document_id="sample")])
    for project_name, out in [("A", None), ("B", None), ("C", "custom")]:
        project = tmp_path / project_name
        project.mkdir()
        monkeypatch.chdir(project)
        args = cli.build_parser().parse_args(["submit", "--name", "同名", "--keyword", "demo",
            "--from", "2025-01-01", "--to", "2025-01-02"] + (["--out", out] if out else []))
        assert cli.cmd_submit(args) == 0
        folder = args.submission
        assert folder.parent == project / (out or "outputs")
        assert (folder / "submission.json").is_file()
        assert cli.main(["status", "--submission", str(folder.relative_to(project))]) == 0
        assert (folder / "说明.txt").is_file()
        check_excel(folder / "同名.xlsx", "sample")
    assert len(refs) == 3
    assert local.build_parser().parse_args(["run"]).out == "outputs"


def test_cache_scope_and_collision(tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "_project_root", tmp_path)
    monkeypatch.setattr(cache, "get_cache", lambda key: key)
    monkeypatch.setenv("MELTWATER_USERNAME", "a@example.invalid")
    first = (paths.get_data_path("sample.json"), cache.get_token(), cache.get_intercept("1"))
    monkeypatch.setenv("MELTWATER_USERNAME", "b@example.invalid")
    second = (paths.get_data_path("sample.json"), cache.get_token(), cache.get_intercept("1"))
    assert all(a != b for a, b in zip(first, second))
    assert paths.run_directory(tmp_path, "same") != paths.run_directory(tmp_path, "same")


def test_windows_event_names(tmp_path):
    book = openpyxl.Workbook()
    book.active.append(["事件名称", "关键词表达式", "时间范围"])
    for name in ["a" * 80, "A" * 80, "CON", "test", "test", "test-2"]:
        book.active.append([name, "demo", "2025-01-01 至 2025-01-02"])
    path = tmp_path / "input.xlsx"
    book.save(path)
    names = [job.output_stem.casefold() for job in load_events(path)]
    assert len(set(names)) == 6 and "con" not in names and max(map(len, names)) <= 80


def test_batch_local_uses_own_receipt(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(local, "_ROOT", tmp_path / "service")
    monkeypatch.setattr(local, "_standalone_env", lambda: {
        "STANDALONE_API_BASE": "http://127.0.0.1:18001", "STANDALONE_API_KEY": "dummy"})
    monkeypatch.setattr(local, "_ensure_docker", lambda env: None)
    monkeypatch.setattr(local, "_ensure_db", lambda env: None)
    monkeypatch.setattr(local, "_api_healthy", lambda base: True)
    monkeypatch.setattr(local, "_start_process", lambda *a: SimpleNamespace(poll=lambda: None))
    monkeypatch.setattr(local, "_stop_process", lambda *a: None)
    monkeypatch.setattr(local.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(httpx, "Client", lambda **kwargs: nullcontext())
    monkeypatch.setattr(cli, "preflight_jobs", AsyncMock())
    def submit(jobs, label, out_root):
        assert out_root == tmp_path / "outputs"
        other = out_root / "other"
        other.mkdir(parents=True)
        (other / "submission.json").write_text("{}")
        return out_root / "own"
    def refresh(client, base, key, folder):
        assert folder == tmp_path / "outputs/own"
        return "demo\t已完成\t1\t已写出"
    monkeypatch.setattr(cli, "submit_checked", submit)
    monkeypatch.setattr(cli, "_refresh_submission", refresh)
    assert local.main(["run", "--name", "test", "--keyword", "demo",
                       "--from", "2025-12-01", "--to", "2025-12-02"]) == 0


def test_missing_login_rejected_before_browser(monkeypatch):
    monkeypatch.setattr(download_only, "load_config", lambda: {"auth": {}})
    with pytest.raises(ValueError, match="MELTWATER_USERNAME"):
        asyncio.run(download_only.download_data(search_id="12345"))
