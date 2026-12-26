import asyncio
import json
from contextlib import asynccontextmanager
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import api
import download_only
from utils import helpers


@pytest.mark.parametrize("entrypoint", ["cli", "rest"])
def test_entrypoints_share_parallel_runtime_and_keep_day_order(entrypoint, tmp_path, monkeypatch):
    module = download_only if entrypoint == "cli" else api
    query_file = tmp_path / "query.json"
    query_file.write_text(json.dumps({"requests": []}), encoding="utf-8")
    captured = []
    settings_seen = []
    client = SimpleNamespace(ensure_token=AsyncMock(return_value=True))
    session = SimpleNamespace(
        page=None, login=AsyncMock(return_value=True),
        start=AsyncMock(), close=AsyncMock(),
    )

    class Browser:
        def __init__(self, config):
            pass

        async def __aenter__(self):
            return session

        async def __aexit__(self, *args):
            await session.close()

        async def start(self):
            await session.start()

        async def close(self):
            await session.close()

    @asynccontextmanager
    async def runtime(browser, settings):
        settings_seen.append(settings)
        yield client

    active = 0
    peak = 0

    async def collect(current_client, start, end, **query):
        nonlocal active, peak
        assert current_client is client
        assert query["limit"] == 250
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0)
        active -= 1
        return [{"document_id": start.date().isoformat()}]

    monkeypatch.setattr(module, "load_config", lambda: {"worker": {"day_concurrency": 4, "page_limit": 250}})
    monkeypatch.setattr(module, "BrowserSession", Browser)
    monkeypatch.setattr(module, "open_api_client", runtime)
    monkeypatch.setattr(module, "get_data_path", lambda name: query_file)
    monkeypatch.setattr(module, "collect_day", collect)
    monkeypatch.setattr(module, "save", lambda items, config: captured.extend(items) or "result.json")
    monkeypatch.setattr(helpers, "pick_replayable_msearch_body", lambda bodies: bodies[0])
    if entrypoint == "cli":
        monkeypatch.setattr(download_only, "check_daily_totals", AsyncMock())
        monkeypatch.setattr(download_only, "pick_replayable_msearch_body", lambda bodies: bodies[0])
        asyncio.run(download_only.download_data(
            search_id="x", from_date=datetime(2026, 1, 1),
            to_date=datetime(2026, 1, 6, 23), output_format="json",
        ))
    else:
        monkeypatch.setattr(api, "tasks", {"task": {}})
        asyncio.run(api.background_download_task(
            "task", "x", datetime(2026, 1, 1), datetime(2026, 1, 6, 23), "json", False,
        ))
        assert api.tasks["task"]["status"] == api.TaskStatus.COMPLETED
    assert peak == 4
    assert [item["document_id"] for item in captured] == [f"2026-01-0{day}" for day in range(1, 7)]
    assert settings_seen[0]["day_concurrency"] == 4
    session.close.assert_awaited_once()
