import asyncio
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from scraper.api_client import MeltwaterAPIClient
from scraper.runtime import open_api_client
from tests.conftest import FakePage


START = datetime(2026, 1, 1)
END = datetime(2026, 1, 1, 23, 59, 59)


def test_http_transport_preserves_results_and_sends_token_without_browser():
    async def run():
        requests = []

        def handle(request):
            requests.append(request)
            return httpx.Response(200, json={"response": {
                "hits": [{"id": "one", "gyda": {"title": "title", "body": "text" * 3000}}],
                "total": 1, "nextPagination": None,
            }})

        page = FakePage(evaluate_exc=AssertionError("Browser transport was used"))
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
            client = MeltwaterAPIClient(page, http_client=http)
            client.access_token = "test-token"
            items, response = await client.msearch("x", START, END)
        assert len(items) == 1
        assert response["response"]["total"] == 1
        assert len(response["response"]["hits"][0]["gyda"]["body"]) == 8000
        assert requests[0].headers["authorization"] == "Bearer test-token"
        assert page.evaluate_calls == 0

    asyncio.run(run())


@pytest.mark.parametrize("status,payload", [
    (429, {}),
    (200, {"error": {"errorType": "search.rateLimitError"}}),
])
def test_http_rate_limits_use_existing_error_contract(status, payload, monkeypatch):
    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(
            lambda request: httpx.Response(status, json=payload)
        )) as http:
            client = MeltwaterAPIClient(None, http_client=http)
            client.access_token = "token"
            monkeypatch.setattr(client, "_dump_msearch_debug", Mock())
            items, metadata = await client.msearch("x", START, END)
        assert items == []
        assert metadata["_rate_limited"] is True
        assert metadata["_retryable"] is True
        assert metadata["_msearch_error"]

    asyncio.run(run())


@pytest.mark.parametrize("status,payload,reason", [
    (403, {}, "ACCESS_DENIED"),
    (200, {"error": {"errorType": "search.accessDenied"}}, "ACCESS_DENIED"),
    (200, {"response": {"total": 0, "error": {"code": "QUOTA_EXCEEDED"}}}, "QUOTA_EXCEEDED"),
    (429, {"error": {"errorType": "search.quotaExceeded"}}, "QUOTA_EXCEEDED"),
])
def test_access_block_stops_pagination_and_queued_requests(status, payload, reason):
    async def run():
        requests = []
        def respond(request):
            requests.append(request)
            return httpx.Response(status, json=payload)
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
            client = MeltwaterAPIClient(None, http_client=http)
            client.access_token = "test"
            with pytest.raises(PermissionError, match=reason):
                await client.msearch_all("x", START, END)
            with pytest.raises(PermissionError, match=reason):
                await client.msearch("x", START, END)
        assert len(requests) == 1
    asyncio.run(run())


@pytest.mark.parametrize("content", [b"invalid json", b"[]", b"{}"])
def test_invalid_http_payload_is_retryable(content):
    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(
            lambda request: httpx.Response(200, content=content)
        )) as http:
            client = MeltwaterAPIClient(None, http_client=http)
            client.access_token = "token"
            items, metadata = await client.msearch("x", START, END)
        assert items == []
        assert metadata["_retryable"] is True

    asyncio.run(run())


def test_simultaneous_unauthorized_responses_refresh_only_once(monkeypatch):
    async def run():
        first_wave = asyncio.Event()
        attempts = []

        async def handle(request):
            token = request.headers["authorization"]
            attempts.append(token)
            if token == "Bearer expired":
                if attempts.count(token) == 4:
                    first_wave.set()
                await first_wave.wait()
                return httpx.Response(401)
            return httpx.Response(200, json={"response": {"hits": [], "total": 0}})

        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
            client = MeltwaterAPIClient(None, http_client=http)
            client.access_token = "expired"
            refresh = AsyncMock(return_value={"access_token": "fresh"})
            monkeypatch.setattr(client, "_call_reset_token_api", refresh)
            monkeypatch.setattr(client, "_save_token_to_file", Mock())
            results = await asyncio.gather(*[client.msearch("x", START, END) for _ in range(4)])
        refresh.assert_awaited_once()
        assert attempts.count("Bearer fresh") == 4
        assert all(metadata["response"]["total"] == 0 for _, metadata in results)

    asyncio.run(asyncio.wait_for(run(), 3))


def test_failed_refresh_is_shared_by_all_waiting_requests(monkeypatch):
    async def run():
        client = MeltwaterAPIClient(None)
        client.access_token = "expired"
        refresh = AsyncMock(return_value=None)
        monkeypatch.setattr(client, "_call_reset_token_api", refresh)
        monkeypatch.setattr(client, "_extract_token_from_storage", AsyncMock(return_value=None))
        monkeypatch.setattr(client, "_relogin_for_token", AsyncMock(return_value=None))
        assert await asyncio.gather(*[client._refresh_after_unauthorized(0) for _ in range(4)]) == [False] * 4
        refresh.assert_awaited_once()

    asyncio.run(run())


def test_request_gate_limits_inflight_requests_to_four():
    async def run():
        active = 0
        peak = 0
        four_started = asyncio.Event()
        release = asyncio.Event()

        async def handle(request):
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            if active == 4:
                four_started.set()
            await release.wait()
            active -= 1
            return httpx.Response(200, json={"response": {"hits": [], "total": 0}})

        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
            client = MeltwaterAPIClient(None, http_client=http, max_concurrent_requests=20)
            requests = [asyncio.create_task(client._post_msearch({})) for _ in range(10)]
            await four_started.wait()
            assert peak == 4
            release.set()
            await asyncio.gather(*requests)
        assert peak == 4

    asyncio.run(asyncio.wait_for(run(), 3))


def test_rate_limit_pauses_other_days_and_request_starts_remain_spaced():
    async def run():
        starts = []
        async def handle(request):
            starts.append(asyncio.get_running_loop().time())
            if len(starts) == 1:
                return httpx.Response(429)
            return httpx.Response(200, json={"response": {"hits": [], "total": 0}})

        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
            client = MeltwaterAPIClient(None, http_client=http, request_interval=0.02, rate_limit_cooldown=0.08)
            await client._post_msearch({})
            await asyncio.gather(*[client._post_msearch({}) for _ in range(3)])
        assert starts[1] - starts[0] >= 0.075
        assert all(right - left >= 0.015 for left, right in zip(starts[1:], starts[2:]))

    asyncio.run(asyncio.wait_for(run(), 3))


def test_runtime_closes_shared_http_client_and_supports_browser_mode():
    async def run():
        session = SimpleNamespace(page=FakePage())
        async with open_api_client(session, {}) as client:
            http = client.http_client
            assert not http.is_closed
        assert http.is_closed
        async with open_api_client(session, {"transport": "browser"}) as client:
            assert client.http_client is None

    asyncio.run(run())
