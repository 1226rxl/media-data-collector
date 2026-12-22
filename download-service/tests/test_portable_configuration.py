import asyncio
import json

import httpx
import pytest

from main import load_config
from scraper.api_client import MeltwaterAPIClient


def test_config_keeps_special_characters_in_credentials(tmp_path, monkeypatch):
    config_file = tmp_path / "config.yaml"
    config_file.write_text('auth:\n  password: "${MELTWATER_PASSWORD}"\n', encoding="utf-8")
    password = 'quoted"\\password: # example'
    monkeypatch.setenv("MELTWATER_PASSWORD", password)
    assert load_config(str(config_file))["auth"]["password"] == password


def test_account_and_search_are_configurable(monkeypatch):
    monkeypatch.setenv("MELTWATER_ACCOUNT_ID", "test-account")
    monkeypatch.setenv("MELTWATER_SEARCH_ID", "12345")
    seen = []

    def handle(request):
        seen.append((request.url.path, json.loads(request.content)))
        return httpx.Response(200, json={"response": {"hits": [], "total": 0}})

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
            client = MeltwaterAPIClient(None, http_client=http)
            client.access_token = "mock-token"
            client.verification_search_id = "67890"
            assert await client.verify_token()

    asyncio.run(run())
    assert seen[0][0] == "/1.0/accounts/test-account/msearch"
    assert "67890" in json.dumps(seen[0][1])
    assert "12345" not in json.dumps(seen[0][1])


def test_missing_account_is_rejected(monkeypatch):
    monkeypatch.delenv("MELTWATER_ACCOUNT_ID", raising=False)
    with pytest.raises(ValueError, match="MELTWATER_ACCOUNT_ID"):
        MeltwaterAPIClient(None)
