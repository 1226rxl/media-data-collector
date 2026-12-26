"""Interactive, user-owned Meltwater session for desktop collection."""
import asyncio
import json
from contextlib import AsyncExitStack
import os
import re
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from loguru import logger
from playwright.async_api import async_playwright, Error as BrowserError

from scraper.browser import BrowserSession
from scraper import session_store as store
from scraper.login_check import APP, CheckFailed, Progress, launch_browser, page_state
from utils.helpers import pick_replayable_msearch_body

RESULT = "/a/explore/results"
SEARCH_PATH = re.compile(r"/1\.0/accounts/([A-Za-z0-9_-]{1,128})/msearch/?")


def result_id(url):
    page = urlsplit(url)
    ids = parse_qs(page.query, keep_blank_values=True).get("searchId", [])
    if (page.scheme == "https" and page.netloc == "app.meltwater.com"
            and page.path.rstrip("/") == RESULT and len(ids) == 1
            and re.fullmatch(r"[0-9]{1,32}", ids[0])):
        return ids[0]
    return None


def result_metadata(response, wanted, *, include_rejections=False):
    """Identify a result query on the requested page. Reject errors before binding."""
    api = urlsplit(response.url)
    match = SEARCH_PATH.fullmatch(api.path)
    if not (match and api.scheme == "https" and api.netloc == "unified-search.meltwater.io"
            and (response.status == 200 or (include_rejections and response.status in (403, 429)))
            and response.request.method == "POST"):
        return None
    request = response.request
    try:
        sid = result_id(request.frame.url)
        if not sid or (wanted and sid != wanted):
            return None
        query = pick_replayable_msearch_body([request.post_data_json])
        if not query:
            return None
        entry = query["requests"][0]
        if entry.get("operation") is not None or not entry["request"]["pagination"]["limit"]:
            return None
        if not entry["request"]["query"]:
            return None
        return match[1], sid, query
    except (ValueError, TypeError, KeyError, BrowserError):
        return None


def _read_result_lines(data):
    """A multi-query response may contain an individual JSON document per line."""
    rows = [json.loads(line) for line in data.splitlines() if line.strip()]
    if not rows or any(not isinstance(row, dict) or row.get("error")
                       or not isinstance(row.get("response"), dict)
                       or row["response"].get("error") for row in rows):
        raise ValueError
    hits = [row for row in rows if {"total", "hits"} & row["response"].keys()]
    if len(hits) != 1:
        raise ValueError
    return hits[0]


async def _read_search_result(response):
    try:
        return await response.json()
    except json.JSONDecodeError as exc:
        # Only handle complete JSON lines. Never log or persist the response text.
        if exc.msg != "Extra data":
            raise
        return _read_result_lines(exc.doc)


async def verified_result(queue, page, *, timeout=30):
    """Wait for a complete response from this page, without issuing a new request."""
    loop = asyncio.get_running_loop()
    end = loop.time() + timeout
    error = "SEARCH_READ_TIMEOUT"
    first = None
    while loop.time() < end:
        if page.is_closed():
            raise CheckFailed("CANCELLED")
        try:
            response, result = await asyncio.wait_for(queue.get(), timeout=min(0.5, end-loop.time()))
        except TimeoutError:
            continue
        account, sid, template = result
        if response.status in (403, 429):
            raise CheckFailed("ACCESS_DENIED" if response.status == 403 else "RATE_LIMITED")
        if first is None:
            first = (account, sid)
        if first != (account, sid) or result_id(page.url) != sid:
            raise RuntimeError("搜索或业务账户已切换，已停止核验。")
        try:
            body = await asyncio.wait_for(_read_search_result(response), timeout=max(0, end-loop.time()))
        except TimeoutError:
            error = "SEARCH_READ_TIMEOUT"
            break
        except (ValueError, BrowserError) as exc:
            error = "SEARCH_FORMAT" if isinstance(exc, ValueError) else "SEARCH_INTERRUPTED"
            logger.warning("[{}] 当前结果无法完整读取，等待页面后续结果，不重新提交搜索。", error)
            continue
        if (not isinstance(body, dict) or body.get("error")
                or not isinstance(body.get("response"), dict)
                or body["response"].get("error")
                or not ({"total", "hits"} & body["response"].keys())
                or result_id(page.url) != sid):
            raise RuntimeError("当前搜索返回异常或已切换页面，已停止以避免使用错误账户。")
        return account, sid, template
    if page.is_closed():
        raise CheckFailed("CANCELLED")
    raise CheckFailed(error)


class DesktopSession(BrowserSession):
    desktop = True

    def __init__(self, search_id=None, *, fresh=False, worker=False, non_interactive=False):
        super().__init__({})
        if search_id and not re.fullmatch(r"[0-9]{1,32}", str(search_id)):
            raise ValueError("请提供有效的 Search ID")
        self.search_id = str(search_id) if search_id else None
        self.fresh = fresh
        self.worker = worker
        self.non_interactive = non_interactive
        self.resources = AsyncExitStack()
        self.account = self.profile = self.template = None

    async def __aenter__(self):
        try:
            self.resources.enter_context(store.exclusive())
            saved = None if self.fresh else store.read()
            if self.non_interactive and not saved:
                raise CheckFailed("SESSION_UNCONFIRMED")
            if self.worker and (not saved or saved["profile"] != os.environ.get("MDC_PROFILE")
                                or saved["account"] != os.environ.get("MELTWATER_ACCOUNT_ID")):
                raise RuntimeError("批量预检后的本机会话已改变，请重新确认任务。")
            self.account = saved["account"] if saved else None
            self.profile = saved["profile"] if saved else uuid4().hex
            self.search_id = self.search_id or (saved["search"] if saved else None)
            self._playwright = await self.resources.enter_async_context(async_playwright())
            await self._connect(saved)
            return self
        except BaseException:
            await self.resources.aclose()
            raise

    async def close(self):
        await self.resources.aclose()

    async def login(self):
        # Called only during an in-flight authentication recovery.
        await self._connect(store.read())
        return True

    async def _connect(self, saved):
        try:
            if self.non_interactive and (not saved or not saved.get("state")):
                raise CheckFailed("SESSION_UNCONFIRMED")
            if saved and await self._visit(saved["state"]):
                return
            if self.non_interactive:
                raise CheckFailed("SESSION_UNCONFIRMED")
            if saved:
                logger.info("[SESSION_UNCONFIRMED] 后台未能确认已有会话的有效性。")
            if self.worker:
                raise RuntimeError("后台会话已失效或未通过核验，请运行 auth verify 后重新预检。")
            logger.info("请在融文官方窗口登录并完成验证。关闭窗口可取消，本次最多等待 5 分钟。")
            if os.name == "nt":
                logger.info("将加密保存本机会话。用 auth logout 清除。")
            if not self.search_id:
                logger.info("登录后请在同一标签页打开一个有权使用的 Explore 保存搜索。")
            if not await self._visit(None):
                raise RuntimeError("登录或搜索验证超时，请核对账户和搜索权限后重试。")
        except BrowserError:
            raise RuntimeError("浏览器已关闭或页面无法加载。请检查网络及 Chromium 安装后重试。") from None

    async def _visit(self, state):
        if self.browser:
            await self.browser.close()
        silent = state is not None
        self.api_token = self._token_future = None
        try:
            self.browser = await launch_browser(self._playwright.chromium, silent)
        except BrowserError:
            raise CheckFailed("BROWSER_ERROR") from None
        self.resources.push_async_callback(self.browser.close)
        self.context = await self.browser.new_context(storage_state=state, accept_downloads=False)
        self.page = await self.context.new_page()
        ready = asyncio.get_running_loop().create_future()

        candidates = asyncio.Queue(maxsize=8)

        def observe(response):
            result = result_metadata(response, self.search_id, include_rejections=True)
            if result and not candidates.full():
                candidates.put_nowait((response, result))
                if not ready.done():
                    ready.set_result(None)

        progress = Progress(logger.info)
        self.page.on("response", observe)
        target = f"{APP}{RESULT}?searchId={self.search_id}" if self.search_id else None
        try:
            initial = await self.page.goto(target if silent else APP + "/login",
                                 wait_until="domcontentloaded", timeout=60000)
            if initial and initial.status in (403, 429):
                raise CheckFailed("ACCESS_DENIED" if initial.status == 403 else "RATE_LIMITED")
            if initial and initial.status >= 500:
                raise CheckFailed("NETWORK_ERROR")
            deadline = asyncio.get_running_loop().time() + (40 if silent else 300)
            opened = False
            while not ready.done():
                if self.page.is_closed():
                    raise CheckFailed("CANCELLED")
                if asyncio.get_running_loop().time() >= deadline:
                    if silent:
                        return False
                    progress.timeout()
                url = urlsplit(self.page.url)
                if silent and url.scheme == "https" and (
                        url.netloc == "auth.meltwater.com" or
                        (url.netloc == "app.meltwater.com" and url.path.startswith("/login"))):
                    return False
                if not silent:
                    try:
                        stage = await page_state(self.page)
                    except BrowserError:
                        if self.page.is_closed():
                            raise CheckFailed("CANCELLED") from None
                        stage = "WAITING_LOGIN"
                    if ready.done():
                        break
                    if stage == "WAITING_LOGIN" and progress.web_ok and result_id(self.page.url):
                        # The known Explore page can briefly omit its navigation during a search.
                        progress.show("CHECKING_SEARCH")
                    else:
                        progress.observe(stage, search=True, target=bool(target or result_id(self.page.url)))
                    if stage == "VERIFICATION_REQUIRED":
                        await asyncio.wait([ready], timeout=0.75)
                        continue
                if (target and not opened and (silent or progress.web_ok)
                        and url.scheme == "https" and url.netloc == "app.meltwater.com"
                        and url.path.startswith("/a/") and "callback" not in url.path
                        and result_id(self.page.url) != self.search_id):
                    opened = True
                    await self.page.goto(target, wait_until="domcontentloaded", timeout=60000)
                await asyncio.wait([ready], timeout=0.75)
            account, sid, template = await verified_result(candidates, self.page)
        except BrowserError:
            raise CheckFailed("CANCELLED" if self.page.is_closed() else "NETWORK_ERROR") from None
        finally:
            self.page.remove_listener("response", observe)

        if self.account and account != self.account:
            raise RuntimeError("业务账户已改变。已停止任务，请执行 auth switch 后重新确认。")
        self.account, self.search_id, self.template = account, sid, template
        if os.name == "nt":
            try:
                store.save(account, sid, self.profile, await self.context.storage_state())
            except OSError:
                raise RuntimeError("无法加密保存本机会话，未写入明文。请检查当前 Windows 用户权限。") from None
        else:
            logger.warning("当前系统仅本次使用登录会话，关闭后不会保存。")
        # Only bind this process after the requested search has been authorized.
        os.environ.update(MELTWATER_ACCOUNT_ID=account, MELTWATER_SEARCH_ID=sid,
                          MELTWATER_USERNAME="desktop-" + self.profile, MELTWATER_PASSWORD="",
                          MDC_PROFILE=self.profile)
        progress.show("ACCOUNT_VERIFIED")
        return True
