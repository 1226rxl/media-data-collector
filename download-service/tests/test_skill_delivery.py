"""Offline checks for direct collection and standalone batch delivery."""
import asyncio
from contextlib import nullcontext
from datetime import datetime
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import httpx
import pytest

import download_only
from batch import cli, export
from batch.submission import event_rollup
from db import tasks
from db.models import TaskStatus
from scraper.api_client import MeltwaterAPIClient
from scraper.collection import collect_day
from services import executor


def template():
    leaf = {"type": "any", "anyQueries": [
        {"fields": ["body.title"], "values": ["old"], "type": "words"},
        {"field": "body.contentTags", "values": ["old"], "type": "terms"},
    ]}
    old_site = {"fields": ["metaData.analyzedUrl"], "values": ["old.invalid"], "type": "words"}
    rune = {"allQueries": [leaf, old_site]}
    return {"requests": [{"request": {"query": {"and": [
        {"lowLevel": {"rune": rune}}, {"date": {"from": "", "to": ""}},
    ]}, "pagination": {}}}]}


@pytest.mark.parametrize("strict", [True, False])
@pytest.mark.parametrize("op", [" ", " AND ", " NOT "])
def test_site_scope_survives_daily_query(strict, op):
    text = "(教育 OR 科研)" + op + "site:example.org"
    day = datetime(2026, 1, 1)
    query = MeltwaterAPIClient(None)._materialize_day_query(
        "1", day, day, 100, "date", template(), None if strict else text,
        None, None, text if strict else None,
    )
    tree = query["requests"][0]["request"]["query"]["and"][0]["lowLevel"]["rune"]
    assert "old.invalid" not in str(tree)
    inner = tree["allQueries"][0]["anyQueries"][0]["allQueries"][0]
    if op == " NOT ":
        assert inner["type"] == "not"
        assert "example.org" not in str(inner["matchQuery"])
        positive, site = inner["matchQuery"], inner["notMatchQuery"]["allQueries"][0]
    else:
        positive, site = inner["allQueries"]
    assert "教育" in str(positive) and "科研" in str(positive)
    assert site["anyQueries"][0]["fields"] == ["metaData.analyzedUrl"]
    assert site["anyQueries"][0]["values"] == ["example.org"]


@pytest.mark.parametrize("text", ["教育 site:", "教育 AND", "教育)", "(教育", '"教育'])
def test_invalid_expression_rejected(text):
    with pytest.raises(ValueError):
        MeltwaterAPIClient(None)._inject_keywords(template(), text)


@pytest.mark.parametrize("end, expected", [
    ("2026-01-01", "23:59:59"), ("2026/01/01", "23:59:59"),
    ("2026-01-01 00:00", "00:00:00"), ("2026-01-01 10:11:12", "10:11:12"),
])
def test_date_only_cli_inclusive(monkeypatch, end, expected):
    download = AsyncMock()
    monkeypatch.setattr(download_only, "download_data", download)
    monkeypatch.setattr("sys.argv", ["download_only.py", "--from", "2026-01-01", "--to", end])
    assert download_only.main() == 0
    assert download.await_args.kwargs["from_date"] == datetime(2026, 1, 1)
    assert download.await_args.kwargs["to_date"] == datetime.fromisoformat("2026-01-01T" + expected)


def test_country_and_source_are_required_alongside_keywords():
    day = datetime(2026, 1, 1)
    query = MeltwaterAPIClient(None)._materialize_day_query(
        "1", day, day, 100, "date", template(), "教育 site:example.org",
        ["twitter"], ["jp", "us"],
    )
    clauses = query["requests"][0]["request"]["query"]["and"][0]["lowLevel"]["rune"]["allQueries"]
    assert "example.org" in str(clauses[0])
    assert "twitter" in str(clauses[1])
    assert clauses[2] == {"field": "metaData.source.location.countryCode",
                          "type": "terms", "values": ["jp", "us"]}


@pytest.mark.parametrize("sources,countries", [(["news"], None), (None, ["jp"])])
def test_unavailable_filter_stops_collection(sources, countries):
    day = datetime(2026, 1, 1)
    with pytest.raises(ValueError, match="过滤"):
        MeltwaterAPIClient(None)._materialize_day_query(
            "1", day, day, 100, "date", None, None, sources, countries,
        )


def test_premature_empty_page_without_checkpoint(monkeypatch):
    client = MeltwaterAPIClient(None)
    monkeypatch.setattr(client, "_materialize_day_query", lambda **kwargs: {})
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    client.msearch = AsyncMock(side_effect=[
        ([{"document_id": "a"}], {"response": {"total": 2, "nextPagination": {"start": 1}}}),
        ([], {"response": {"total": 0}}),
    ])
    day = datetime(2026, 1, 1)
    with pytest.raises(RuntimeError, match="采集未完成"):
        asyncio.run(collect_day(client, day, day, search_id="1", require_complete=True))


def test_failed_day_is_reported_after_other_days(monkeypatch):
    client = SimpleNamespace(load_recent_cached_token=lambda: True)
    monkeypatch.setattr(executor, "BrowserSession", lambda cfg: nullcontext(object()))
    monkeypatch.setattr(executor, "open_api_client", lambda *args: nullcontext(client))
    monkeypatch.setattr(executor, "_load_custom_query", lambda search: template())
    monkeypatch.setattr(executor, "_run_db", AsyncMock(return_value=1))
    visited = []

    async def collect(api, start, end, **kwargs):
        visited.append(start.day)
        assert kwargs["require_complete"]
        if start.day == 1:
            raise RuntimeError("incomplete page")

    monkeypatch.setattr(executor, "collect_day", collect)
    task = SimpleNamespace(id=uuid4(), search_id="1", caller_id="standalone", request_payload={},
                           keyword_expression="demo", from_date=datetime(2026, 1, 1),
                           to_date=datetime(2026, 1, 2, 23))
    with pytest.raises(RuntimeError, match="2026-01-01"):
        asyncio.run(executor.execute_task(task, {"worker": {"day_concurrency": 1}}))
    assert visited == [1, 2]


@pytest.mark.parametrize("caller, linked, status", [
    ("standalone", 3, TaskStatus.partial), ("standalone", 0, TaskStatus.failed),
    ("regional", 3, TaskStatus.completed),
])
def test_failure_with_documents(monkeypatch, caller, linked, status):
    session = Mock()
    task = SimpleNamespace(caller_id=caller, items_count=0)
    session.get.return_value = task
    session.scalar.return_value = linked
    monkeypatch.setattr(tasks, "get_db_session", lambda: nullcontext(session))
    tasks.fail_task(uuid4(), "missed day")
    assert (task.status, task.items_count) == (status, linked)
    assert task.error_message == ("missed day" if caller == "standalone" else None)


@pytest.mark.parametrize("error,count,status", [
    (None, 0, TaskStatus.completed),
    (RuntimeError("missing day"), 2, TaskStatus.partial),
    (RuntimeError("missing day"), 0, TaskStatus.failed),
])
def test_standalone_worker_terminal_status(monkeypatch, error, count, status):
    import worker

    task = SimpleNamespace(id=uuid4(), caller_id="standalone", items_count=0, request_payload={})
    session = Mock()
    session.get.return_value = task
    session.scalar.return_value = count
    monkeypatch.setattr(tasks, "get_db_session", lambda: nullcontext(session))
    monkeypatch.setattr(tasks, "reset_stuck_tasks", lambda: [])
    monkeypatch.setattr(tasks, "recover_failed_tasks_with_documents", lambda: [])
    monkeypatch.setattr(tasks, "claim_next_pending_task", lambda: task)
    monkeypatch.setattr(tasks, "mark_execute_started", Mock())
    monkeypatch.setattr(worker, "is_standalone_mode", lambda: True)
    monkeypatch.setattr(worker, "stats_repo", None)
    monkeypatch.setattr(worker, "redis_ctl", Mock(is_rate_limited=lambda: False))
    monkeypatch.setattr(worker.doc_repo, "count_documents_for_task", lambda key: count)
    monkeypatch.setattr(worker, "execute_task", AsyncMock(return_value=count, side_effect=error))
    assert asyncio.run(worker.run_once({}))
    assert (task.status, task.items_count) == (status, count)


def test_project_output_override(tmp_path, monkeypatch):
    monkeypatch.setattr(download_only, "check_daily_totals", AsyncMock())
    cache = tmp_path / "query.json"
    cache.write_text('{"requests": []}', encoding="utf-8")
    monkeypatch.setattr(download_only, "get_data_path", lambda filename: cache)
    monkeypatch.setattr(download_only, "load_config", lambda: {"output": {"format": "excel"}})
    monkeypatch.setattr(download_only, "BrowserSession",
                        lambda cfg: nullcontext(SimpleNamespace(login=AsyncMock(return_value=True))))
    monkeypatch.setattr(download_only, "open_api_client",
                        lambda *args: nullcontext(SimpleNamespace(ensure_token=AsyncMock(return_value=True))))
    rows = [{"document_id": "001"}]
    monkeypatch.setattr(download_only, "collect_day", AsyncMock(return_value=rows))
    monkeypatch.chdir(tmp_path)
    day = datetime(2026, 1, 1)
    asyncio.run(download_only.download_data(search_id="12345", from_date=day, to_date=day,
                                             out="本次 结果", output_format="json"))
    file, = (tmp_path / "本次 结果").glob("*/*.json")
    assert json.loads(file.read_text(encoding="utf-8")) == rows


def test_zero_and_failure_are_distinct():
    assert event_rollup([{"status": "completed", "items": 0}], xlsx_exists=False)["status"] == "零命中"
    failed = event_rollup([{"status": "failed", "error": "timeout"}], xlsx_exists=False)
    assert "失败" in failed["status"] and "timeout" in failed["detail"]


def test_partial_export_rechecked_after_dedup(tmp_path, monkeypatch):
    ids = [str(uuid4()) for _ in range(3)]
    windows = [{"start": str(i), "end": str(i), "task_id": key} for i, key in enumerate(ids)]
    event = dict(name="test", keyword="demo", start="0", end="2", filename="test.xlsx", windows=windows)
    (tmp_path / "submission.json").write_text(json.dumps({"events": [event]}), encoding="utf-8")
    statuses = dict(zip(ids, ["completed", "partial", "failed"]))

    def reply(request):
        status = statuses[request.url.path.split("/")[-1]]
        return httpx.Response(200, json={"status": status, "items_count": 0 if status == "failed" else 2,
                                         "error_message": "" if status == "completed" else "timeout"})

    def documents(key):
        assert str(key) in ids[:2]
        return [SimpleNamespace(document_id=doc) for doc in ("common", str(key))]

    monkeypatch.setattr(export, "iter_task_documents", documents)
    with httpx.Client(transport=httpx.MockTransport(reply)) as client:
        for _ in range(2):
            row, = cli._sync_submission(client, "https://example.invalid", "test", tmp_path)
            assert (row["status"], row["items"], row["exported"]) == ("部分成功", 4, 3)
            assert "timeout" in row["detail"]
    assert (tmp_path / "test.xlsx").is_file()
