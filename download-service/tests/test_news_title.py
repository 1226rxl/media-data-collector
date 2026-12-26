"""End-to-end offline test through the real CLI, query compiler, pagination and writer."""
import argparse
from contextlib import nullcontext
from datetime import datetime, timedelta
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import openpyxl
import pytest

import download_only
from scraper.api_client import MeltwaterAPIClient


EXPRESSION = ('(title:"DeepSeek" OR title:"深度求索") AND '
              '("DeepSeek-V3.2" OR "DeepSeek V3.2" OR "深度求索-V3.2" OR "深度求索 V3.2")')
URL = "https://app.meltwater.com/a/explore/results?searchId=12345"
LANGUAGES = "中文（简体）中文（繁体）英语"


def synthetic_template():
    leaf = {"type": "any", "anyQueries": [
        {"fields": ["body.title.text", "body.ingress.text", "body.content.text"],
         "type": "words", "values": ["old"]},
        {"field": "body.contentTags", "type": "terms", "values": ["old"]},
    ]}
    rune = {"type": "all", "allQueries": [
        {"anyQueries": [{"type": "all", "allQueries": [leaf]},
                        {"field": "metaData.applicationTags", "value": "old", "type": "term"}],
         "type": "any"},
        {"type": "all", "allQueries": [
            {"field": "enrichments.languageCode", "type": "terms", "values": ["ja"]},
            {"field": "metaData.source.location.countryCode", "type": "terms", "values": ["jp"]},
            {"field": "metaData.source.socialOriginType", "type": "term", "value": "twitter"},
        ]},
    ]}
    return {"requests": [{"operation": None, "request": {"pagination": {"limit": 25},
             "query": {"and": [{"lowLevel": {"rune": rune}}, {"date": {}}]}}}]}


def assert_scope(query):
    conditions = query["requests"][0]["request"]["query"]["and"]
    rune = conditions[0]["lowLevel"]["rune"]
    keywords, news, languages = rune["allQueries"]
    title, version = keywords["anyQueries"][0]["allQueries"][0]["allQueries"]
    assert title == {"fields": ["body.title.text"], "type": "words", "values": ["DeepSeek", "深度求索"]}
    words, tags = version["anyQueries"]
    assert words["fields"] == ["body.title.text", "body.ingress.text", "body.content.text"]
    assert words["values"] == tags["values"] == [
        "DeepSeek-V3.2", "DeepSeek V3.2", "深度求索-V3.2", "深度求索 V3.2"]
    assert news == {"type": "all", "allQueries": [
        {"field": "metaData.source.informationType", "type": "term", "value": "news"},
        {"field": "metaData.mediaType", "type": "term", "value": "news"}]}
    assert languages == {"field": "enrichments.languageCode", "type": "terms",
                         "values": ["en", "zh-Hans", "zh-Hant"]}
    assert all(term not in str(query) for term in ("twitter", "countryCode", "old", "title:", "applicationTags"))
    return next(c["date"] for c in conditions if "date" in c)


def test_news_title_end_to_end(tmp_path, monkeypatch):
    client = MeltwaterAPIClient(None)
    client.ensure_token = AsyncMock(return_value=True)
    client.access_token = "offline"
    monkeypatch.setattr(download_only, "load_config", lambda: {"worker": {"day_concurrency": 4}})
    monkeypatch.setattr(download_only, "BrowserSession", lambda cfg: nullcontext(
        SimpleNamespace(login=AsyncMock(return_value=True))))
    monkeypatch.setattr(download_only, "open_api_client", lambda *args: nullcontext(client))
    cache_names = []
    def data_path(name):
        cache_names.append(name)
        return tmp_path / ("resume.sqlite" if name.startswith("resume_") else name)
    monkeypatch.setattr(download_only, "get_data_path", data_path)
    search_id = URL.rsplit("=", 1)[1]
    cache = tmp_path / f"intercepted_msearch_{search_id}.json"
    cache.write_text(json.dumps(synthetic_template()), encoding="utf-8")
    received = []
    probes = []

    async def mock_post(query):
        assert query["requests"][0]["request"]["pagination"]["sort"] == {
            "on": "relevance", "order": "desc"}
        if query["requests"][0]["request"]["pagination"]["limit"] == 1:
            probes.append(assert_scope(query))
            return {"ok": True, "status": 200, "body": {"response": {
                "total": 1, "hits": [{"gyda": {"documentId": "probe-only"}}]}}}
        assert len(probes) == 14
        received.append(query)
        day = len(received)
        hit = {"gyda": {"documentId": f"doc-{day}", "title": "DeepSeek V3.2",
                        "language": ["en", "zh-Hans", "zh-Hant"][day % 3],
                        "informationType": "news", "mediaType": "news",
                        "date": f"2025-12-{day:02d}T00:00:00Z"}}
        return {"ok": True, "status": 200, "body": {"response": {"total": 1, "hits": [hit]}}}

    monkeypatch.setattr(client, "_post_msearch", mock_post)
    monkeypatch.setattr("sys.argv", ["download_only.py", "--search-id", URL,
                        "--mw-operators", EXPRESSION, "--sources", "news", "--languages", LANGUAGES,
                        "--from", "2025-12-01", "--to", "2025-12-14",
                        "--format", "excel", "--resume", "--out", str(tmp_path / "results")])
    assert download_only.main() == 0
    assert cache.name in cache_names
    dates = sorted((assert_scope(query) for query in received), key=lambda d: d["from"])
    assert len(dates) == 14
    assert dates == probes
    for offset, bounds in enumerate(dates):
        start = datetime(2025, 11, 30, 16) + timedelta(days=offset)
        assert bounds["from"] == start.isoformat() + ".000Z"
        assert bounds["to"] == (start + timedelta(days=1, seconds=-1)).isoformat() + ".999Z"
    file, = (tmp_path / "results").glob("*/*.xlsx")
    book = openpyxl.load_workbook(file, read_only=True)
    try:
        header, *rows = book.active.values
        assert len(header) == 51 and len(rows) == 14
        assert {row[header.index("Language")] for row in rows} == {"zh-Hans", "zh-Hant", "en"}
        assert {row[-1] for row in rows} == {f"doc-{i}" for i in range(1, 15)}
    finally:
        book.close()


def test_language_and_link_inputs():
    assert download_only.parse_languages(LANGUAGES) == download_only.parse_languages("zh-Hant,en,zh-Hans,en")
    assert download_only.parse_search_id("12345") == "12345"
    with pytest.raises(argparse.ArgumentTypeError):
        download_only.parse_search_id(URL + "&searchId=2")
    with pytest.raises(ValueError):
        download_only.parse_languages("中文（简体）,未知语言")


def test_override_existing_language_without_adding_country():
    query = synthetic_template()
    client = MeltwaterAPIClient(None)
    client._apply_language_filter(query, ["en"])
    assert "'ja'" not in str(query)
    assert str(query).count("enrichments.languageCode") == 1
    assert "'jp'" in str(query)


def test_language_requires_usable_template():
    day = datetime(2025, 12, 1)
    with pytest.raises(ValueError, match="语言"):
        MeltwaterAPIClient(None)._materialize_day_query(
            "1", day, day, 100, "date", None, None, None, None, languages=["en"])
