"""Synthetic UI states for the independent login check. No user account or browser."""
import asyncio
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest

import account
from scraper import login_check as check
from scraper import session_store as store


class Page:
    def __init__(self, url=check.APP + "/login", *, nav=False, text="", closed=False):
        self.url, self.nav, self.text, self.closed = url, nav, text, closed
        self.goto = AsyncMock(return_value=NS(status=200))

    def is_closed(self):
        return self.closed

    def locator(self, selector):
        assert "href" in selector and "input" not in selector
        return NS(first=NS(is_visible=AsyncMock(return_value=self.nav)))

    def get_by_text(self, pattern):
        return NS(first=NS(is_visible=AsyncMock(return_value=bool(pattern.match(self.text)))))


@pytest.fixture(autouse=True)
def isolate(monkeypatch):
    for name in ("save", "read", "clear"):
        monkeypatch.setattr(store, name, Mock(side_effect=AssertionError("no saved state")))
    monkeypatch.setattr(check.webbrowser, "open_new_tab", Mock(side_effect=AssertionError("offline")))
    monkeypatch.setattr(account, "verify_search", AsyncMock(side_effect=AssertionError("no search")))
    monkeypatch.setattr(check, "login_only", AsyncMock(side_effect=AssertionError("no browser")))


@pytest.mark.parametrize("page,expected", [
    (Page(check.HOME, nav=True), "LOGIN_SUCCESS"),
    (Page(check.APP + "/a/explore/list", nav=True), "LOGIN_SUCCESS"),
    (Page(check.HOME), "WAITING_LOGIN"),
    (Page(check.APP + ".invalid/a/home", nav=True), "WAITING_LOGIN"),
    (Page(check.APP + "/a/sso-callback", nav=True), "WAITING_LOGIN"),
    (Page("http://app.meltwater.com/a/home", nav=True), "WAITING_LOGIN"),
    (Page(text="请完成人机验证"), "VERIFICATION_REQUIRED"),
    (Page(check.HOME, nav=True, text="Verify you are human"), "VERIFICATION_REQUIRED"),
    (Page(text="Access denied"), "ACCESS_DENIED"),
    (Page(text="Loading"), "WAITING_LOGIN"),
    (Page("chrome-error://unreachable"), "NETWORK_ERROR"),
    (Page(closed=True), "CANCELLED"),
])
def test_visible_markers(page, expected):
    assert asyncio.run(check.page_state(page)) == expected


def test_login_succeeds_on_home_without_search(monkeypatch):
    messages = []
    page = Page(text="人机验证")
    async def advance(_):
        page.url = check.HOME
        page.nav = True
        page.text = ""
    monkeypatch.setattr(check.asyncio, "sleep", advance)
    asyncio.run(check.wait_for_home(page, 60, check.Progress(messages.append)))
    assert [m.split("]")[0] for m in messages] == [
        "[WAITING_LOGIN", "[VERIFICATION_REQUIRED", "[LOGIN_SUCCESS"]
    assert page.goto.await_count == 1
    assert page.goto.await_args.args == (check.APP + "/login",)
    account.verify_search.assert_not_awaited()


@pytest.mark.parametrize("phase,expected", [
    ("WAITING_LOGIN", "LOGIN_TIMEOUT"),
    ("VERIFICATION_REQUIRED", "VERIFICATION_TIMEOUT"),
    ("LOGIN_SUCCESS", "SEARCH_TIMEOUT"),
])
def test_timeout_stage_and_no_duplicate_messages(phase, expected):
    out = []
    probe = check.Progress(out.append)
    for _ in range(3):
        probe.observe(phase, search=True)
    assert len(out) == (2 if phase == "LOGIN_SUCCESS" else 1)
    with pytest.raises(check.CheckFailed, match=expected):
        probe.timeout()


def test_stale_login_cannot_hide_challenge():
    probe = check.Progress(lambda _: None)
    probe.observe("LOGIN_SUCCESS", search=True)
    probe.observe("VERIFICATION_REQUIRED", search=True)
    assert not probe.web_ok
    with pytest.raises(check.CheckFailed, match="VERIFICATION_TIMEOUT"):
        probe.timeout()


def test_system_browser_not_treated_as_authenticated(monkeypatch, capsys):
    launch = Mock(side_effect=[True, False])
    monkeypatch.setattr(check.webbrowser, "open_new_tab", launch)
    assert account.main(["open"]) == 0
    launch.assert_called_once_with("https://app.meltwater.com/a/home")
    assert "LOGIN_SUCCESS" not in capsys.readouterr().out
    assert account.main(["open"]) == 16


def test_login_and_verify_are_independent(monkeypatch):
    login, verify = AsyncMock(), AsyncMock()
    monkeypatch.setattr(check, "login_only", login)
    monkeypatch.setattr(account, "verify_search", verify)
    assert account.main(["login", "--timeout", "75"]) == 0
    login.assert_awaited_once_with(75)
    verify.assert_not_awaited()
    for action in ["login", "verify", "switch"]:
        assert account.main([action, "--search-id", check.APP + "/a/explore/results?searchId=12345"]) == 0
        verify.assert_awaited_with("12345", action == "switch")
    assert verify.await_count == 3 and login.await_count == 1


@pytest.mark.parametrize("args", [
    ["login", "--timeout", "1"], ["login", "--timeout", "901"],
    ["login", "--timeout", "60", "--search-id", "123"],
    ["verify", "--search-id", "https://untrusted.invalid/a/explore/results?searchId=123"],
])
def test_bad_input_never_starts_login(args):
    with pytest.raises(SystemExit):
        account.main(args)


@pytest.mark.parametrize("code,rc", list(check.FAILURE_CODES.items()))
def test_cli_errors_are_distinct(monkeypatch, code, rc, capsys):
    monkeypatch.setattr(check, "login_only", AsyncMock(side_effect=check.CheckFailed(code)))
    assert account.main(["login"]) == rc
    assert f"[{code}]" in capsys.readouterr().err


def test_offline_doctor_never_claims_login(monkeypatch, capsys):
    monkeypatch.setattr(check.importlib.util, "find_spec", lambda _: None)
    assert account.main(["doctor"]) == 2
    out = capsys.readouterr().out
    assert "缺少" in out and "LOGIN_SUCCESS" not in out
