import asyncio
from datetime import datetime
from unittest.mock import AsyncMock

import pytest

from scraper import api_client, collection


START = datetime(2026, 1, 1)
END = datetime(2026, 1, 1, 23, 59, 59)


def page(items, total, next_offset=None):
    pagination = {"start": next_offset} if next_offset is not None else None
    return items, {"response": {"total": total, "nextPagination": pagination}}


@pytest.fixture
def client(monkeypatch):
    client = api_client.MeltwaterAPIClient(None)
    monkeypatch.setattr(client, "_materialize_day_query", lambda **kwargs: {})
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    return client


def test_resume_reuses_committed_page_after_repeated_timeout(client, tmp_path):
    path = tmp_path / "resume.sqlite"
    client.msearch = AsyncMock(side_effect=[
        page([{"document_id": "first"}], 2, 1),
        *[([], {"_retryable": True, "_msearch_error": "timeout"})] * 4,
    ])
    with collection.open_checkpoint(path) as checkpoint:
        with pytest.raises(RuntimeError, match="采集未完成"):
            asyncio.run(collection.collect_day(
                client, START, END, checkpoint=checkpoint, search_id="x", limit=100,
            ))
        assert [item["document_id"] for item in checkpoint.items()] == ["first"]

    client.msearch = AsyncMock(return_value=page([{"document_id": "second"}], 2))
    with collection.open_checkpoint(path) as checkpoint:
        asyncio.run(collection.collect_day(
            client, START, END, checkpoint=checkpoint, search_id="x", limit=100,
        ))
        assert client.msearch.await_args.kwargs["start"] == 1
        assert [item["document_id"] for item in checkpoint.items()] == ["first", "second"]


def test_split_uses_non_overlapping_windows_and_shared_cap(client):
    client.msearch = AsyncMock(side_effect=[
        page([{"document_id": "probe"}], 8_000),
        page([{"document_id": f"new-{i}"} for i in range(6_000)], 6_000),
        page([{"document_id": f"old-{i}"} for i in range(6_000)], 6_000),
    ])
    result = asyncio.run(collection.collect_day(
        client, START, END, split_dense=True, search_id="x", sort_by="date",
    ))
    assert len(result) == 10_000
    assert result[0]["document_id"] == "new-0"
    assert result[-1]["document_id"] == "old-3999"
    _, newer, older = client.msearch.await_args_list
    assert newer.kwargs["from_date"].isoformat() == "2026-01-01T12:00:00"
    assert older.kwargs["to_date"].isoformat() == "2026-01-01T11:59:59"


def test_large_reported_total_does_not_trigger_split(client):
    client.msearch = AsyncMock(return_value=page(
        [{"document_id": str(i)} for i in range(10_001)], 10_001,
    ))
    result = asyncio.run(collection.collect_day(
        client, START, END, split_dense=True, search_id="x", sort_by="date",
    ))
    assert len(result) == 10_000
    client.msearch.assert_awaited_once()


@pytest.mark.parametrize(("page_size", "calls"), [(100, 10), (125, 8)])
def test_larger_page_reduces_requests_without_changing_results(client, page_size, calls):
    async def search(**kwargs):
        start = kwargs["start"]
        end = min(start + kwargs["limit"], 1_000)
        return page(
            [{"document_id": str(i)} for i in range(start, end)],
            1_000, end if end < 1_000 else None,
        )

    client.msearch = AsyncMock(side_effect=search)
    result = asyncio.run(collection.collect_day(
        client, START, END, search_id="x", limit=page_size,
    ))
    assert client.msearch.await_count == calls
    assert [item["document_id"] for item in result] == [str(i) for i in range(1_000)]
