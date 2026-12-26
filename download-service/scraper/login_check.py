"""Visible login diagnostics only. Never inspect form values, headers or browser storage."""
from __future__ import annotations

import argparse
import asyncio
import importlib.util
import os
from pathlib import Path
import re
import sys
import time
from urllib.parse import parse_qs, urlsplit
import webbrowser

APP = "https://app.meltwater.com"
HOME = APP + "/a/home"
CHALLENGE = re.compile(
    r"^(?:请完成(?:以下)?人机验证|人机验证|请验证您是人类|验证您是真人|我不是机器人|"
    r"verify (?:that )?you are (?:a )?human|i['’]m not a robot|security verification"
    r"|complete the security check)[.!。！…\s]*$", re.I)
DENIED = re.compile(r"^(?:access denied|you do not have access|访问被拒绝|无权访问|没有访问权限)[.。！! ]*$", re.I)
MESSAGES = {
    "WAITING_LOGIN": "请在融文窗口自行登录并完成必要验证，关闭窗口可取消。",
    "VERIFICATION_REQUIRED": "页面提示需要人工验证，请在官网自行完成。程序不会操作验证控件。",
    "LOGIN_SUCCESS": "已确认融文应用导航。仅代表网页登录成功，尚未验证搜索或采集权限。",
    "WAITING_SEARCH": "请在同一个标签页打开有权访问的 Explore 保存搜索。",
    "CHECKING_SEARCH": "正在核对指定搜索和业务账户。",
    "CANCELLED": "登录窗口已关闭，本次验证已取消。",
    "ACCESS_DENIED": "页面明确提示访问受限，请核对机构权限。",
    "RATE_LIMITED": "服务暂时限流，已停止核验。请稍后再试。",
    "NETWORK_ERROR": "官方页面无法加载，请检查网络连接或服务状态。",
    "BROWSER_ERROR": "无法启动浏览器，请运行 auth doctor 检查运行环境。",
    "LOGIN_TIMEOUT": "未确认进入融文应用。请检查登录进度，或用 auth open 在日常浏览器核对。",
    "VERIFICATION_TIMEOUT": "人工验证尚未完成。已停止等待，请勿连续重试。",
    "SEARCH_TIMEOUT": "已进入融文应用，但未确认保存搜索。请核对搜索权限和所选标签页。",
    "SEARCH_READ_TIMEOUT": "搜索结果读取超时，未保存会话。",
    "SEARCH_INTERRUPTED": "浏览器未能读取完整的搜索响应，未保存会话。",
    "SEARCH_FORMAT": "无法可靠识别搜索结果格式，未保存会话。",
    "SESSION_UNCONFIRMED": "无可用会话或后台核验未通过。请在方便时用 auth verify 手动核验。",
    "ACCOUNT_VERIFIED": "当前业务账户与保存搜索已核对，采集权限及配额仍未验证。",
}
FAILURE_CODES = {"CANCELLED": 130, "VERIFICATION_TIMEOUT": 11, "LOGIN_TIMEOUT": 12,
                 "SEARCH_TIMEOUT": 13, "ACCESS_DENIED": 14, "NETWORK_ERROR": 15,
                 "BROWSER_ERROR": 16, "SEARCH_READ_TIMEOUT": 17,
                 "SEARCH_INTERRUPTED": 18, "SEARCH_FORMAT": 19, "SESSION_UNCONFIRMED": 20, "RATE_LIMITED": 21}


def parse_search_id(value):
    value = value.strip()
    if re.fullmatch(r"[0-9]{1,32}", value):
        return value
    page = urlsplit(value)
    ids = parse_qs(page.query, keep_blank_values=True).get("searchId", [])
    if (page.scheme == "https" and page.netloc == "app.meltwater.com"
            and page.path.rstrip("/") == "/a/explore/results" and len(ids) == 1
            and re.fullmatch(r"[0-9]{1,32}", ids[0])):
        return ids[0]
    raise argparse.ArgumentTypeError("请提供数字 Search ID 或包含唯一 searchId 的融文 Explore 链接")


class CheckFailed(RuntimeError):
    def __init__(self, code):
        self.code = code
        super().__init__(f"[{code}] {MESSAGES[code]}")


class Progress:
    def __init__(self, emit=None):
        self.emit = emit or (lambda message: print(message, flush=True))
        self.started = time.monotonic()
        self.last = None
        self.web_ok = False
        self.login_announced = False

    def show(self, code):
        if self.last != code:
            elapsed = int(time.monotonic() - self.started)
            self.emit(f"[{code}] {elapsed}s  {MESSAGES[code]}")
            self.last = code

    def observe(self, state, *, search=False, target=False):
        if state in ("CANCELLED", "NETWORK_ERROR", "ACCESS_DENIED"):
            raise CheckFailed(state)
        self.web_ok = state == "LOGIN_SUCCESS"
        if self.web_ok:
            if not self.login_announced:
                self.show(state)
                self.login_announced = True
            if search:
                self.show("CHECKING_SEARCH" if target else "WAITING_SEARCH")
        else:
            self.login_announced = False
            self.show(state)

    def timeout(self):
        if self.last == "VERIFICATION_REQUIRED":
            raise CheckFailed("VERIFICATION_TIMEOUT")
        raise CheckFailed("SEARCH_TIMEOUT" if self.web_ok else "LOGIN_TIMEOUT")


def official_app(url):
    parsed = urlsplit(url)
    return (parsed.scheme == "https" and parsed.netloc == "app.meltwater.com"
            and parsed.path.startswith("/a/") and "callback" not in parsed.path.lower()
            and parsed.path.rstrip("/") != "/a/login")


async def page_state(page):
    """Classify only visible, allowlisted markers. A URL by itself proves nothing."""
    if page.is_closed():
        return "CANCELLED"
    url = page.url
    if url.startswith(("chrome-error://", "edge-error://")):
        return "NETWORK_ERROR"
    if await page.get_by_text(CHALLENGE).first.is_visible():
        return "VERIFICATION_REQUIRED"
    if await page.get_by_text(DENIED).first.is_visible():
        return "ACCESS_DENIED"
    trusted = official_app(url)
    if trusted and await page.locator(
        'a[href="/a/home"], a[href="https://app.meltwater.com/a/home"]'
    ).first.is_visible():
        if await page.locator(
            'a[href="/a/account"], a[href="https://app.meltwater.com/a/account"], '
            'a[href="/a/explore/list"], a[href="https://app.meltwater.com/a/explore/list"]'
        ).first.is_visible() and official_app(page.url):
            return "LOGIN_SUCCESS"
    return "WAITING_LOGIN"


async def wait_for_home(page, timeout, progress):
    from playwright.async_api import Error as BrowserError
    progress.show("WAITING_LOGIN")
    deadline = time.monotonic() + timeout
    try:
        response = await page.goto(APP + "/login", wait_until="domcontentloaded",
                                   timeout=min(60000, timeout * 1000))
        if response and response.status >= 500:
            raise CheckFailed("NETWORK_ERROR")
        while True:
            try:
                state = await page_state(page)
            except BrowserError:
                if page.is_closed():
                    raise CheckFailed("CANCELLED") from None
                # A redirect may replace the document while inspecting the visible navigation.
                state = "WAITING_LOGIN"
            progress.observe(state)
            if progress.web_ok:
                return
            if time.monotonic() >= deadline:
                progress.timeout()
            await asyncio.sleep(0.75)
    except BrowserError:
        raise CheckFailed("CANCELLED" if page.is_closed() else "NETWORK_ERROR") from None


async def launch_browser(chromium, silent):
    from playwright.async_api import Error as BrowserError
    if os.name == "nt" and not Path(chromium.executable_path).is_file():
        for channel in ("msedge", "chrome"):
            try:
                return await chromium.launch(channel=channel, headless=silent)
            except BrowserError:
                continue
    return await chromium.launch(headless=silent)


async def login_only(timeout=300):
    """One isolated web check. No collection imports, saved searches or persisted session."""
    from playwright.async_api import async_playwright, Error as BrowserError
    try:
        async with async_playwright() as engine:
            browser = await launch_browser(engine.chromium, False)
            try:
                ctx = await browser.new_context(accept_downloads=False)
                page = await ctx.new_page()
                await wait_for_home(page, timeout, Progress())
            finally:
                if browser.is_connected():
                    await browser.close()
    except BrowserError:
        raise CheckFailed("BROWSER_ERROR") from None
    print("仅完成独立网页登录验收。临时窗口已关闭，没有保存新会话或发起采集。")


def open_official():
    try:
        opened = webbrowser.open_new_tab(HOME)
    except (OSError, webbrowser.Error):
        opened = False
    if not opened:
        print(f"[BROWSER_ERROR] 请用常用浏览器手动打开 {HOME}")
        return 16
    print("[BROWSER_OPEN_REQUESTED] 已请求系统浏览器打开融文首页，请自行登录并完成验证。")
    print("此入口不读取浏览器状态，未确认登录结果，也不会为采集程序建立授权。")
    return 0


def doctor():
    """Check installation prerequisites without launching a browser or loading account data."""
    py_ok = sys.version_info >= (3, 11)
    print(f"Python {sys.version_info.major}.{sys.version_info.minor}  " + ("通过" if py_ok else "需要 3.11 或更高版本"))
    packages = ("playwright", "loguru", "dotenv", "yaml")
    missing = [p for p in packages if importlib.util.find_spec(p) is None]
    print("基础依赖  " + ("缺少 " + ", ".join(missing) if missing else "已找到"))
    found = []
    if "playwright" not in missing:
        try:
            from playwright.sync_api import sync_playwright
            with sync_playwright() as engine:
                if Path(engine.chromium.executable_path).is_file():
                    found.append("Chromium")
        except Exception:
            print("Playwright 驱动未能初始化，请检查安装环境。")
            missing.append("driver")
    if os.name == "nt":
        for name, rel in (("Edge", "Microsoft/Edge/Application/msedge.exe"),
                          ("Chrome", "Google/Chrome/Application/chrome.exe")):
            if any((Path(os.environ[k]) / rel).is_file() for k in
                   ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA") if os.environ.get(k)):
                found.append(name)
    print("独立窗口浏览器候选  " + ("、".join(found) if found else "未检测到，请检查 Chromium 安装"))
    print("会话保存  " + ("Windows 用户级加密" if os.name == "nt" else "仅本次运行"))
    print("只检查本机安装，不验证网络、账户、权限或剩余额度。")
    return 0 if py_ok and not missing and found else 2
