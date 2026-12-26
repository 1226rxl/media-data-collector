"""Synthetic desktop login tests. No external site, credentials, database or GUI."""
import asyncio
from contextlib import nullcontext
from datetime import date
import json
import os
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest
import account
import download_only
from batch import cli, local
from batch.jobs import Window
from scraper import desktop, session_store as store
from scraper.api_client import MeltwaterAPIClient
from tests.test_news_title import synthetic_template
from utils import paths

SID = "12345"
URL = desktop.APP + "/a/explore/results?searchId=" + SID
API = "https://unified-search.meltwater.io/1.0/accounts/demo-account/msearch"
PROFILE = "f" * 32
STATE = {"cookies": [{"domain": ".meltwater.com", "value": "fixture-data"},
                     {"domain": "idp.invalid", "value": "ignore"}],
         "origins": [{"origin": desktop.APP}, {"origin": "https://outside.invalid"}]}


@pytest.fixture(autouse=True)
def isolate(tmp_path, monkeypatch):
    for key in ("MELTWATER_ACCOUNT_ID", "MELTWATER_USERNAME", "MELTWATER_PASSWORD",
                "MELTWATER_SEARCH_ID", "MDC_PROFILE"):
        monkeypatch.setenv(key, "")
    monkeypatch.setenv("MDC_AUTH_MODE", "browser")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setattr(paths, "_project_root", tmp_path)
    monkeypatch.setattr(desktop, "async_playwright", Mock(side_effect=AssertionError("offline only")))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(download_only, "load_config", lambda: {"worker": {}})


def response(url=API, page=URL, status=200):
    return NS(url=url, status=status, json=AsyncMock(return_value={"response": {"total": 0}}),
              request=NS(method="POST", frame=NS(url=page),
              post_data_json=synthetic_template()))


@pytest.mark.parametrize("status,code", [(403, "ACCESS_DENIED"), (429, "RATE_LIMITED")])
def test_rejected_search_stops_before_reading_or_saving(status, code):
    reply = response(status=status)
    assert desktop.result_metadata(reply, SID) is None
    assert desktop.result_metadata(reply, "4321", include_rejections=True) is None
    q = asyncio.Queue()
    q.put_nowait((reply, desktop.result_metadata(reply, SID, include_rejections=True)))
    with pytest.raises(desktop.CheckFailed, match=code):
        asyncio.run(desktop.verified_result(q, NS(url=URL, is_closed=lambda: False)))
    reply.json.assert_not_awaited()


def test_incomplete_response_waits_for_next_on_same_page():
    async def run():
        q = asyncio.Queue()
        for failure in [desktop.BrowserError("interrupted"), ValueError("format"), None]:
            reply = response()
            reply.json.side_effect = failure
            q.put_nowait((reply, desktop.result_metadata(reply, SID)))
        page = NS(url=URL, is_closed=lambda: False)
        assert await desktop.verified_result(q, page) == ("demo-account", SID, synthetic_template())
        assert q.empty()
    asyncio.run(run())


def test_incomplete_response_cannot_switch_accounts():
    async def run():
        q = asyncio.Queue()
        reply = response()
        reply.json.side_effect = ValueError()
        q.put_nowait((reply, desktop.result_metadata(reply, SID)))
        q.put_nowait((response(), ("other-account", SID, synthetic_template())))
        with pytest.raises(RuntimeError, match="切换"):
            await desktop.verified_result(q, NS(url=URL, is_closed=lambda: False))
    asyncio.run(run())


@pytest.mark.parametrize("failure,code", [
    (ValueError("ignore"), "SEARCH_FORMAT"),
    (desktop.BrowserError("ignore"), "SEARCH_INTERRUPTED"),
    (TimeoutError(), "SEARCH_READ_TIMEOUT"),
])
def test_unreadable_results_fail_closed(failure, code):
    async def run():
        reply = response()
        reply.json.side_effect = failure
        q = asyncio.Queue()
        q.put_nowait((reply, desktop.result_metadata(reply, SID)))
        with pytest.raises(desktop.CheckFailed, match=code):
            await desktop.verified_result(q, NS(url=URL, is_closed=lambda: False), timeout=0.15)
    asyncio.run(run())


def test_multiline_search_requires_one_complete_result_and_no_error():
    result = '{"response":{"total":0}}'
    other = '{"response":{"other":0}}'
    assert desktop._read_result_lines(other + "\n" + result) == json.loads(result)
    for suffix in (result, '{"error":"denied"}', 'invalid', '{"response":{"error":"denied"}}'):
        with pytest.raises(ValueError):
            desktop._read_result_lines(result + "\n" + suffix)


def test_verified_account_and_search():
    assert desktop.result_metadata(response(), SID) == ("demo-account", SID, synthetic_template())
    assert desktop.result_metadata(response(), None)[1] == SID
    assert not desktop.result_metadata(response(), "98765")
    assert not desktop.result_metadata(response(status=401), SID)
    assert not desktop.result_metadata(response(page=URL + "&searchId=1"), SID)
    assert not desktop.result_metadata(response(page=URL.replace(".com", ".com.invalid")), SID)
    assert not desktop.result_metadata(response(url=API.replace(".io", ".io.invalid")), SID)
    assert not desktop.result_metadata(response(url=API.replace("https:", "http:")), SID)
    malformed = response()
    malformed.request.post_data_json["requests"][0]["operation"] = "ai-analysis"
    assert not desktop.result_metadata(malformed, SID)


@pytest.mark.skipif(os.name != "nt", reason="DPAPI requires Windows")
def test_user_encryption_status_and_logout(capsys):
    with store.exclusive():
        store.save("demo-account", SID, PROFILE, STATE)
        with pytest.raises(RuntimeError, match="正在使用"):
            with store.exclusive():
                pass
    assert b"fixture-data" not in store._path().read_bytes()
    assert store.read()["state"] == {"cookies": STATE["cookies"][:1], "origins": STATE["origins"][:1]}
    assert account.main(["status"]) == 0
    text = capsys.readouterr().out
    assert "未联网" in text and "demo-account" not in text and "fixture-data" not in text
    assert account.main(["logout"]) == 0
    assert not store._path().exists()
    assert account.main(["logout"]) == 0


@pytest.mark.skipif(os.name != "nt", reason="DPAPI requires Windows")
def test_no_plaintext_fallback_or_overwrite(monkeypatch):
    store.save("demo-account", SID, PROFILE, STATE)
    before = store._path().read_bytes()
    with monkeypatch.context() as m:
        m.setattr(store, "_protect", Mock(side_effect=OSError("synthetic failure")))
        with pytest.raises(OSError):
            store.save("different", "9", PROFILE, STATE)
    assert store._path().read_bytes() == before
    store._path().write_bytes(b"unreadable")
    with pytest.raises(RuntimeError, match="auth switch"):
        store.read()
    assert account.main(["logout"]) == 0


def test_fresh_restore_and_expired(monkeypatch):
    async def check():
        s = desktop.DesktopSession()
        s._visit = AsyncMock(return_value=True)
        await s._connect(None)
        s._visit.assert_awaited_once_with(None)
        s._visit.reset_mock()
        await s._connect({"state": STATE})
        s._visit.assert_awaited_once_with(STATE)
        s._visit = AsyncMock(side_effect=[False, True])
        await s._connect({"state": STATE})
        assert [call.args[0] for call in s._visit.await_args_list] == [STATE, None]
        s.worker = True
        s._visit = AsyncMock(return_value=False)
        with pytest.raises(RuntimeError, match="会话已失效"):
            await s._connect({"state": STATE})
        s._visit.assert_awaited_once_with(STATE)
    asyncio.run(check())


@pytest.mark.parametrize("action", ["cancel", "mismatch", "denied", "ok"])
def test_visible_login_no_form_access(monkeypatch, action):
    page = Mock()
    page.url = URL
    page.is_closed.return_value = action == "cancel"
    async def goto(url, **kwargs):
        assert url == desktop.APP + "/login"
        if action != "cancel":
            reply = response()
            if action == "denied":
                reply.json.return_value = {"error": "permission denied"}
            page.on.call_args.args[1](reply)
    page.goto = goto
    ctx = NS(new_page=AsyncMock(return_value=page), storage_state=AsyncMock(return_value=STATE))
    browser = NS(new_context=AsyncMock(return_value=ctx), close=AsyncMock())
    monkeypatch.setattr(desktop, "launch_browser", AsyncMock(return_value=browser))
    save = Mock()
    monkeypatch.setattr(store, "save", save)
    async def check():
        s = desktop.DesktopSession()
        s._playwright = NS(chromium=None)
        s.profile = PROFILE
        s.account = "other" if action == "mismatch" else None
        try:
            if action == "ok":
                assert await s._visit(None)
                assert s.account == "demo-account" and s.search_id == SID
                assert os.environ["MELTWATER_PASSWORD"] == ""
                assert save.called == (os.name == "nt")
            else:
                with pytest.raises(RuntimeError, match="关闭|账户已改变|搜索返回异常"):
                    await s._visit(None)
                assert not save.called
                assert not os.environ["MELTWATER_ACCOUNT_ID"]
            page.locator.assert_not_called()
            page.screenshot.assert_not_called()
        finally:
            await s.close()
        browser.close.assert_awaited_once()
    asyncio.run(check())


def test_desktop_never_uses_legacy_cache(monkeypatch):
    from db import cache
    monkeypatch.setenv("MELTWATER_ACCOUNT_ID", "demo-account")
    for name in ("get_token", "set_token"):
        monkeypatch.setattr(cache, name, Mock(side_effect=AssertionError("legacy cache")))
    session = NS(desktop=True, api_token=None, page=None, login=AsyncMock(return_value=True))
    client = MeltwaterAPIClient(None, session)
    client.login_and_get_token = AsyncMock(return_value=True)
    assert not client.load_recent_cached_token()
    client._save_token_to_file()
    assert asyncio.run(client.ensure_token())
    assert asyncio.run(client._refresh_after_unauthorized(0))
    session.login.assert_awaited_once()
    assert client.login_and_get_token.await_count == 2


def test_direct_no_env_login(monkeypatch):
    client = NS(ensure_token=AsyncMock(return_value=True))
    session = NS(search_id=SID, template=synthetic_template())
    monkeypatch.setattr(desktop, "DesktopSession", lambda sid: nullcontext(session))
    monkeypatch.setattr(download_only, "open_api_client", lambda *a: nullcontext(client))
    monkeypatch.setattr(download_only, "check_daily_totals", AsyncMock())
    monkeypatch.setattr(download_only, "BrowserSession", Mock(side_effect=AssertionError("legacy login")))
    asyncio.run(download_only.download_data(preflight_only=True))
    event = download_only.check_daily_totals.await_args.args[1][0]
    assert event.query["search_id"] == SID and event.query["custom_query"] == session.template
    client.ensure_token.assert_awaited_once()


def test_batch_no_env_login_and_profile_binding(monkeypatch, tmp_path):
    monkeypatch.setattr(local, "_ROOT", tmp_path)
    monkeypatch.setenv("STANDALONE_API_KEY", "offline")
    monkeypatch.setenv("STANDALONE_DATABASE_URL", "postgresql://localhost/offline")
    monkeypatch.setenv("MELTWATER_PASSWORD", "old")
    assert not local._standalone_env()["MELTWATER_PASSWORD"]
    opened = AsyncMock(return_value=(NS(verification_search_id=SID), synthetic_template()))
    monkeypatch.setattr(download_only, "open_search", opened)
    monkeypatch.setattr(cli, "check_daily_totals", AsyncMock())
    monkeypatch.setattr(local, "_ensure_docker", Mock(side_effect=AssertionError("offline")))
    assert local.main(["run", "--name", "n", "--keyword", "k", "--from", "2025-12-01",
                       "--to", "2025-12-01", "--search-id", URL, "--preflight-only"]) == 0
    assert opened.await_args.args[-1] == SID
    assert cli.check_daily_totals.await_args.args[1][0].query["search_id"] == SID
    monkeypatch.setattr(cli, "_find_task", lambda *args: None)
    monkeypatch.setattr(cli, "_create_task", lambda *args: args[-1])
    monkeypatch.setenv("MDC_PROFILE", PROFILE)
    day = date(2025, 12, 1)
    body = cli._submit_window(None, "", "", NS(name="n", excel_stem="e", keyword_expression="k"),
                              Window(day, day), ref_prefix="fixture")
    assert body["search_id"] == SID and body["request_payload"]["desktop_profile"] == PROFILE
    assert "password" not in json.dumps(body).lower()


def test_worker_rejects_switched_profile(monkeypatch):
    monkeypatch.setenv("MDC_PROFILE", PROFILE)
    monkeypatch.setattr(store, "read", lambda: {"profile": "b" * 32})
    async def run():
        async with desktop.DesktopSession(SID, worker=True):
            pytest.fail("mismatched account")
    with pytest.raises(RuntimeError, match="已改变"):
        asyncio.run(run())


def test_unattended_missing_session_never_starts_browser(monkeypatch, capsys):
    monkeypatch.setattr(store, "exclusive", nullcontext)
    monkeypatch.setattr(store, "read", lambda: None)
    monkeypatch.setattr(desktop, "async_playwright", Mock(side_effect=AssertionError("no browser")))
    assert account.main(["verify", "--non-interactive"]) == 20
    assert "SESSION_UNCONFIRMED" in capsys.readouterr().err
    desktop.async_playwright.assert_not_called()


@pytest.mark.parametrize("success", [False, True])
def test_unattended_verify_never_falls_back_to_visible_login(success):
    async def run():
        session = desktop.DesktopSession(SID, non_interactive=True)
        session._visit = AsyncMock(return_value=success)
        if success:
            await session._connect({"state": STATE})
        else:
            with pytest.raises(desktop.CheckFailed, match="SESSION_UNCONFIRMED"):
                await session._connect({"state": STATE})
        session._visit.assert_awaited_once_with(STATE)
    asyncio.run(run())
