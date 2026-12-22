import asyncio
import sqlite3
from datetime import datetime, timedelta
from unittest.mock import AsyncMock

import pytest

from scraper.api_client import MeltwaterAPIClient
from scraper.collection import collect_day, collect_days, open_checkpoint


def test_four_days_refill_slots_and_preserve_result_order():
    async def run():
        releases = [asyncio.Event() for _ in range(6)]
        started = []
        active = 0
        peak = 0

        async def collect(index, start, end):
            nonlocal active, peak
            started.append(index)
            active += 1
            peak = max(peak, active)
            await releases[index - 1].wait()
            active -= 1
            return index

        ranges = [(None, None)] * 6
        pending = asyncio.create_task(collect_days(ranges, collect, concurrency=20))
        while len(started) < 4:
            await asyncio.sleep(0)
        assert started == [1, 2, 3, 4]
        releases[1].set()
        while len(started) < 5:
            await asyncio.sleep(0)
        assert not releases[0].is_set()
        for release in releases:
            release.set()
        assert await pending == [1, 2, 3, 4, 5, 6]
        assert peak == 4

    asyncio.run(asyncio.wait_for(run(), 3))


def test_fatal_day_failure_cancels_and_joins_other_days():
    async def run():
        started = 0
        cancelled = []
        all_started = asyncio.Event()

        async def collect(index, start, end):
            nonlocal started
            started += 1
            if started == 4:
                all_started.set()
            await all_started.wait()
            if index == 1:
                raise RuntimeError("429 rate limited")
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.append(index)

        with pytest.raises(RuntimeError, match="429"):
            await collect_days([(None, None)] * 8, collect)
        assert sorted(cancelled) == [2, 3, 4]
        assert started == 4

    asyncio.run(asyncio.wait_for(run(), 3))


def test_parallel_days_each_keep_ten_thousand_and_their_own_pagination(monkeypatch):
    async def run():
        client = MeltwaterAPIClient(None, request_interval=0.001)
        monkeypatch.setattr(client, "_materialize_day_query", lambda **kwargs: {})
        calls = {}
        start = datetime(2026, 1, 1)
        ranges = [(start + timedelta(days=index), start + timedelta(days=index, hours=23)) for index in range(5)]

        async def search(**query):
            day = query["from_date"].date().isoformat()
            offset = query["start"]
            limit = query["limit"]
            calls.setdefault(day, []).append((offset, limit))
            await asyncio.sleep(0)
            return [
                {"document_id": f"{day}-{index}"} for index in range(offset, offset + limit)
            ], {"response": {"total": 30_000, "nextPagination": {"start": offset + limit}}}

        client.msearch = search

        async def collect(index, begin, end):
            return await collect_day(client, begin, end, search_id="x", limit=400)

        results = await collect_days(ranges, collect)
        assert [len(items) for items in results] == [10_000] * 5
        assert len({item["document_id"] for items in results for item in items}) == 50_000
        assert all(offsets == [(index * 400, 400) for index in range(25)] for offsets in calls.values())

    asyncio.run(run())


def test_checkpoint_groups_interleaved_days_without_changing_rank(tmp_path):
    with open_checkpoint(tmp_path / "resume.sqlite") as checkpoint:
        checkpoint.save("2026-01-02T00:00:00/end", 1, 1, "pending", [{"document_id": "day2"}])
        checkpoint.save("2026-01-01T00:00:00/end", 1, 1, "pending", [{"document_id": "rank1"}])
        checkpoint.save("2026-01-01T00:00:00/end", 2, 2, "done", [{"document_id": "rank2"}])
        assert [item["document_id"] for item in checkpoint.items()] == ["rank1", "rank2", "day2"]


def test_checkpoint_reads_legacy_pages_after_schema_upgrade(tmp_path):
    path = tmp_path / "legacy.sqlite"
    with sqlite3.connect(path) as connection:
        connection.execute("CREATE TABLE pages(sequence INTEGER PRIMARY KEY, payload TEXT NOT NULL)")
        connection.execute('INSERT INTO pages VALUES (1, ?)', ('[{"document_id":"old"}]',))
    with open_checkpoint(path) as checkpoint:
        checkpoint.save("2026-01-01/end", 2, 2, "done", [{"document_id": "new"}])
        assert [item["document_id"] for item in checkpoint.items()] == ["old", "new"]


def test_failed_larger_page_is_not_retried_on_the_next_day(monkeypatch):
    async def run():
        client = MeltwaterAPIClient(None)
        client.RETRY_BACKOFF_BASE = 0
        monkeypatch.setattr(client, "_materialize_day_query", lambda **kwargs: {})
        calls = []

        async def search(**query):
            calls.append(query["limit"])
            if query["limit"] > 100:
                return [], {"_retryable": True, "_msearch_error": "timeout"}
            return [{"document_id": "one"}], {"response": {"total": 1, "nextPagination": None}}

        client.msearch = AsyncMock(side_effect=search)
        for day in (1, 2):
            await collect_day(client, datetime(2026, 1, day), datetime(2026, 1, day, 23), search_id="x", limit=250)
        assert calls == [250, 100, 100]

    asyncio.run(run())
