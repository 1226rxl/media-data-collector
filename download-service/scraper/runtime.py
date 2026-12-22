from contextlib import AsyncExitStack, asynccontextmanager

import httpx

from scraper.api_client import MeltwaterAPIClient
from scraper.collection import resolve_day_concurrency


@asynccontextmanager
async def open_api_client(session, settings):
    transport = settings.get("transport", "http")
    if transport not in {"http", "browser"}:
        raise ValueError("worker.transport 必须为 http 或 browser")
    concurrency = resolve_day_concurrency(settings.get("day_concurrency", 4))
    async with AsyncExitStack() as stack:
        http_client = None
        if transport == "http":
            http_client = await stack.enter_async_context(httpx.AsyncClient(
                limits=httpx.Limits(
                    max_connections=concurrency,
                    max_keepalive_connections=concurrency,
                ),
                timeout=httpx.Timeout(90, connect=15),
            ))
        yield MeltwaterAPIClient(
            session.page,
            browser_session=session,
            http_client=http_client,
            request_interval=max(0.0, float(settings.get("request_interval_seconds", 0.5))),
            max_concurrent_requests=concurrency,
            rate_limit_cooldown=max(0.0, float(settings.get("request_cooldown_seconds", 30))),
        )
