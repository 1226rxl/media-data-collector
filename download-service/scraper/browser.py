"""浏览器启动与登录封装"""
import asyncio
import sys
from pathlib import Path
from typing import Optional
from urllib.parse import urlsplit
from playwright.async_api import async_playwright, Page, Browser, BrowserContext
from loguru import logger

# 添加项目根目录到Python路径
sys.path.insert(0, str(Path(__file__).parent.parent))
from utils.paths import get_data_path


class BrowserSession:
    def __init__(self, config: dict):
        self.cfg = config
        self._playwright = None
        self.browser: Browser = None
        self.context: BrowserContext = None
        self.page: Page = None
        self.api_token = None  # 存储拦截到的 API token
        self._token_future: Optional[asyncio.Future] = None  # wait_for_api_token 的等待点

    async def __aenter__(self):
        await self.start()
        return self

    async def __aexit__(self, *_):
        await self.close()

    async def start(self):
        self._playwright = await async_playwright().start()
        self.browser = await self._playwright.chromium.launch(
            headless=self.cfg["scraper"]["headless"]
        )
        self.context = await self.browser.new_context(
            viewport={"width": 1280, "height": 900},
            user_agent=(
                "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/124.0.0.0 Safari/537.36"
            ),
        )
        self.page = await self.context.new_page()

        # 拦截 API token 响应（逻辑抽到 _handle_token_response / pick_token，便于单测）
        self.page.on("response", self._handle_token_response)
        self.page.on("console", lambda msg: logger.debug(f"Browser: {msg.text}"))
        self.page.on("requestfailed", lambda _req: logger.debug("Browser request failed"))

        logger.info("Browser started")

    # ── Token 拦截逻辑（从原 handle_response 闭包抽出，便于单测） ──

    @staticmethod
    def is_token_response_url(url: str) -> bool:
        """URL 是否可能是 token 相关响应。与原闭包的匹配规则一致。"""
        return any(k in url for k in ('token', 'oauth', 'auth', 'resetToken'))

    @staticmethod
    def response_label(url: str) -> str:
        parsed = urlsplit(url)
        return f"{parsed.netloc}{parsed.path}"

    @staticmethod
    def pick_token(url: str, status: int, data, current_token) -> Optional[str]:
        """从一条 token 相关响应中挑选要保留的 token。

        返回值含义：
        - 非 None：用该值覆盖 self.api_token
        - None：保持 self.api_token 不变

        与原闭包选择逻辑一致：
        - resetToken URL 且 data 含 'token' 键 -> 始终覆盖（resetToken 是真正的 API token）
        - 否则，仅当当前无 token 时，才从备选键取值
        - 非 200 或非 dict -> 不取
        """
        if status != 200:
            return None
        if not isinstance(data, dict):
            return None
        # The identity-provider accessToken is the token accepted by the
        # unified-search API. Auth0's earlier OAuth token can arrive first,
        # but using it causes "Missing token issuer" (HTTP 401).
        if "gaf-identity-provider" in url and ("/token" in url or "resetToken" in url):
            return (data.get("accessToken") or data.get("access_token")
                    or data.get("token") or data.get("idToken") or data.get("id_token"))
        if 'resetToken' in url:
            return (data.get('token') or data.get('access_token') or data.get('accessToken')
                    or data.get('idToken') or data.get('id_token'))
        if not current_token:
            return (data.get('access_token') or data.get('accessToken')
                    or data.get('token') or data.get('idToken') or data.get('id_token'))
        return None

    async def _handle_token_response(self, response) -> None:
        """处理每一条响应，命中 token 相关 URL 时尝试提取 token。"""
        if not self.is_token_response_url(response.url):
            return
        try:
            response_label = self.response_label(response.url)
            logger.info(f"Token-related response: {response_label} {response.status}")
            if response.status != 200:
                return
            data = await response.json()
            keys = list(data.keys()) if isinstance(data, dict) else type(data).__name__
            logger.info(f"Token endpoint response keys: {keys}")
            token = self.pick_token(response.url, response.status, data, self.api_token)
            if token:
                self.api_token = token
                logger.info(f"✓ Intercepted API token from {response_label}")
                self._notify_token_waiter(token)
        except Exception as e:
            es = str(e)
            # 200 响应却读不出 body（Network.getResponseBody）= token 可能静默丢失，升级到 INFO
            if response.status == 200 and ("getResponseBody" in es or "No resource" in es):
                logger.info(f"⚠️ 200 响应 body 读取失败，token 可能丢失: {response_label}")
            else:
                logger.debug(f"token response parse skipped: {response_label} ({type(e).__name__})")

    def _notify_token_waiter(self, token: str) -> None:
        """若有 wait_for_api_token 在等，把刚拿到的 token 通知它。"""
        fut = self._token_future
        if fut is not None and not fut.done():
            try:
                fut.set_result(token)
            except asyncio.InvalidStateError:
                pass  # 已被取消/已设置，忽略

    async def wait_for_api_token(self, timeout: float = 30.0) -> Optional[str]:
        """等待 resetToken 响应被拦截到。

        - 若 api_token 已存在，立即返回；
        - 否则挂起等待，直到 handler 拦截到 token 或超时。

        替代原来的固定 sleep(2)/sleep(3)，消除"resetToken 晚到"的时序竞争。
        """
        if self.api_token:
            return self.api_token
        if self._token_future is None or self._token_future.done():
            self._token_future = asyncio.get_running_loop().create_future()
        try:
            return await asyncio.wait_for(self._token_future, timeout=timeout)
        except asyncio.TimeoutError:
            logger.warning(f"等待 token 拦截超时（{timeout}s）")
            return None

    async def login(self) -> bool:
        auth = self.cfg["auth"]
        site = self.cfg["site"]

        logger.info(f"Navigating to login page: {site['login_url']}")
        await self.page.goto(site["login_url"], wait_until="domcontentloaded", timeout=60000)
        try:
            await self.page.wait_for_load_state("networkidle", timeout=10000)
        except Exception:
            logger.debug("Login page did not reach networkidle; continuing with DOM readiness")

        await asyncio.sleep(3)

        await self.page.screenshot(path=str(get_data_path("login_page.png")))
        logger.info("Screenshot saved")

        page = self.page
        username_sel = auth.get("username_selector", "input[type='email']")
        password_sel = auth.get("password_selector", "input[type='password']")
        submit_sel = auth.get("submit_selector", "button[type='submit']")
        next_button = auth.get("next_button", "button:has-text('Next')")
        login_button = auth.get("login_button", "button:has-text('Login')")
        success_indicator = auth.get("success_indicator", "[class*='dashboard']")

        await asyncio.sleep(1)

        logger.info("Step 1: Finding email input and entering username...")

        email_input = await page.query_selector("input[type='email'], input[name='email']")
        if email_input:
            logger.info("Email input found, filling...")
            await email_input.fill("")
            await email_input.type(auth["username"], delay=50)
            await asyncio.sleep(0.5)

            await self.page.keyboard.press("Enter")
            await asyncio.sleep(3)

        await self.page.screenshot(path=str(get_data_path("after_email.png")))
        logger.info("Screenshot saved after email step")

        logger.info("Step 2: Checking URL and looking for password field...")
        current_url = page.url

        if "authorize" in current_url or "auth0" in current_url:
            logger.info("Redirected to Auth0, looking for password field...")

        await page.wait_for_timeout(2000)

        password_input = page.locator(password_sel).first
        try:
            await password_input.fill(auth["password"], timeout=60000)
            logger.info("Password entered, clicking Login button...")

            login_btn = await page.query_selector(login_button)
            if not login_btn:
                login_btn = await page.query_selector("button:has-text('Login')")
            if not login_btn:
                login_btn = await page.query_selector("button:has-text('Sign in')")
            if login_btn:
                await login_btn.click()
            else:
                await password_input.press("Enter", timeout=15000)
        except Exception as error:
            logger.warning(f"Password entry or submission did not complete: {type(error).__name__}")

        await asyncio.sleep(3)
        try:
            await self.page.screenshot(path=str(get_data_path("after_submit.png")))
        except Exception:
            pass  # 页面可能正在跳转，截图非必需

        # 保存页面HTML用于调试
        try:
            if logger.level("DEBUG").no <= logger._core.min_level:
                content = await self.page.content()
                with open(get_data_path("after_submit.html"), "w") as f:
                    f.write(content)
        except Exception as e:
            logger.warning(f"Could not save page content: {e}")

        try:
            await self.page.screenshot(path=str(get_data_path("after_login.png")))
        except Exception:
            pass

        try:
            # 等待重定向到主页
            await self.page.wait_for_url("**/home**", timeout=15000)
            logger.info("Login successful - redirected to home page")
            return True
        except Exception:
            # 如果没有重定向到home，检查其他成功指标
            try:
                await self.page.wait_for_selector("[class*='dashboard'], [class*='home'], app-dashboard, text=Welcome", timeout=10000)
                logger.info("Login successful")
                return True
            except Exception:
                current_url = self.page.url
                if "home" in current_url or "dashboard" in current_url or "sso-callback" in current_url:
                    # sso-callback 通常表示登录成功，正在处理回调
                    logger.info("Login successful - on home/dashboard page")
                    if "sso-callback" in current_url:
                        try:
                            await self.page.wait_for_url("**/a/home**", timeout=45000)
                            logger.info("Login session initialized - app home loaded")
                            await asyncio.sleep(5)
                        except Exception:
                            logger.warning("App home did not load after SSO callback")
                    return True
                logger.error("Login failed — success indicator not found")
                return False

    async def close(self):
        if self.browser:
            await self.browser.close()
        if self._playwright:
            await self._playwright.stop()
        logger.info("Browser closed")

    async def get_token(self) -> str:
        """获取 Meltwater API token"""
        import asyncio

        # 等待一段时间确保 token 被拦截
        await asyncio.sleep(2)

        if self.api_token:
            logger.info("Using intercepted API token")
            return self.api_token

        logger.error("No API token was intercepted during login")
        return ""
