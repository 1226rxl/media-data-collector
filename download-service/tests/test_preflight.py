"""Validate the daily limit decision without contacting Meltwater, Docker or Postgres."""
import asyncio
from datetime import datetime
import json
from unittest.mock import AsyncMock, Mock

import openpyxl
import pytest
import download_only
from batch import cli, local
from scraper.api_client import MeltwaterAPIClient
from scraper.preflight import DailyLimitExceeded, PreflightError, read_total
from tests.test_news_title import synthetic_template


@pytest.fixture
def offline(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    client = MeltwaterAPIClient(None)
    client.access_token = "synthetic"
    monkeypatch.setattr(download_only, "load_config", lambda: {"worker": {}})
    monkeypatch.setattr(download_only, "open_search", AsyncMock(return_value=(client, synthetic_template())))
    monkeypatch.setattr(download_only, "collect_day", AsyncMock(return_value=[]))
    monkeypatch.setattr(download_only, "open_checkpoint", Mock(side_effect=AssertionError("no checkpoint")))
    monkeypatch.setattr(cli, "DEFAULT_SEARCH_ID", "12345")
    monkeypatch.setattr(cli, "submit_checked", Mock())
    monkeypatch.setattr(local, "_standalone_env", lambda: {"STANDALONE_API_BASE": "http://localhost:18001"})
    monkeypatch.setattr(local, "_ensure_docker", Mock(side_effect=AssertionError("no worker")))
    def respond(*totals):
        client._post_msearch = AsyncMock(side_effect=[
            {"ok": True, "status": 200, "body": {"response": {"total": n, "hits": []}}}
            for n in totals
        ])
        return client._post_msearch
    return respond


def direct(**options):
    args = dict(search_id="12345", from_date=datetime(2025, 12, 1, 10, 30),
                to_date=datetime(2025, 12, 3, 8), keywords="test", languages="en")
    args.update(options)
    asyncio.run(download_only.download_data(**args))


def test_one_day_news_example_preflight_only(offline, capsys, tmp_path):
    from tests.test_news_title import EXPRESSION, LANGUAGES, assert_scope
    post = offline(7)
    direct(from_date=datetime(2025, 12, 1), to_date=datetime(2025, 12, 1, 23, 59, 59),
           keywords=None, mw_operators=EXPRESSION, sources="news", languages=LANGUAGES,
           preflight_only=True)
    post.assert_awaited_once()
    query = post.await_args.args[0]
    day = assert_scope(query)
    assert day["from"] == "2025-11-30T16:00:00.000Z"
    assert day["to"] == "2025-12-01T15:59:59.999Z"
    pagination = query["requests"][0]["request"]["pagination"]
    assert pagination["sort"] == {"on": "relevance", "order": "desc"}
    assert pagination["limit"] == 1
    assert "DAILY_TOTAL=" in capsys.readouterr().out
    download_only.collect_day.assert_not_awaited()
    download_only.open_checkpoint.assert_not_called()
    assert not (tmp_path / "outputs").exists()


def test_preflight_denial_is_not_a_zero_count(offline, capsys):
    post = offline()
    post.side_effect = PermissionError("[ACCESS_DENIED] private-detail")
    with pytest.raises(PreflightError, match="ACCESS_DENIED") as error:
        direct()
    assert "private-detail" not in str(error.value)
    post.assert_awaited_once()
    assert "DAILY_TOTAL=" not in capsys.readouterr().out
    download_only.collect_day.assert_not_awaited()


def test_over_limit_collects_every_total_before_pausing(offline, capsys, tmp_path):
    post = offline(10001, 17000, 2)
    with pytest.raises(DailyLimitExceeded) as result:
        direct(resume=True)
    assert result.value.exit_code == 3
    rows = [json.loads(line.split("=", 1)[1]) for line in capsys.readouterr().out.splitlines()
            if line.startswith("DAILY_TOTAL=")]
    assert [r["excess"] for r in rows] == [1, 7000, 0]
    requests = [call.args[0]["requests"][0]["request"] for call in post.await_args_list]
    assert len(requests) == 3
    assert all(r["pagination"]["limit"] == 1 and r["pagination"]["start"] == 0 for r in requests)
    assert all(r["pagination"]["sort"] == {"on": "relevance", "order": "desc"} for r in requests)
    assert requests[0]["query"]["and"][-1]["date"]["from"] == "2025-12-01T02:30:00.000Z"
    assert requests[-1]["query"]["and"][-1]["date"]["to"] == "2025-12-03T00:00:00.999Z"
    download_only.collect_day.assert_not_awaited()
    download_only.open_checkpoint.assert_not_called()
    assert not (tmp_path / "outputs").exists()


def test_acceptance_rechecks_scope_and_counts(offline):
    offline(1, 15000, 0)
    with pytest.raises(DailyLimitExceeded) as pause:
        direct()
    decision = pause.value.report_id
    offline(1, 15001, 0)
    with pytest.raises(DailyLimitExceeded):
        direct(accept_daily_cap=decision)
    offline(1, 15000, 0)
    with pytest.raises(DailyLimitExceeded):
        direct(languages="zh-Hans", accept_daily_cap=decision)
    download_only.collect_day.assert_not_awaited()
    offline(1, 15000, 0)
    direct(accept_daily_cap=decision)
    assert download_only.collect_day.await_count == 3


def test_explicit_date_sort_kept_for_preflight_and_collection(offline, monkeypatch):
    post = offline(42)
    monkeypatch.setattr("sys.argv", ["download_only.py", "--search-id", "12345",
                                    "--keywords", "demo", "--sort", "date",
                                    "--from", "2025-12-01", "--to", "2025-12-01"])
    assert download_only.main() == 0
    request = post.await_args.args[0]["requests"][0]["request"]
    assert request["pagination"]["sort"] == {"on": "date", "order": "desc"}
    assert download_only.collect_day.await_args.kwargs["sort_by"] == "date"


def test_boundary_and_preview(offline):
    offline(0, 9999, 10000)
    direct(preflight_only=True)
    download_only.collect_day.assert_not_awaited()
    offline(0, 9999, 10000)
    direct()
    assert download_only.collect_day.await_count == 3


@pytest.mark.parametrize("total", [None, True, -1, 1.5, "unknown", {"value": 10000, "relation": "gte"}])
def test_unreliable_count_never_starts_download(offline, monkeypatch, total):
    offline(total)
    monkeypatch.setattr("sys.argv", ["download_only.py", "--search-id", "12345", "--keywords", "demo",
                                     "--from", "2025-12-01", "--to", "2025-12-01"])
    assert download_only.main() == 4
    download_only.collect_day.assert_not_awaited()


def test_exact_totals_only():
    assert read_total({"response": {"total": "10001"}}) == 10001
    assert read_total({"response": {"total": {"value": 12, "relation": "eq"}}}) == 12
    assert read_total({"response": {"total": 0, "hits": [{"id": "a"}]}}) is None


def write_events(path, names):
    wb = openpyxl.Workbook()
    wb.active.append(["事件名称", "关键词表达式", "时间范围"])
    for name in names:
        wb.active.append([name, name, "2025-12-01 至 2025-12-01"])
    wb.save(path)
    wb.close()


@pytest.mark.parametrize("mode", ["local", "submit", "inbox"])
def test_whole_batch_pauses_before_enqueue(offline, mode, tmp_path):
    post = offline(1, 20000, 4)
    if mode == "inbox":
        write_events("a.xlsx", ["a"])
        write_events("b.xlsx", ["b", "c"])
        code = cli.main(["run", "--inbox", str(tmp_path)])
    else:
        write_events("events.xlsx", ["a", "b", "c"])
        code = (local.main(["run", "--excel", "events.xlsx"]) if mode == "local" else
                cli.main(["submit", "--excel", "events.xlsx"]))
    assert code == 3
    assert post.await_count == 3
    download_only.open_search.assert_awaited_once()
    local._ensure_docker.assert_not_called()
    cli.submit_checked.assert_not_called()


def test_batch_only_submits_after_all_checks(offline):
    write_events("ok.xlsx", ["a", "b"])
    offline(2000, 9000)
    assert cli.main(["submit", "--excel", "ok.xlsx", "--preflight-only"]) == 0
    cli.submit_checked.assert_not_called()
    post = offline(2000, 9000)
    assert cli.main(["submit", "--excel", "ok.xlsx"]) == 0
    assert post.await_count == 2
    for call in post.await_args_list:
        assert call.args[0]["requests"][0]["request"]["pagination"]["sort"] == {
            "on": "relevance", "order": "desc"}
    cli.submit_checked.assert_called_once()
    assert [j.name for j in cli.submit_checked.call_args.args[0]] == ["a", "b"]
