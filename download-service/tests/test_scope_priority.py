"""Offline tests for precedence of explicit instructions over saved filters."""
import asyncio
import copy
from datetime import datetime

import pytest

import download_only
from scraper.api_client import MeltwaterAPIClient
from tests.test_news_title import synthetic_template, EXPRESSION, assert_scope


def conflict():
    template = synthetic_template()
    request = template["requests"][0]["request"]
    request["timezone"] = "America/New_York"
    request["pagination"]["cursor"] = "old-cursor"
    conditions = request["query"]["and"]
    conditions.append({"savedSearch": "old-id"})
    conditions.append({"hiddenDocuments": {"excluded": True}})
    conditions.append({"language": ["ja"]})
    conditions.append({"site": "old.invalid"})
    conditions[1]["date"] = {"from": "old", "to": "old"}
    filters = conditions[0]["lowLevel"]["rune"]["allQueries"]
    filters.append({"type": "any", "anyQueries": [
        {"type": "term", "field": "metaData.source.informationType", "value": "social"}]})
    filters.append({"type": "term", "field": "metaData.discussionType", "value": "og"})
    # The saved keyword itself may use a restricted field.
    filters[0]["anyQueries"][0]["allQueries"][0]["anyQueries"][0]["fields"] = ["body.title.text"]
    return template


def build(template, **options):
    day = datetime(2025, 12, 1)
    args = dict(search_id="12345", from_date=day, to_date=day.replace(hour=23, minute=59, second=59),
                limit=250, sort_by="date", custom_query=template, keywords=None,
                sources=None, countries=None)
    args.update(options)
    return MeltwaterAPIClient(None)._materialize_day_query(**args)


@pytest.mark.parametrize("mode", ["keywords", "mw_operators"])
def test_unmentioned_filters_are_unrestricted(mode):
    original = conflict()
    before = copy.deepcopy(original)
    result = build(original, **{mode: "教育 AND 科研"})
    assert original == before
    baseline = synthetic_template()
    baseline["requests"][0]["request"]["query"]["and"].append({"hiddenDocuments": {"excluded": True}})
    assert result == build(baseline, **{mode: "教育 AND 科研"})
    assert all(x not in str(result) for x in (
        "informationType", "socialOriginType", "countryCode", "language", "discussionType",
        "applicationTags", "old", "savedSearch", "title:", "New_York", "site"))
    assert "body.content.text" in str(result) and "教育" in str(result) and "科研" in str(result)


def test_only_explicit_filters_survive_conflicts():
    result = build(conflict(), mw_operators=EXPRESSION, sources=["news"], languages=["en", "zh-Hans", "zh-Hant"])
    bounds = assert_scope(result)
    assert bounds == {"from": "2025-11-30T16:00:00.000Z", "to": "2025-12-01T15:59:59.999Z"}
    other = build(conflict(), keywords="教育 site:new.invalid", countries=["us"])
    assert "new.invalid" in str(other) and "old.invalid" not in str(other)
    assert "['us']" in str(other) and "['jp']" not in str(other)


def test_preserve_search_keeps_original_filters():
    template = conflict()
    original = copy.deepcopy(template)
    result = build(template, scope_mode="saved")
    before = template["requests"][0]["request"]["query"]["and"]
    after = result["requests"][0]["request"]["query"]["and"]
    assert [c for c in before if "date" not in c] == [c for c in after if "date" not in c]
    assert before[1]["date"] != after[1]["date"]
    assert template == original


@pytest.mark.parametrize("override", [{"keywords": "a"}, {"mw_operators": "b"},
                                      {"sources": "news"}, {"languages": "en"}, {"countries": "cn"}])
def test_reject_mixed_instructions_before_login(override):
    with pytest.raises(ValueError, match="preserve-search"):
        asyncio.run(download_only.download_data(search_id="12345", preserve_search=True, **override))


@pytest.mark.parametrize("mode", ["saved", "auto"])
def test_no_fallback_to_unverified_search(mode):
    opts = {"scope_mode": mode, "keywords": "new" if mode == "auto" else None}
    with pytest.raises(ValueError, match="模板"):
        build(None, **opts)
    template = synthetic_template()
    template["requests"][0]["operation"] = "ai-analysis"
    with pytest.raises(ValueError, match="模板"):
        build(template, **opts)
