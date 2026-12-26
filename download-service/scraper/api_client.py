"""Meltwater API 客户端 - 支持登录、token刷新和数据获取"""
import copy
import json
import asyncio
import os
import re
import sys
import httpx
from pathlib import Path
from urllib.parse import urlsplit
from time import perf_counter
from typing import List, Dict, Any, Optional
from datetime import datetime, timedelta
from playwright.async_api import Page
from loguru import logger

# 添加项目根目录到Python路径
sys.path.insert(0, str(Path(__file__).parent.parent))
from utils.paths import get_data_path
from utils.helpers import DAILY_CAP


def resolve_window_cap(max_items: Optional[int]) -> int:
    """统一采集限制：每个时间窗（生产路径=每日）最多 DAILY_CAP 条。

    None/0/负数/非法值 → DAILY_CAP；正数 → min(值, DAILY_CAP)。
    这是全系统唯一的下载限制，所有路径（CLI/REST/worker/batch）
    都经由 msearch_all 在此钳制。
    """
    try:
        val = int(max_items) if max_items else 0
    except (TypeError, ValueError):
        val = 0
    return DAILY_CAP if val <= 0 else min(val, DAILY_CAP)


class SplitSearchWindow(Exception):
    """The first page indicates that a smaller time window may paginate faster."""


class MeltwaterAPIClient:
    """Meltwater API 客户端"""
    
    BASE_URL = "https://unified-search.meltwater.io/1.0"
    TOKEN_FILE = "token.json"  # token缓存文件名
    MAX_PAGE_RETRIES = 3       # 单页连续失败重试次数（Fix D）
    RETRY_BACKOFF_BASE = 2     # 退避基数（秒）：BASE**n
    RETRY_BACKOFF_CAP = 60     # 退避上限（秒）
    MSEARCH_TIMEOUT = 120      # 单次 msearch 调用超时（秒，Fix C）

    # 在浏览器内 parse + 裁剪 hits，避免整页 JSON 经 CDP 回传拖慢
    _MSEARCH_EVALUATE_JS = r"""
            async (args) => {
                const { url, body, token } = args;
                const BODY_CAP = 8000;
                try {
                    const response = await fetch(url, {
                        method: 'POST',
                        headers: {
                            'Accept': '*/*',
                            'Content-Type': 'application/json',
                            'Origin': 'https://app.meltwater.com',
                            'Referer': 'https://app.meltwater.com/',
                            'authorization': 'Bearer ' + token,
                            'x-product-type': 'explore-dataservice',
                            'x-credit-pool-id': 'mi-explore-brand-volume-ip'
                        },
                        body: JSON.stringify(body),
                        credentials: 'include'
                    });
                    const text = await response.text();
                    if (!response.ok) {
                        return {
                            ok: false,
                            status: response.status,
                            body: text.slice(0, 4000)
                        };
                    }
                    let data;
                    try {
                        data = JSON.parse(text);
                    } catch (e) {
                        return {
                            ok: false,
                            status: response.status,
                            parseError: String(e.message || e),
                            body: text.slice(0, 2000)
                        };
                    }
                    if (data.error || data.response?.error) {
                        return { ok: false, status: response.status, apiError: data.error || data.response.error };
                    }
                    const resp = data.response || {};
                    const hits = resp.hits || [];
                    const slimHits = hits.map((h) => {
                        const g = h.gyda || {};
                        let b = g.body || '';
                        if (b.length > BODY_CAP) b = b.slice(0, BODY_CAP);
                        return {
                            id: h.id,
                            gyda: {
                                documentId: g.documentId,
                                externalId: g.externalId,
                                title: g.title,
                                ingress: g.ingress,
                                body: b,
                                url: g.url,
                                originalUrl: g.originalUrl,
                                sourceUrl: g.sourceUrl,
                                date: g.date,
                                fetchingTime: g.fetchingTime,
                                source: g.source,
                                provider: g.provider,
                                sourceId: g.sourceId,
                                mediaType: g.mediaType,
                                informationType: g.informationType,
                                mainAuthor: g.mainAuthor,
                                authors: g.authors,
                                keywords: g.keywords,
                                keyPhrases: g.keyPhrases,
                                namedEntities: g.namedEntities,
                                socialScores: g.socialScores,
                                metrics: g.metrics,
                                sentiment: g.sentiment,
                                originalSentiment: g.originalSentiment,
                                language: g.language,
                                country: g.country,
                                region: g.region,
                                place: g.place,
                                reach: g.reach,
                                potentialReach: g.potentialReach,
                                localReach: g.localReach,
                                globalReach: g.globalReach,
                                ave: g.ave,
                                emv: g.emv,
                                matchSentence: g.matchSentence,
                                discussionType: g.discussionType
                            }
                        };
                    });
                    return {
                        ok: true,
                        status: response.status,
                        hitCount: slimHits.length,
                        slimHits,
                        total: resp.total,
                        nextPagination: resp.nextPagination
                    };
                } catch (e) {
                    return { error: e.message || String(e) };
                }
            }
    """

    def __init__(self, page: Page, browser_session=None, *, http_client=None,
                 request_interval=0.0, max_concurrent_requests=4, rate_limit_cooldown=0.0):
        self.ACCOUNT_ID = os.environ.get("MELTWATER_ACCOUNT_ID", "").strip()
        if not re.fullmatch(r"[A-Za-z0-9_-]+", self.ACCOUNT_ID):
            raise ValueError("请配置有效的 MELTWATER_ACCOUNT_ID")
        self.verification_search_id = os.environ.get("MELTWATER_SEARCH_ID", "").strip()
        self.page = page
        self.desktop = getattr(browser_session, "desktop", False) is True
        if self.desktop:
            # A 401 can require a new interactive login during a page request.
            self.MSEARCH_TIMEOUT = 600
        self.browser_session = browser_session  # 保存browser session引用以获取拦截的token
        self.access_token: Optional[str] = None
        self.refresh_token: Optional[str] = None
        self.token_expires_at: Optional[datetime] = None
        self.token_saved_at: Optional[datetime] = None
        self.token_file_path = get_data_path(self.TOKEN_FILE)
        self.http_client = http_client
        self._request_interval = max(0.0, float(request_interval))
        self._rate_limit_cooldown = max(0.0, float(rate_limit_cooldown))
        self._request_slots = asyncio.Semaphore(max(1, min(4, int(max_concurrent_requests))))
        self._request_lock = asyncio.Lock()
        self._refresh_lock = asyncio.Lock()
        self._next_request_at = 0.0
        self._cooldown_until = 0.0
        self._access_block = None
        self._token_generation = 0
        self._failed_refresh_generation = None
        self._page_limit_ceiling = None

    async def _post_msearch(self, query: Dict[str, Any]) -> Dict[str, Any]:
        async with self._request_slots:
            async with self._request_lock:
                loop = asyncio.get_running_loop()
                while True:
                    if self._access_block:
                        raise PermissionError(self._access_block)
                    if self._refresh_lock.locked():
                        async with self._refresh_lock:
                            pass
                    delay = max(self._next_request_at, self._cooldown_until) - loop.time()
                    if delay <= 0:
                        break
                    await asyncio.sleep(delay)
                self._next_request_at = loop.time() + self._request_interval
            token = self.access_token
            generation = self._token_generation
            if self.http_client is None:
                result = await self._post_msearch_browser(query, token)
            else:
                result = await self._post_msearch_http(query, token)
            result["_token_generation"] = generation
            self._check_access(result)
            rate_limited = result.get("status") == 429
            if result.get("apiError"):
                rate_limited = rate_limited or self._msearch_error_meta(
                    {"error": result["apiError"]}
                ).get("_rate_limited", False)
            if rate_limited:
                self._cooldown_until = max(
                    self._cooldown_until,
                    loop.time() + self._rate_limit_cooldown,
                )
            return result

    def _check_access(self, result):
        # Stop queued pages as well. Never copy the response or account into an error.
        body = result.get("body")
        if isinstance(body, str) and not result.get("ok"):
            body = self._try_parse_json(body)
        body = body if isinstance(body, dict) else {}
        response = body.get("response")
        err = result.get("apiError") or body.get("error") or (
            response.get("error") if isinstance(response, dict) else None)
        error = err if isinstance(err, dict) else {}
        kind = str(error.get("errorType") or error.get("code") or err or "").casefold()
        if any(marker in kind for marker in ("quotaexceeded", "quota_exceeded", "quotaexhausted",
                                              "quota_exhausted", "insufficientcredits")):
            self._access_block = "[QUOTA_EXCEEDED] 服务提示额度不足，已停止。请核对账户额度。"
        elif (result.get("status") == 403 or str(error.get("status")) == "403"
              or str(error.get("code")) == "403"
              or any(marker in kind for marker in ("forbidden", "accessdenied", "access_denied"))):
            self._access_block = "[ACCESS_DENIED] 服务拒绝访问，已停止。请核对权限。"
        if self._access_block:
            raise PermissionError(self._access_block)

    async def _post_msearch_http(self, query, token):
        try:
            response = await self.http_client.post(
                f"{self.BASE_URL}/accounts/{self.ACCOUNT_ID}/msearch",
                json=query,
                headers={
                    "Accept": "*/*",
                    "Origin": "https://app.meltwater.com",
                    "Referer": "https://app.meltwater.com/",
                    "authorization": "Bearer " + (token or ""),
                    "x-product-type": "explore-dataservice",
                    "x-credit-pool-id": "mi-explore-brand-volume-ip",
                },
            )
        except httpx.RequestError as exc:
            return {"error": type(exc).__name__}
        if not response.is_success:
            return {"ok": False, "status": response.status_code, "body": response.text[:4000]}
        try:
            data = response.json()
        except ValueError:
            return {"ok": False, "status": response.status_code, "parseError": "Invalid JSON"}
        if not isinstance(data, dict) or not isinstance(data.get("response"), dict):
            return {
                "ok": False,
                "status": response.status_code,
                "apiError": data.get("error") if isinstance(data, dict) else None,
                "parseError": None if isinstance(data, dict) and data.get("error") else "Missing response",
            }
        error = data.get("error") or data["response"].get("error")
        if error:
            return {"ok": False, "status": response.status_code, "apiError": error}
        for hit in data["response"].get("hits") or []:
            body = hit.get("gyda") or {}
            if isinstance(body.get("body"), str):
                body["body"] = body["body"][:8000]
        return {"ok": True, "status": response.status_code, "body": data}

    async def _post_msearch_browser(self, query, token):
        """页内 fetch + slimHits，只把裁剪后的 hits 回 Python（对齐 119）。"""
        api_url = f"{self.BASE_URL}/accounts/{self.ACCOUNT_ID}/msearch"
        try:
            return await self.page.evaluate(
                self._MSEARCH_EVALUATE_JS,
                {
                    "url": api_url,
                    "body": query,
                    "token": token,
                },
            )
        except Exception as e:
            logger.error(f"API调用错误: {e}")
            return {"error": str(e)}

    async def _refresh_after_unauthorized(self, generation):
        async with self._refresh_lock:
            if generation != self._token_generation:
                return bool(self.access_token)
            if self._failed_refresh_generation == generation:
                return False
            self._failed_refresh_generation = generation
            if self.browser_session:
                self.browser_session.api_token = None
            if self.desktop:
                # Revalidate the same business account before retrying the original page.
                self.access_token = None
                await self.browser_session.login()
                self.page = self.browser_session.page
                if not await self.ensure_token():
                    return False
                self._token_generation += 1
                self._failed_refresh_generation = None
                return True
            token_data = await self._call_reset_token_api()
            if not (token_data and token_data.get("access_token")):
                token_data = await self._extract_token_from_storage()
            if not (token_data and token_data.get("access_token")):
                token_data = await self._relogin_for_token()
            if not (token_data and token_data.get("access_token")):
                return False
            self.access_token = token_data["access_token"]
            self._token_generation += 1
            self._failed_refresh_generation = None
            if self.browser_session:
                self.browser_session.api_token = self.access_token
            self._save_token_to_file()
            return True

    def _save_token_to_file(self):
        """保存 token 到 PostgreSQL 缓存"""
        if self.desktop:
            return
        try:
            from db import cache as pg_cache

            token_data = {
                "access_token": self.access_token,
                "refresh_token": self.refresh_token,
                "saved_at": datetime.now().isoformat(),
            }
            pg_cache.set_token(token_data)
            logger.info("💾 Token已保存到缓存")
        except Exception as e:
            logger.warning(f"保存token失败: {e}")

    def _load_token_from_file(self) -> bool:
        """从 PostgreSQL 缓存加载 token"""
        if self.desktop:
            return False
        try:
            from db import cache as pg_cache

            token_data = pg_cache.get_token()
            if not token_data:
                return False

            self.access_token = token_data.get("access_token")
            self.refresh_token = token_data.get("refresh_token")
            saved_at = token_data.get("saved_at")
            self.token_saved_at = None
            if saved_at:
                try:
                    self.token_saved_at = datetime.fromisoformat(saved_at)
                except (TypeError, ValueError):
                    pass

            if self.access_token:
                try:
                    saved_time = datetime.fromisoformat(saved_at)
                    time_diff = datetime.now() - saved_time
                    hours = int(time_diff.total_seconds() / 3600)
                    minutes = int((time_diff.total_seconds() % 3600) / 60)
                    time_str = f"{hours}小时{minutes}分钟前" if hours > 0 else f"{minutes}分钟前"
                    logger.info(f"📦 找到缓存的token（保存于{time_str}）")
                except Exception:
                    logger.info("📦 找到缓存的token")
                return True
            return False
        except Exception:
            return False

    @staticmethod
    def _token_max_age_minutes() -> int:
        try:
            return max(1, int(os.getenv("MELTWATER_TOKEN_MAX_AGE_MINUTES", "30")))
        except ValueError:
            return 30

    def load_recent_cached_token(self) -> bool:
        if not self._load_token_from_file() or self.token_saved_at is None:
            return False
        saved_at = self.token_saved_at
        if saved_at.tzinfo is not None:
            saved_at = saved_at.astimezone().replace(tzinfo=None)
        age_minutes = (datetime.now() - saved_at).total_seconds() / 60
        if not 0 <= age_minutes <= self._token_max_age_minutes():
            self.access_token = None
            self.refresh_token = None
            return False
        logger.info("Using recent cached token without preflight request")
        return True
    
    async def verify_token(self) -> bool:
        """
        验证当前token是否有效
        通过调用一个简单的API来测试token
        
        Returns:
            bool: token是否有效
        """
        if not self.access_token:
            return False
        
        logger.info("🔍 验证token有效性...")
        
        # 使用一个简单的API调用来验证token
        # 这里使用msearch API，但只请求1条数据
        from_date = datetime.now().replace(hour=12, minute=0, second=0, microsecond=0) - timedelta(days=1)
        to_date = datetime.now().replace(hour=12, minute=0, second=0, microsecond=0)
        
        if not self.verification_search_id:
            raise ValueError("请配置 MELTWATER_SEARCH_ID，或提供 search_id")
        query = self._build_search_query(self.verification_search_id, from_date, to_date, 1, 0)
        result = await self._post_msearch(query)
        
        if result.get("ok"):
            logger.info("✓ Token验证通过")
            return True
        elif result.get("status") == 401:
            logger.warning("✗ Token已过期")
            return False
        else:
            logger.warning(f"✗ Token验证失败")
            return False
    
    async def ensure_token(self) -> bool:
        """
        确保有可用的token
        优先使用缓存的token，如果无效则重新登录
        
        Returns:
            bool: 是否成功获取有效token
        """
        if self.desktop:
            return await self.login_and_get_token()
        logger.info("🔑 检查token缓存...")
        
        # 1. 尝试从缓存加载token
        if self._load_token_from_file():
            # 2. 验证token是否有效
            if await self.verify_token():
                logger.info("✓ 使用缓存的token（无需重新登录）")
                return True
            else:
                logger.info("⚠️  缓存的token已失效，需要重新登录获取新token...")
        else:
            logger.info("ℹ️  未找到有效的token缓存，需要重新登录...")
        
        # 3. 缓存无效或不存在，重新登录获取token
        logger.info("🔄 正在重新获取token...")
        if await self.login_and_get_token():
            # 4. 保存新token到缓存
            self._save_token_to_file()
            logger.info("✓ 新token已保存到缓存")
            return True
        
        logger.error("❌ 无法获取有效的token")
        return False
    
    async def login_and_get_token(self) -> bool:
        """获取 API token（事件驱动，替代原固定 sleep 的多级回退）。

        顺序：
        1) browser_session 已拦截到的 token（访问 explore 时 handler 捕获）
        2) 等待在途的 resetToken 响应（wait_for_api_token，最多 5s）
        3) 主动触发 resetToken 并网络层拦截（_call_reset_token_api，绕过 CORS）
        4) localStorage 兜底

        前提：调用前通常已完成登录（download_only 流程中 ensure_token 之前先 login +
        访问 explore）。这里不再重复 login()。
        """
        logger.info("正在获取初始token...")
        bs = self.browser_session

        # 方法1: 已拦截到的 token
        if bs and getattr(bs, "api_token", None):
            self.access_token = bs.api_token
            logger.info("从浏览器响应获取到 API token")
            return True

        # 方法2: 等待在途的 resetToken 响应（不再 sleep(2) 猜时间）
        if bs and not self.desktop:
            token = await bs.wait_for_api_token(timeout=5)
            if token:
                self.access_token = token
                logger.info("等待并获取到 API token")
                return True

        # 方法3: 主动触发 resetToken 并拦截（导航 explore + expect_response，绕过 CORS）
        logger.info("主动触发 resetToken 获取 token…")
        token_data = await self._call_reset_token_api()
        if token_data and token_data.get("access_token"):
            self.access_token = token_data["access_token"]
            if bs:
                bs.api_token = self.access_token
            logger.info("通过 resetToken 获取到 API token")
            return True

        if self.desktop:
            return False
        # 方法4: localStorage 兜底
        token_data = await self._extract_token_from_storage()
        if token_data and token_data.get("access_token"):
            self.access_token = token_data.get("access_token")
            self.refresh_token = token_data.get("refresh_token")
            logger.info("从 localStorage 获取到 API token")
            return True

        logger.error("无法获取token")
        return False

    async def _extract_token_from_storage(self) -> Optional[Dict[str, str]]:
        """从浏览器存储中提取token"""
        try:
            result = await self.page.evaluate("""
                () => {
                    // 检查 localStorage
                    const keys = Object.keys(localStorage);
                    for (const key of keys) {
                        try {
                            const item = localStorage.getItem(key);
                            if (!item) continue;
                            
                            // 尝试解析JSON
                            let data;
                            try {
                                data = JSON.parse(item);
                            } catch {
                                // 如果不是JSON，检查是否是JWT token
                                if (item.startsWith('eyJ')) {
                                    return { access_token: item };
                                }
                                continue;
                            }
                            
                            // 查找包含token的对象
                            if (data.access_token || data.accessToken || data.token) {
                                return {
                                    access_token: data.access_token || data.accessToken || data.token,
                                    refresh_token: data.refresh_token || data.refreshToken
                                };
                            }
                        } catch (e) {
                            console.error('Error parsing storage item:', e);
                        }
                    }
                    
                    // 检查 sessionStorage
                    const sessionKeys = Object.keys(sessionStorage);
                    for (const key of sessionKeys) {
                        try {
                            const item = sessionStorage.getItem(key);
                            if (!item) continue;
                            
                            let data;
                            try {
                                data = JSON.parse(item);
                            } catch {
                                if (item.startsWith('eyJ')) {
                                    return { access_token: item };
                                }
                                continue;
                            }
                            
                            if (data.access_token || data.accessToken || data.token) {
                                return {
                                    access_token: data.access_token || data.accessToken || data.token,
                                    refresh_token: data.refresh_token || data.refreshToken
                                };
                            }
                        } catch (e) {
                            console.error('Error parsing session item:', e);
                        }
                    }
                    
                    return null;
                }
            """)
            return result
        except Exception as e:
            logger.debug(f"无法访问localStorage (页面可能未加载): {e}")
            return None
    
    async def _trigger_token_generation(self):
        """访问页面触发token生成"""
        try:
            await self.page.goto("https://app.meltwater.com/a/explore", wait_until="networkidle", timeout=10000)
            await asyncio.sleep(2)
        except Exception as e:
            logger.warning(f"触发token生成失败: {e}")
    
    async def _call_reset_token_api(self) -> Optional[Dict[str, str]]:
        """触发并拦截 resetToken / identity refresh 响应来获取新 API token。

        重要：不能用 page.evaluate(fetch(...)) 直接调 resetToken——会被 CORS 拦死
        （响应不带 Access-Control-Allow-Credentials，实测 reset_api 返回 None）。
        改用 page.expect_response 在网络层捕获响应体，绕过 CORS。
        """
        def _is_api_token_url(url: str) -> bool:
            if self.desktop:
                endpoint = urlsplit(url)
                return (endpoint.scheme == "https" and endpoint.netloc == "live.gaf-identity-provider.meltwater.io"
                        and endpoint.path.rstrip("/").rsplit("/", 1)[-1] in {"token", "resetToken"})
            if "resetToken" in url:
                return True
            # 现网常见：gaf-identity-provider 的 token/refresh 才是 msearch 可用的 API token
            return "gaf-identity-provider" in url and ("resetToken" in url or "/token" in url)

        bs = self.browser_session
        try:
            async with self.page.expect_response(
                lambda r: _is_api_token_url(r.url), timeout=30000
            ) as resp_info:
                try:
                    await self.page.goto(
                        "https://app.meltwater.com/a/explore/list",
                        wait_until="domcontentloaded", timeout=15000,
                    )
                except Exception as e:
                    # 导航异常不致命——resetToken 可能仍会到达
                    logger.debug("Explore 导航未完成（{}）", type(e).__name__)
            resp = await resp_info.value
            data = await resp.json()
            token = ((data.get("token") or data.get("access_token")
                      or data.get("accessToken")) if isinstance(data, dict) else None)
            if token:
                logger.info("融文认证已更新")
                return {
                    "access_token": token,
                    "refresh_token": data.get("refresh_token") or data.get("refreshToken"),
                }
            logger.warning(
                "resetToken 响应无可用 token 字段: "
                f"{list(data.keys()) if isinstance(data, dict) else type(data).__name__}"
            )
        except Exception as e:
            if self.desktop:
                logger.warning("融文认证未完成（{}）", type(e).__name__)
                return None
            logger.warning(f"拦截 resetToken 响应失败: {e}")

        # expect_response 可能与 page.on("response") 竞态：handler 已写入 bs.api_token
        if bs and getattr(bs, "api_token", None):
            logger.info("改用浏览器会话已拦截到的 token")
            return {"access_token": bs.api_token}
        if bs:
            waited = await bs.wait_for_api_token(timeout=5)
            if waited:
                logger.info("等待后从浏览器会话拿到 token")
                return {"access_token": waited}
        return None

    async def _relogin_for_token(self) -> Optional[Dict[str, str]]:
        """resetToken 失败时的完整回退：重新登录并重新获取 API token。"""
        bs = self.browser_session
        if not bs:
            return None
        logger.info("resetToken 失败，尝试完整重新登录以获取 API token…")
        self.access_token = None
        bs.api_token = None
        try:
            ok = await bs.login()
        except Exception as e:
            logger.error(f"重新登录异常: {e}")
            return None
        if not ok:
            logger.error("重新登录失败")
            return None
        try:
            await self.page.goto(
                "https://app.meltwater.com/a/explore",
                wait_until="domcontentloaded",
                timeout=30000,
            )
        except Exception as e:
            logger.debug(f"重新登录后访问 explore 异常: {e}")
        if await self.login_and_get_token() and self.access_token:
            return {"access_token": self.access_token}
        token_data = await self._call_reset_token_api()
        if token_data and token_data.get("access_token"):
            return token_data
        token_data = await self._extract_token_from_storage()
        if token_data and token_data.get("access_token"):
            return token_data
        return None
    
    async def reset_token(self) -> bool:
        """
        通过refresh token更新access token
        
        Returns:
            bool: 是否成功更新token
        """
        if not self.refresh_token:
            logger.warning("没有refresh_token，尝试重新获取...")
            return await self.login_and_get_token()
        
        logger.info("正在刷新token...")
        
        # Meltwater可能使用Auth0或自定义的token刷新端点
        # 这里提供一个通用的实现框架
        refresh_url = "https://app.meltwater.com/api/auth/refresh"  # 需要根据实际情况调整
        
        result = await self.page.evaluate(f"""
            async () => {{
                try {{
                    const response = await fetch('{refresh_url}', {{
                        method: 'POST',
                        headers: {{
                            'Content-Type': 'application/json',
                        }},
                        body: JSON.stringify({{
                            refresh_token: '{self.refresh_token}'
                        }}),
                        credentials: 'include'
                    }});
                    
                    if (response.ok) {{
                        const data = await response.json();
                        return {{ success: true, data: data }};
                    }} else {{
                        return {{ success: false, status: response.status }};
                    }}
                }} catch (e) {{
                    return {{ success: false, error: e.message }};
                }}
            }}
        """)
        
        if result.get("success"):
            data = result.get("data", {})
            self.access_token = data.get("access_token") or data.get("accessToken")
            self.refresh_token = data.get("refresh_token") or data.get("refreshToken") or self.refresh_token
            logger.info("Token刷新成功")
            return True
        else:
            logger.error("Token刷新失败")
            # 如果刷新失败，尝试重新登录
            return await self.login_and_get_token()
    
    # 来源类别别名：X / 新闻 / 论坛 / 评论 / 博客 / Facebook / Instagram / YouTube / TikTok
    _SOURCE_ALIASES = {
        "x": "twitter",
        "twitter": "twitter",
        "news": "news",
        "blogs": "blogs",
        "blog": "blogs",
        "forums": "forums",
        "forum": "forums",
        "social_message_boards": "forums",
        "comments": "comments",
        "comment": "comments",
        "facebook": "facebook",
        "fb": "facebook",
        "instagram": "instagram",
        "ig": "instagram",
        "youtube": "youtube",
        "yt": "youtube",
        "tiktok": "tiktok",
    }

    def _normalize_sources(self, sources: list) -> list:
        out = []
        for raw in sources:
            key = str(raw).strip().lower()
            if not key:
                continue
            out.append(self._SOURCE_ALIASES.get(key, key))
        return list(dict.fromkeys(out))

    def _build_source_any_queries(self, sources: list) -> list:
        """构建平台来源 anyQueries，仅限指定类别，不加 mediaType=ot。

        A11 默认：X、新闻、论坛、评论、博客、Facebook、Instagram、YouTube、TikTok。
        新闻走 informationType=news（以及 socialOriginType=news）；论坛同时写
        forums 与 social_message_boards。Twitter/X 仍单独作为 term。
        不加 mediaType=ot，避免把微信/微博等「其他」一并打进来。
        """
        canonical = self._normalize_sources(sources)
        entries = []

        if "news" in canonical:
            entries.append({
                "field": "metaData.source.informationType",
                "value": "news",
                "type": "term",
            })

        origin_terms = []
        if "news" in canonical:
            origin_terms.append("news")
        if "blogs" in canonical:
            origin_terms.append("blogs")
        if "forums" in canonical:
            origin_terms.extend(["forums", "social_message_boards"])
        if "comments" in canonical:
            origin_terms.append("comments")
        if "facebook" in canonical:
            origin_terms.append("facebook")
        if "instagram" in canonical:
            origin_terms.append("instagram")
        if "youtube" in canonical:
            origin_terms.append("youtube")
        if "tiktok" in canonical:
            origin_terms.append("tiktok")
        for extra in canonical:
            if extra not in (
                "twitter",
                "news",
                "blogs",
                "forums",
                "comments",
                "facebook",
                "instagram",
                "youtube",
                "tiktok",
            ):
                origin_terms.append(extra)
        origin_terms = list(dict.fromkeys(origin_terms))
        if origin_terms:
            entries.append({
                "field": "metaData.source.socialOriginType",
                "values": origin_terms,
                "type": "terms",
            })

        if "twitter" in canonical:
            entries.append({
                "allQueries": [
                    {"field": "metaData.source.socialOriginType", "value": "twitter", "type": "term"}
                ],
                "type": "all",
            })

        return entries

    def _any_queries_has_origin(self, any_queries: list) -> bool:
        return any(
            isinstance(e, dict) and (
                e.get("field") == self._SOURCE_FIELD
                or self._contains_field(e, self._SOURCE_FIELD)
                or self._contains_field(e, self._MEDIA_TYPE_FIELD)
            )
            for e in any_queries
        )

    def _filter_sources(self, query: Dict, sources: list) -> int:
        """将查询中已有的 socialOriginType 过滤块整体替换为用户指定的平台列表。

        搜索 rune.allQueries 下的 anyQueries 块：如果其中任一条目包含
        metaData.source.socialOriginType，则重建整个 anyQueries 列表。
        返回替换次数（0 或 1）。
        """
        replaced = 0

        def _walk(obj):
            nonlocal replaced
            if replaced:
                return
            if isinstance(obj, dict):
                aq = obj.get("anyQueries")
                if isinstance(aq, list) and self._any_queries_has_origin(aq):
                    obj["anyQueries"] = self._build_source_any_queries(sources)
                    replaced += 1
                    return
                for v in obj.values():
                    if isinstance(v, (dict, list)):
                        _walk(v)
            elif isinstance(obj, list):
                for item in obj:
                    if isinstance(item, (dict, list)):
                        _walk(item)

        _walk(query)
        return replaced

    def _inject_source_filter(self, query: Dict, sources: list) -> int:
        """关键词注入会丢掉模板里的来源块，这里补回指定来源。"""
        injected = 0
        block = {
            "anyQueries": self._build_source_any_queries(sources),
            "type": "any",
        }

        def _walk(obj):
            nonlocal injected
            if isinstance(obj, dict):
                rune = obj.get("rune")
                if isinstance(rune, dict) and isinstance(rune.get("allQueries"), list):
                    rune["allQueries"].append(copy.deepcopy(block))
                    injected += 1
                    return
                for v in obj.values():
                    if isinstance(v, (dict, list)):
                        _walk(v)
            elif isinstance(obj, list):
                for item in obj:
                    if isinstance(item, (dict, list)):
                        _walk(item)

        _walk(query)
        return injected

    def _apply_source_filter(self, query: Dict, sources: list) -> int:
        if self._normalize_sources(sources) == ["news"]:
            # Explore 的“新闻”同时限制信息类型和媒体类型。旧社媒条件不能参与 OR。
            self._strip_template_scope_filters(
                query, strip_countries=False, strip_sources=True, strip_sites=False,
            )
            clauses = self._scope_clauses(query, "新闻来源")
            clauses[:] = [node for node in clauses if not (
                node.get("type") == "any" and node.get("anyQueries")
                and all(q.get("field") == self._INFO_TYPE_FIELD for q in node["anyQueries"])
            )]
            clauses.append({"type": "all", "allQueries": [
                {"field": self._INFO_TYPE_FIELD, "type": "term", "value": "news"},
                {"field": self._MEDIA_TYPE_FIELD, "type": "term", "value": "news"},
            ]})
            return 1
        n = self._filter_sources(query, sources)
        if n == 0:
            n = self._inject_source_filter(query, sources)
        if n == 0:
            raise ValueError("无法应用平台过滤，请重新获取可用的查询模板")
        return n

    @staticmethod
    def _scope_clauses(query: Dict, label: str) -> list:
        and_list = query["requests"][0]["request"]["query"].get("and", [])
        groups = [item["lowLevel"]["rune"]["allQueries"] for item in and_list
                  if isinstance(item.get("lowLevel", {}).get("rune", {}).get("allQueries"), list)]
        if len(groups) != 1:
            raise ValueError(f"无法应用{label}过滤，请重新获取可用的查询模板")
        return groups[0]

    def _apply_language_filter(self, query: Dict, languages: list) -> None:
        clauses = self._scope_clauses(query, "语言")
        field = "enrichments.languageCode"
        terms = {"field": field, "type": "terms", "values": list(languages)}

        def replace_in_and(nodes):
            found = False
            for i, node in enumerate(nodes):
                if node.get("field") == field:
                    nodes[i] = copy.deepcopy(terms)
                    found = True
                elif self._contains_field(node, field):
                    if node.get("type") != "all" or not isinstance(node.get("allQueries"), list):
                        raise ValueError("原语言过滤位于复合条件中，无法安全替换")
                    found |= replace_in_and(node["allQueries"])
            return found

        if not replace_in_and(clauses):
            clauses.append(terms)

    def _build_country_terms(self, countries: list) -> dict:
        """构建国家过滤 terms 查询块。

        格式与 Meltwater 原生查询一致：
            { field: "metaData.source.location.countryCode", values: [...], type: "terms" }
        """
        return {
            "field": "metaData.source.location.countryCode",
            "values": countries,
            "type": "terms",
        }

    def _filter_countries(self, query: Dict, countries: list) -> int:
        """替换或注入国家过滤。

        替换原国家条件，或与关键词、平台条件并列写入 rune.allQueries。
        返回替换/注入次数。
        """
        replaced = 0

        def _walk(obj):
            nonlocal replaced
            if replaced:
                return
            if isinstance(obj, dict):
                if obj.get("field") == "metaData.source.location.countryCode":
                    obj.clear()
                    obj.update(self._build_country_terms(countries))
                    replaced += 1
                    return
                for v in obj.values():
                    if isinstance(v, (dict, list)):
                        _walk(v)
            elif isinstance(obj, list):
                for item in obj:
                    if isinstance(item, (dict, list)):
                        _walk(item)

        _walk(query)

        if replaced > 0:
            logger.info(f"已替换国家过滤: {len(countries)} 个国家")
            return replaced

        for request in query.get("requests", []):
            conditions = request.get("request", {}).get("query", {}).get("and", [])
            for condition in conditions:
                rune = condition.get("lowLevel", {}).get("rune", {})
                if isinstance(rune.get("allQueries"), list):
                    rune["allQueries"].append(self._build_country_terms(countries))
                    return 1
        raise ValueError("无法应用国家过滤，请重新获取可用的查询模板")

    _COUNTRY_FIELD = "metaData.source.location.countryCode"
    _SOURCE_FIELD = "metaData.source.socialOriginType"
    _APP_TAG_FIELD = "metaData.applicationTags"
    _URL_FIELD = "metaData.analyzedUrl"
    _INFO_TYPE_FIELD = "metaData.source.informationType"
    _MEDIA_TYPE_FIELD = "metaData.mediaType"
    _NEAR_FIELDS = ["body.title.text", "body.ingress.text", "body.content.text"]

    # 中文/Office 弯引号、全角引号 → ASCII，避免进 Meltwater values 当字面量
    _KEYWORD_QUOTE_TRANSLATE = str.maketrans({
        "\u201c": '"',  # “
        "\u201d": '"',  # ”
        "\u2018": "'",  # ‘
        "\u2019": "'",  # ’
        "\uff02": '"',  # ＂
    })

    @classmethod
    def _normalize_keyword_quotes(cls, expression: str) -> str:
        if not expression:
            return expression
        return expression.translate(cls._KEYWORD_QUOTE_TRANSLATE)

    # 布尔前缀 → 现网 unified-search 已探针确认的 words 字段
    # author: 无独立 name 字段，用 source.name ∪ mainAuthor.handle 近似网页 author:
    _FIELD_OP_SPECS: Dict[str, Dict[str, Any]] = {
        "TITLE": {"fields": ["body.title.text"], "strip_at": False, "strip_hash": False},
        "SITE": {"fields": ["metaData.analyzedUrl"], "strip_at": False, "strip_hash": False},
        "HANDLE": {"fields": ["metaData.mainAuthor.handle"], "strip_at": True, "strip_hash": False},
        "FROM": {"fields": ["metaData.mainAuthor.handle"], "strip_at": True, "strip_hash": False},
        "AUTHOR": {
            "fields": ["metaData.source.name", "metaData.mainAuthor.handle"],
            "strip_at": True,
            "strip_hash": False,
        },
        "MENTION": {"fields": ["body.mentions"], "strip_at": True, "strip_hash": False},
        "TO": {"fields": ["body.mentions"], "strip_at": True, "strip_hash": False},
        "HASHTAG": {"fields": ["body.contentTags"], "strip_at": False, "strip_hash": True},
        "CHANNELID": {
            "fields": ["metaData.mainAuthor.externalId"],
            "strip_at": False,
            "strip_hash": False,
        },
    }

    @classmethod
    def _normalize_field_op_value(cls, kind: str, raw: str) -> str:
        spec = cls._FIELD_OP_SPECS[kind]
        val = (raw or "").strip()
        if spec.get("strip_at"):
            val = val.lstrip("@")
        if spec.get("strip_hash"):
            val = val.lstrip("#")
        return val

    @classmethod
    def _make_field_op_clause(cls, kind: str, values: list) -> Dict[str, Any]:
        """将 site:/handle:/author: 等编译为 rune any 子句（values 之间为 OR）。"""
        spec = cls._FIELD_OP_SPECS[kind]
        normed = []
        for v in values:
            nv = cls._normalize_field_op_value(kind, str(v))
            if nv and nv not in normed:
                normed.append(nv)
        return {
            "anyQueries": [
                {
                    "fields": list(spec["fields"]),
                    "values": normed,
                    "type": "words",
                }
            ],
            "type": "any",
        }

    @classmethod
    def _make_near_clause(cls, left_text: str, right_text: str, distance: int) -> Dict[str, Any]:
        """NEAR[/n] → words + slop（现网接受；type=near 会 400）。"""
        phrase = f"{left_text} {right_text}".strip()
        return {
            "anyQueries": [
                {
                    "fields": list(cls._NEAR_FIELDS),
                    "values": [phrase],
                    "type": "words",
                    "slop": max(1, int(distance)),
                }
            ],
            "type": "any",
        }

    @classmethod
    def _make_handle_clause(cls, handles: list) -> Dict[str, Any]:
        """兼容旧调用：等同 HANDLE 字段子句。"""
        return cls._make_field_op_clause("HANDLE", handles)

    @staticmethod
    def _contains_field(node: Any, field: str) -> bool:
        if isinstance(node, dict):
            if node.get("field") == field:
                return True
            return any(MeltwaterAPIClient._contains_field(v, field) for v in node.values())
        if isinstance(node, list):
            return any(MeltwaterAPIClient._contains_field(i, field) for i in node)
        return False

    def _extract_information_type_clause(self, node: Any) -> Optional[Dict]:
        """从模板节点中抽出「纯 informationType」子句，不带回国家/平台/站点。

        原项目注入后仍可能把整段含 informationType 的兄弟节点留下；若服务器
        intercept 把国家嵌在同一段里，就会出现「平台已无、国家还在」的窄查询。
        """
        if isinstance(node, dict):
            aq = node.get("anyQueries")
            if (
                isinstance(aq, list)
                and aq
                and node.get("type") == "any"
                and all(
                    isinstance(e, dict) and e.get("field") == self._INFO_TYPE_FIELD
                    for e in aq
                )
            ):
                return copy.deepcopy(node)
            for val in node.values():
                found = self._extract_information_type_clause(val)
                if found:
                    return found
        elif isinstance(node, list):
            for item in node:
                found = self._extract_information_type_clause(item)
                if found:
                    return found
        return None

    def _strip_template_scope_filters(
        self,
        query: Dict,
        *,
        strip_countries: bool,
        strip_sources: bool,
        strip_sites: bool = True,
    ) -> tuple[int, int]:
        """去掉 intercept 模板残留的国家 / 平台 / 站点 / 会话标签过滤。

        search_id 只用来拦住 msearch JSON 骨架；未指定 --countries / --sources
        （或 A11 未传这两项）时，默认全世界、全平台，不能把模板里的
        学生资助国家列表、平台白名单、官网 site、applicationTags 带进正式查询。
        """
        n_country = 0
        n_source = 0

        def drop(node: Any) -> bool:
            nonlocal n_country, n_source
            if not isinstance(node, dict):
                return False
            field = node.get("field")
            if strip_countries and field == self._COUNTRY_FIELD:
                n_country += 1
                return True
            if strip_sources and field == self._SOURCE_FIELD:
                n_source += 1
                return True
            # 平台白名单里常与 socialOriginType 并列的 mediaType=ot，一并去掉
            if strip_sources and field == self._MEDIA_TYPE_FIELD:
                n_source += 1
                return True
            if field == self._APP_TAG_FIELD:
                return True
            if strip_sites:
                fields = node.get("fields")
                if isinstance(fields, list) and self._URL_FIELD in fields:
                    return True
                mq = node.get("matchQuery")
                if isinstance(mq, dict):
                    mq_fields = mq.get("fields")
                    if isinstance(mq_fields, list) and self._URL_FIELD in mq_fields:
                        return True
            if strip_sources:
                aq = node.get("anyQueries")
                if isinstance(aq, list) and any(
                    self._contains_field(child, self._SOURCE_FIELD)
                    or self._contains_field(child, self._MEDIA_TYPE_FIELD)
                    for child in aq
                ):
                    # 勿误删纯 informationType 的 anyQueries
                    if not any(
                        self._contains_field(child, self._INFO_TYPE_FIELD)
                        for child in aq
                    ):
                        n_source += 1
                        return True
            # 两边都要清时，丢掉整段「国家 ∩ 平台」，避免只清掉国家后残留平台白名单
            if strip_countries and strip_sources and not self._contains_field(
                node, self._INFO_TYPE_FIELD
            ):
                has_country = self._contains_field(node, self._COUNTRY_FIELD)
                has_source = self._contains_field(
                    node, self._SOURCE_FIELD
                ) or self._contains_field(node, self._MEDIA_TYPE_FIELD)
                if has_country or has_source:
                    if has_country:
                        n_country += 1
                    if has_source:
                        n_source += 1
                    return True
            return False

        def walk(node: Any) -> Any:
            if drop(node):
                return None
            if isinstance(node, dict):
                for key, val in list(node.items()):
                    if isinstance(val, list):
                        node[key] = [x for x in (walk(i) for i in val) if x is not None]
                    elif isinstance(val, dict):
                        walked = walk(val)
                        if walked is None:
                            del node[key]
                        else:
                            node[key] = walked
                for key in ("anyQueries", "allQueries"):
                    if key in node and node[key] == []:
                        return None
                return node
            if isinstance(node, list):
                return [x for x in (walk(i) for i in node) if x is not None]
            return node

        walk(query)
        return n_country, n_source

    def _inject_keywords(self, query: Dict, expression: str, strict_operators: bool = False):
        """将布尔关键词表达式注入到查询的 rune 结构中。

        采用替换 values 数组的方式，保留原有的 rune 骨架结构不变。
        支持的语法:
            - OR / 逗号 = 同组内任意匹配（严格模式下逗号不是运算符）
            - AND       = 组间必须同时满足
            - NOT       = 排除后续词组
            - 括号 ()   = 分组
            - 引号 ""   = 短语（内部空格不拆分）
            - NEAR[/n]  = 邻近（编译为 words+slop，默认窗口 5）
            - 字段前缀（现网字段已探针）:
                site: / handle: / from: / author: / mention: / to: /
                hashtag: / channelid:

        字段前缀保留在 AST 中，可与普通词做跨类型 OR/AND，例如:
            handle:elonmusk OR Trump
            (site:x.com OR handle:nasa) AND rocket

        strict_operators=False（--keywords 默认，宽松模式）：
            运算符大小写不敏感（'and' 也当 AND），逗号等同 OR。
        strict_operators=True（--mw-operators，融文 UI 语法严格模式）：
            仅大写 AND/OR/NOT/NEAR 是运算符，小写视为普通词；逗号按空白忽略。

        PowerShell / 中文输入法常把 " 打成弯引号 “”；若不归一化，弯引号会进
        values 当字面量，API 返回 0 条。
        """
        import copy as _copy
        import re as _re

        field_kinds = set(self._FIELD_OP_SPECS.keys())

        # ── 词法分析 ──
        tokens = []
        i = 0
        s = self._normalize_keyword_quotes(expression)

        def _read_quoted(at: int) -> tuple:
            k = at + 1
            while k < len(s) and s[k] != '"':
                k += 1
            if k == len(s):
                raise ValueError("关键词表达式缺少结束引号")
            return s[at + 1 : k], k + 1

        while i < len(s):
            ch = s[i]
            if ch in "()":
                tokens.append(ch)
                i += 1
            elif ch == ",":
                if not strict_operators:
                    tokens.append(",")
                i += 1
            elif ch == '"':
                phrase, i = _read_quoted(i)
                tokens.append(("PHRASE", phrase))
            elif ch.isspace():
                i += 1
            else:
                j = i
                while j < len(s) and s[j] not in "(),\"" and not s[j].isspace():
                    j += 1
                word = s[i:j]
                upper = word.upper()
                if strict_operators:
                    op = word if word in ("AND", "OR", "NOT") else None
                else:
                    op = upper if upper in ("AND", "OR", "NOT") else None

                near_src = word if strict_operators else upper
                near_m = _re.fullmatch(r"NEAR(?:/(\d+))?", near_src)

                if op:
                    tokens.append(op)
                    i = j
                elif near_m:
                    dist = int(near_m.group(1) or "5")
                    tokens.append(("NEAR", dist))
                    i = j
                else:
                    matched_field = None
                    for kind in field_kinds:
                        if upper.startswith(kind + ":"):
                            matched_field = kind
                            break
                    if matched_field:
                        raw_val = word[len(matched_field) + 1 :]
                        if not raw_val and j < len(s) and s[j] == '"':
                            raw_val, j = _read_quoted(j)
                        tokens.append(("FIELD", matched_field, raw_val))
                        i = j
                    else:
                        tokens.append(word)
                        i = j

        pos = 0

        def peek_raw():
            return tokens[pos] if pos < len(tokens) else None

        def peek():
            t = peek_raw()
            if isinstance(t, tuple):
                return t[0]
            return t

        def consume():
            nonlocal pos
            t = tokens[pos]
            pos += 1
            return t

        def match(expected):
            if peek() == expected:
                consume()
                return True
            return False

        def parse_atom():
            """atom → '(' expr ')' | field(+same-kind)* | phrase"""
            if peek() == "(":
                consume()
                inner_and, inner_not = parse_expr()
                if not match(")"):
                    raise ValueError("关键词表达式缺少右括号")
                return ("expr", inner_and, inner_not)
            if peek() == "FIELD":
                _tok, kind, v0 = consume()
                vals = []
                nv0 = self._normalize_field_op_value(kind, v0)
                if not nv0:
                    raise ValueError(f"{kind}: 缺少字段值")
                vals.append(nv0)
                while peek() == "FIELD":
                    nxt = peek_raw()
                    if not (isinstance(nxt, tuple) and nxt[0] == "FIELD" and nxt[1] == kind):
                        break
                    _t, _k, v = consume()
                    nv = self._normalize_field_op_value(kind, v)
                    if not nv:
                        raise ValueError(f"{kind}: 缺少字段值")
                    if nv not in vals:
                        vals.append(nv)
                return ("field", kind, vals)
            words = []
            while peek() and peek() not in (",", "(", ")", "AND", "OR", "NOT", "FIELD", "NEAR"):
                t = consume()
                if isinstance(t, tuple):
                    t = t[1]
                if t:
                    words.append(t)
            if not words:
                raise ValueError("关键词表达式缺少检索词或字段")
            return ("group", [" ".join(words)])

        def parse_near():
            left = parse_atom()
            if peek() == "NEAR":
                dist = consume()[1]
                right = parse_atom()
                return ("near", left, right, dist)
            return left

        def parse_or():
            branches = [parse_near()]
            while peek() in (",", "OR"):
                consume()
                branches.append(parse_near())
            return branches

        def parse_and():
            chains = [parse_or()]
            # 相邻的词组、字段和括号按 AND 连接。普通多词短语由 parse_atom 保留。
            while peek() not in (None, ")", "NOT"):
                match("AND")
                chains.append(parse_or())
            return chains

        def parse_expr():
            and_chains = parse_and()
            not_chains = []
            while peek() == "NOT":
                consume()
                not_chains.extend(parse_and())
            return and_chains, not_chains

        and_chains, not_chains = parse_expr()
        if pos != len(tokens):
            raise ValueError("关键词表达式存在未匹配的右括号")

        def _node_nonempty(node) -> bool:
            if node[0] == "group":
                return bool(node[1])
            if node[0] == "field":
                return bool(node[2])
            if node[0] == "near":
                return _node_nonempty(node[1]) and _node_nonempty(node[2])
            if node[0] == "expr":
                return bool(node[1] or node[2])
            return False

        def clean_chain(chain):
            out = []
            for branch in chain:
                if branch[0] in ("group", "field", "near"):
                    if _node_nonempty(branch):
                        out.append(branch)
                else:
                    a = [c for c in (clean_chain(ch) for ch in branch[1]) if c]
                    n = [c for c in (clean_chain(ch) for ch in branch[2]) if c]
                    if a or n:
                        out.append(("expr", a, n))
            return out

        clean_and_chains = [c for c in (clean_chain(ch) for ch in and_chains) if c]
        clean_not_chains = [c for c in (clean_chain(ch) for ch in not_chains) if c]

        def _has_content(chains) -> bool:
            for chain in chains:
                for branch in chain:
                    if branch[0] in ("group", "field", "near") and _node_nonempty(branch):
                        return True
                    if branch[0] == "expr" and (
                        _has_content(branch[1]) or _has_content(branch[2])
                    ):
                        return True
            return False

        if not _has_content(clean_and_chains) and not _has_content(clean_not_chains):
            logger.warning(f"关键词表达式解析后为空: {expression}")
            return

        def _atom_text(node) -> str:
            if node[0] == "group":
                return " ".join(node[1])
            if node[0] == "field":
                return " ".join(node[2])
            if node[0] == "near":
                return f"{_atom_text(node[1])} {_atom_text(node[2])}"
            return ""

        def _fill_keywords(node, words):
            if isinstance(node, dict):
                if "values" in node and isinstance(node["values"], list) and "field" not in node:
                    node["values"] = list(words)
                if "field" in node and node.get("field") == "body.contentTags":
                    if "values" in node and isinstance(node["values"], list):
                        node["values"] = list(words)
                    elif "value" in node:
                        node["value"] = words[0] if words else ""
                for v in node.values():
                    _fill_keywords(v, words)
            elif isinstance(node, list):
                for child in node:
                    _fill_keywords(child, words)

        def _find_keyword_leaf(node):
            if isinstance(node, dict):
                aq = node.get("anyQueries")
                if isinstance(aq, list) and len(aq) >= 2:
                    has_words = any(isinstance(e, dict) and "fields" in e for e in aq)
                    has_tags = any(
                        isinstance(e, dict) and e.get("field") == "body.contentTags"
                        for e in aq
                    )
                    if has_words and has_tags and node.get("type") == "any":
                        return node
                for v in node.values():
                    if isinstance(v, (dict, list)):
                        found = _find_keyword_leaf(v)
                        if found:
                            return found
            elif isinstance(node, list):
                for item in node:
                    if isinstance(item, (dict, list)):
                        found = _find_keyword_leaf(item)
                        if found:
                            return found
            return None

        def _count_kinds(chains):
            counts = {"group": 0, "field": 0, "near": 0, "expr": 0}
            field_kinds_seen = set()

            def walk_node(node):
                if node[0] == "group":
                    counts["group"] += 1
                elif node[0] == "field":
                    counts["field"] += 1
                    field_kinds_seen.add(node[1])
                elif node[0] == "near":
                    counts["near"] += 1
                elif node[0] == "expr":
                    counts["expr"] += 1
                    for ch in node[1]:
                        walk_chain(ch)
                    for ch in node[2]:
                        walk_chain(ch)

            def walk_chain(chain):
                for b in chain:
                    walk_node(b)

            for ch in chains:
                walk_chain(ch)
            return counts, field_kinds_seen

        and_list = query["requests"][0]["request"]["query"]["and"]
        if not any("lowLevel" in item for item in and_list):
            raise ValueError("查询模板缺少 lowLevel，无法注入关键词")
        for item in and_list:
            if "lowLevel" not in item:
                continue
            rune = item["lowLevel"]["rune"]
            old_queries = rune["allQueries"]
            if not old_queries:
                raise ValueError("rune.allQueries 为空，无法注入关键词")

            info_clause = None
            for extra in old_queries[1:]:
                info_clause = self._extract_information_type_clause(extra)
                if info_clause:
                    break

            leaf = _find_keyword_leaf(old_queries[0])

            def _make_group(words):
                if leaf is None:
                    return {
                        "anyQueries": [
                            {
                                "fields": list(self._NEAR_FIELDS),
                                "values": list(words),
                                "type": "words",
                            }
                        ],
                        "type": "any",
                    }
                entry = _copy.deepcopy(leaf)
                _fill_keywords(entry, words)
                return entry

            def _clause_from_node(node):
                if node[0] == "group":
                    return _make_group(node[1])
                if node[0] == "field":
                    return self._make_field_op_clause(node[1], node[2])
                if node[0] == "near":
                    return self._make_near_clause(
                        _atom_text(node[1]), _atom_text(node[2]), node[3]
                    )
                return None

            def _chain_only_groups(chain):
                vals = []
                for branch in chain:
                    if branch[0] != "group":
                        return None
                    vals.extend(branch[1])
                return vals or None

            def _emit_or_blocks(chain):
                blocks = []
                pending_kw = []
                pending_fields = {}

                def flush_kw():
                    nonlocal pending_kw
                    if pending_kw:
                        blocks.append({"allQueries": [_make_group(pending_kw)], "type": "all"})
                        pending_kw = []

                def flush_fields():
                    nonlocal pending_fields
                    for kind, vals in pending_fields.items():
                        blocks.append(
                            {"allQueries": [self._make_field_op_clause(kind, vals)], "type": "all"}
                        )
                    pending_fields = {}

                for branch in chain:
                    if branch[0] == "group":
                        flush_fields()
                        pending_kw.extend(branch[1])
                    elif branch[0] == "field":
                        flush_kw()
                        pending_fields.setdefault(branch[1], []).extend(branch[2])
                    elif branch[0] == "near":
                        flush_kw()
                        flush_fields()
                        blocks.append({"allQueries": [_clause_from_node(branch)], "type": "all"})
                    elif branch[0] == "expr":
                        flush_kw()
                        flush_fields()
                        b_and, b_not = branch[1], branch[2]
                        if b_not:
                            pos = _emit_and_elements(b_and)
                            neg = _emit_and_elements(b_not)
                            blocks.append(
                                {
                                    "matchQuery": {"allQueries": pos, "type": "all"},
                                    "notMatchQuery": {"allQueries": neg, "type": "all"},
                                    "type": "not",
                                }
                            )
                        elif len(b_and) == 1:
                            blocks.extend(_emit_or_blocks(b_and[0]))
                        else:
                            blocks.append(
                                {"allQueries": _emit_and_elements(b_and), "type": "all"}
                            )
                flush_kw()
                flush_fields()
                return blocks

            def _emit_and_elements(and_chains_local):
                elements = []
                for chain in and_chains_local:
                    if chain and all(b[0] == "field" and b[1] == "TITLE" for b in chain):
                        values = list(dict.fromkeys(v for b in chain for v in b[2]))
                        elements.append({"fields": ["body.title.text"], "type": "words", "values": values})
                        continue
                    if len(chain) == 1 and chain[0][0] in ("field", "near", "group"):
                        if chain[0][0] == "group":
                            elements.append(_make_group(chain[0][1]))
                        else:
                            elements.append(_clause_from_node(chain[0]))
                        continue
                    simple = _chain_only_groups(chain)
                    if simple is not None:
                        elements.append(_make_group(simple))
                        continue
                    if (
                        len(chain) == 1
                        and chain[0][0] == "expr"
                        and not chain[0][2]
                    ):
                        elements.extend(_emit_and_elements(chain[0][1]))
                        continue
                    elements.append({"anyQueries": _emit_or_blocks(chain), "type": "any"})
                return elements

            # 仅字段/NEAR、无关键词组时也可注入（不强制 leaf）
            counts, kinds_seen = _count_kinds(clean_and_chains)
            only_special = counts["group"] == 0 and counts["expr"] == 0 and (
                counts["field"] > 0 or counts["near"] > 0
            )
            if only_special and not clean_not_chains and kinds_seen != {"TITLE"}:
                elements = _emit_and_elements(clean_and_chains)
                if len(elements) == 1:
                    new_kw_entry = elements[0]
                    # field/near clause 已是 type=any；若是 all-block 再包一层
                    if new_kw_entry.get("type") == "all":
                        new_kw_entry = {"anyQueries": [new_kw_entry], "type": "any"}
                else:
                    new_kw_entry = {
                        "anyQueries": [{
                            "allQueries": [{
                                "allQueries": elements,
                                "type": "all",
                            }],
                            "type": "all",
                        }],
                        "type": "any",
                    }
                # 单 OR：handle:a OR handle:b 已在同一 field clause；handle OR near 走 or blocks
                if (
                    len(clean_and_chains) == 1
                    and _chain_only_groups(clean_and_chains[0]) is None
                    and not (
                        len(clean_and_chains[0]) == 1
                        and clean_and_chains[0][0][0] in ("field", "near")
                    )
                ):
                    new_kw_entry = {
                        "anyQueries": _emit_or_blocks(clean_and_chains[0]),
                        "type": "any",
                    }
            else:
                if leaf is None and counts["group"] > 0:
                    raise ValueError("无法从 rune 中提取关键词叶模板，无法注入关键词")

                negative_entries = _emit_and_elements(clean_not_chains)
                if negative_entries:
                    positive_entries = _emit_and_elements(clean_and_chains)
                    inner = {
                        "matchQuery": {"allQueries": positive_entries, "type": "all"},
                        "notMatchQuery": {"allQueries": negative_entries, "type": "all"},
                        "type": "not",
                    }
                    new_kw_entry = {
                        "anyQueries": [{
                            "allQueries": [inner],
                            "type": "all",
                        }],
                        "type": "any",
                    }
                elif (
                    len(clean_and_chains) == 1
                    and _chain_only_groups(clean_and_chains[0]) is None
                ):
                    new_kw_entry = {
                        "anyQueries": _emit_or_blocks(clean_and_chains[0]),
                        "type": "any",
                    }
                else:
                    positive_entries = _emit_and_elements(clean_and_chains)
                    new_kw_entry = {
                        "anyQueries": [{
                            "allQueries": [{
                                "allQueries": positive_entries,
                                "type": "all",
                            }],
                            "type": "all",
                        }],
                        "type": "any",
                    }

            new_all = [new_kw_entry]
            if info_clause:
                new_all.append(info_clause)
            rune["allQueries"] = new_all

            parts = []
            if (
                isinstance(new_kw_entry.get("anyQueries"), list)
                and new_kw_entry.get("type") == "any"
                and new_kw_entry["anyQueries"]
                and new_kw_entry["anyQueries"][0].get("type") == "all"
                and "allQueries" in new_kw_entry["anyQueries"][0]
            ):
                pass
            if len(clean_and_chains) == 1 and _chain_only_groups(clean_and_chains[0]) is None:
                nblocks = len(new_kw_entry.get("anyQueries") or [])
                parts.append(f"OR{nblocks}分支")
            elif clean_and_chains:
                parts.append(f"{len(clean_and_chains)}个AND链")
            if kinds_seen:
                parts.append("字段:" + ",".join(sorted(k.lower() for k in kinds_seen)))
            if counts["near"]:
                parts.append(f"NEAR×{counts['near']}")
            if clean_not_chains:
                parts.append(f"NOT{len(clean_not_chains)}组")
            if info_clause:
                parts.append("informationType")
            mode = "mw-operators严格" if strict_operators else "keywords宽松"
            shown = s if s == expression else f"{expression} ⇒ {s}"
            logger.info(f"关键词已注入[{mode}]: {shown} → {' + '.join(parts) or 'ok'}")

    def _apply_page_params(
        self,
        query: Dict[str, Any],
        *,
        search_id: str,
        from_date: datetime,
        to_date: datetime,
        limit: int,
        start: int,
        sort_by: str,
    ) -> None:
        """只改分页/日期/searchId，不重复注入关键词与平台。"""
        if "requests" not in query or not query["requests"]:
            return
        req0 = query["requests"][0].get("request")
        if not isinstance(req0, dict):
            return
        if "pagination" not in req0:
            req0["pagination"] = {}
        req0["pagination"]["start"] = start
        req0["pagination"]["limit"] = limit
        if "group" in req0["pagination"]:
            del req0["pagination"]["group"]
        req0["pagination"]["sort"] = {"on": sort_by, "order": "desc"}

        q = req0.get("query")
        if isinstance(q, dict) and "and" in q:
            date_filter_found = False
            for filter_item in q["and"]:
                if isinstance(filter_item, dict) and "date" in filter_item:
                    filter_item["date"]["from"] = from_date.strftime("%Y-%m-%dT%H:%M:%S.000Z")
                    filter_item["date"]["to"] = to_date.strftime("%Y-%m-%dT%H:%M:%S.999Z")
                    date_filter_found = True
                    break
            if not date_filter_found:
                q["and"].append({
                    "date": {
                        "from": from_date.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
                        "to": to_date.strftime("%Y-%m-%dT%H:%M:%S.999Z"),
                    }
                })
        self._update_search_id_in_query(query, search_id)

    def _user_query_template(self, template: Dict) -> Dict:
        """沿用结果请求的结构，不复制已保存的检索词、筛选、日期或分页游标。"""
        requests = (template or {}).get("requests", [])
        if len(requests) != 1 or requests[0].get("operation") is not None:
            raise ValueError("需要可回放的 Explore 结果模板，请重新获取搜索配置")
        original = requests[0]
        request = original.get("request", {})
        if not isinstance(request.get("query", {}).get("and"), list):
            raise ValueError("无法识别查询模板结构，未执行检索")
        # 不能从旧的 title、site 或带 OR 筛选的分支中复制普通词的搜索字段。
        leaf = {"type": "any", "anyQueries": [
            {"fields": list(self._NEAR_FIELDS), "type": "words", "values": []},
            {"field": "body.contentTags", "type": "terms", "values": []},
        ]}
        conditions = [{"lowLevel": {"rune": {"type": "all", "allQueries": [leaf]}}}]
        if any("hiddenDocuments" in part for part in request["query"]["and"]):
            conditions.append({"hiddenDocuments": {"excluded": True}})
        result = {k: original[k] for k in ("id", "dataSource", "operation") if k in original}
        result["request"] = {
            "query": {"and": conditions}, "timezone": "Asia/Shanghai",
            "documentFormat": copy.deepcopy(request.get("documentFormat", {"highlight": True})),
        }
        return {"requests": [result]}

    def _materialize_day_query(
        self,
        search_id: str,
        from_date: datetime,
        to_date: datetime,
        limit: int,
        sort_by: str,
        custom_query: Optional[Dict],
        keywords: Optional[str],
        sources: Optional[List[str]],
        countries: Optional[List[str]],
        mw_operators: Optional[str] = None,
        languages: Optional[List[str]] = None,
        scope_mode: str = "auto",
    ) -> Dict[str, Any]:
        """每个日历日窗只构建/注入一次查询骨架（关键词、平台、剥模板）。"""

        from datetime import timezone as tz

        if from_date.tzinfo is None:
            from_utc = (from_date - timedelta(hours=8)).replace(tzinfo=tz.utc)
        else:
            from_utc = from_date
        if to_date.tzinfo is None:
            to_utc = (to_date - timedelta(hours=8)).replace(tzinfo=tz.utc)
        else:
            to_utc = to_date

        if scope_mode == "saved":
            if any((keywords, mw_operators, sources, countries, languages)):
                raise ValueError("复现保存搜索时不能同时覆盖检索词或筛选条件")
            requests = (custom_query or {}).get("requests", [])
            if (len(requests) != 1 or requests[0].get("operation") is not None
                    or not requests[0].get("request", {}).get("query", {}).get("and")):
                raise ValueError("缺少可回放的保存搜索结果模板，无法保留原筛选")
            query = copy.deepcopy(custom_query)
        elif scope_mode == "auto" and (keywords or mw_operators):
            query = self._user_query_template(custom_query)
        elif custom_query:
            query = copy.deepcopy(custom_query)
        else:
            query = self._build_search_query(search_id, from_utc, to_utc, limit, 0, sort_by)

        self._apply_page_params(
            query,
            search_id=search_id,
            from_date=from_utc,
            to_date=to_utc,
            limit=limit,
            start=0,
            sort_by=sort_by,
        )

        if scope_mode == "saved":
            return query
        if mw_operators:
            self._inject_keywords(query, mw_operators, strict_operators=True)
        elif keywords:
            self._inject_keywords(query, keywords)

        kw_text = mw_operators or keywords or ""
        user_sites = bool(kw_text) and "site:" in kw_text.lower()
        n_country, n_source = self._strip_template_scope_filters(
            query,
            strip_countries=not countries,
            strip_sources=not sources,
            strip_sites=not user_sites,
        )
        if n_country or n_source:
            logger.info(
                f"日窗查询已清除模板残留过滤: 国家 {n_country} 处, 平台 {n_source} 处"
            )

        if sources:
            replaced = self._apply_source_filter(query, sources)
            logger.info(f"日窗已指定平台来源: {sources} (替换/注入 {replaced} 处)")
        if countries:
            replaced = self._filter_countries(query, countries)
            logger.info(f"日窗已指定国家过滤: {countries} (替换/注入 {replaced} 处)")
        if languages:
            self._apply_language_filter(query, languages)

        return query

    async def msearch(
        self,
        search_id: str,
        from_date: Optional[datetime] = None,
        to_date: Optional[datetime] = None,
        limit: int = 25,
        start: int = 0,
        custom_query: Optional[Dict] = None,
        keywords: Optional[str] = None,
        sources: Optional[List[str]] = None,
        countries: Optional[List[str]] = None,
        sort_by: str = "relevance",
        _retry_count: int = 0,
        *,
        prepared_query: Optional[Dict] = None,
        quiet: bool = False,
        mw_operators: Optional[str] = None,
    ) -> tuple[List[Dict[str, Any]], Dict]:
        """
        通过msearch API获取数据

        prepared_query: 日窗已物化的查询（只改分页）；有则不再每页注入关键词/平台。
        quiet: 分页翻页时减少 INFO 日志。
        """
        if _retry_count >= 3:
            logger.error("重试次数过多，放弃")
            return [], {}

        if self._refresh_lock.locked():
            async with self._refresh_lock:
                pass
        
        if not self.access_token:
            logger.error("没有access_token，请先登录")
            return [], {}
        
        if from_date is None:
            from_date = datetime.now().replace(hour=12, minute=0, second=0, microsecond=0) - timedelta(days=1)
        if to_date is None:
            to_date = datetime.now().replace(hour=12, minute=0, second=0, microsecond=0)
        
        from datetime import timezone as tz
        if from_date.tzinfo is None:
            from_date = (from_date - timedelta(hours=8)).replace(tzinfo=tz.utc)
        if to_date.tzinfo is None:
            to_date = (to_date - timedelta(hours=8)).replace(tzinfo=tz.utc)
        
        if not quiet:
            logger.info(
                f"正在调用msearch API (search_id={search_id}, from={from_date.strftime('%Y-%m-%d %H:%M')}, "
                f"to={to_date.strftime('%Y-%m-%d %H:%M')}, start={start}, limit={limit}, "
                f"sort={sort_by}, retry={_retry_count})..."
            )
        
        if prepared_query is not None:
            query = copy.deepcopy(prepared_query)
            self._apply_page_params(
                query,
                search_id=search_id,
                from_date=from_date,
                to_date=to_date,
                limit=limit,
                start=start,
                sort_by=sort_by,
            )
        else:
            query = self._materialize_day_query(
                search_id=search_id, from_date=from_date, to_date=to_date,
                limit=limit, sort_by=sort_by, custom_query=custom_query,
                keywords=keywords, mw_operators=mw_operators, sources=sources, countries=countries,
            )
            query["requests"][0]["request"]["pagination"]["start"] = start

        result = await self._post_msearch(query)
        
        if result.get("error"):
            logger.error(f"API调用错误: {result['error']}")
            return [], {
                "_retryable": True,
                "_msearch_error": "transport",
            }

        status = result.get("status")
        body = result.get("body", "")
        
        if not quiet:
            logger.info(f"API响应状态: {status}")
        if not self.desktop and not result.get("ok") and body:
            logger.error(f"API响应内容: {str(body)[:500]}")
        
        if status == 401:
            logger.warning("融文认证已失效")
            if _retry_count < 2:
                logger.info("token 失效，通过 resetToken / 重新登录刷新…")
                if await self._refresh_after_unauthorized(
                    result.get("_token_generation", self._token_generation)
                ):
                    logger.info("✓ 已刷新 token，重试请求...")
                    return await self.msearch(
                        search_id=search_id, from_date=from_date, to_date=to_date,
                        limit=limit, start=start, custom_query=custom_query,
                        keywords=keywords, sources=sources, countries=countries,
                        sort_by=sort_by,
                        _retry_count=_retry_count + 1,
                        prepared_query=prepared_query,
                        quiet=quiet,
                        mw_operators=mw_operators,
                    )
                logger.error("无法刷新 token（resetToken / 重新登录均失败）")
            else:
                logger.error("重试次数过多，放弃")
            return [], {
                "_retryable": True,
                "_msearch_error": "auth_refresh_failed",
            }
        
        if status == 429:
            logger.error("API 暂时限流 (429)")
            return [], {
                "_retryable": True,
                "_rate_limited": True,
                "_msearch_error": f"http_{status}",
            }

        if result.get("parseError"):
            logger.error(f"浏览器内 JSON 解析失败: {result.get('parseError')}")
            return [], {"_retryable": True, "_msearch_error": "parse_error"}

        if result.get("apiError"):
            err = result["apiError"]
            logger.error("服务返回业务错误，已省略响应内容")
            self._dump_msearch_debug({"error": err}, "body_error")
            return [], self._msearch_error_meta({"error": err})

        if not result.get("ok"):
            logger.error(f"API返回错误状态: {status}")
            parsed = self._try_parse_json(body) if isinstance(body, str) else None
            self._dump_msearch_debug(parsed or {"status": status, "body": str(body)[:2000]}, f"http_{status}")
            meta = self._msearch_error_meta(parsed)
            return [], meta if meta else {"_retryable": True, "_msearch_error": f"http_{status}"}

        # slimHits 路径（页内已裁剪）
        slim_hits = result.get("slimHits")
        if slim_hits is None:
            # 兼容旧 page.request 整包 body（测试/回退）
            raw_body = result.get("body")
            if isinstance(raw_body, str):
                try:
                    data = json.loads(raw_body)
                except json.JSONDecodeError as e:
                    logger.error(f"解析响应失败: {e}")
                    return [], {}
            elif isinstance(raw_body, dict):
                data = raw_body
            else:
                logger.error("响应缺少 slimHits 字段")
                return [], {"_retryable": True, "_msearch_error": "no_slimHits"}
        else:
            data = {
                "response": {
                    "hits": slim_hits,
                    "total": result.get("total"),
                    "nextPagination": result.get("nextPagination"),
                }
            }
            if not quiet:
                logger.info(f"API 精简回传 {result.get('hitCount', len(slim_hits))} 条 hits")

        items = self._parse_response(data, quiet=quiet)
        total = None
        if isinstance(data, dict) and isinstance(data.get("response"), dict):
            total = data["response"].get("total")
            if isinstance(total, dict) and total.get("relation") == "eq":
                # 预检和正式分页使用同一个精确总数。
                total = data["response"]["total"] = total.get("value")
        if not quiet:
            logger.info(f"获取到 {len(items)} 条数据 (msearch total={total})")
        
        return items, data

    @staticmethod
    def _try_parse_json(body: str) -> Optional[Dict]:
        if not body:
            return None
        try:
            data = json.loads(body)
            return data if isinstance(data, dict) else None
        except json.JSONDecodeError:
            return None

    @staticmethod
    def _msearch_error_meta(data: Optional[Dict]) -> Dict[str, Any]:
        """识别 Meltwater 业务错误（HTTP 200 但 body.error，或 4xx JSON）。"""
        if not isinstance(data, dict) or "error" not in data:
            return {}
        err = data.get("error")
        meta: Dict[str, Any] = {"_msearch_error": "service_error", "_retryable": True}
        # HTTP 200 包 429 错误体（search.rateLimitError）也要触发限流冷却
        if isinstance(err, dict) and "rateLimit" in str(err.get("errorType", "")):
            meta["_rate_limited"] = True
            meta["_msearch_error"] = "rate_limited"
        return meta

    def _dump_msearch_debug(self, data: Any, reason: str) -> None:
        """仅保存错误类别，不落盘完整服务响应。"""
        try:
            debug_path = get_data_path("api_response_debug.json")
            debug_path.parent.mkdir(exist_ok=True)
            with open(debug_path, "w", encoding="utf-8") as f:
                json.dump({"reason": reason}, f, ensure_ascii=False)
            logger.info(f"错误响应已保存到: {debug_path} ({reason})")
        except Exception as e:
            logger.warning(f"保存 msearch 错误响应失败: {e}")

    async def msearch_all(
        self,
        search_id: str,
        from_date: Optional[datetime] = None,
        to_date: Optional[datetime] = None,
        limit: int = 250,
        custom_query: Optional[Dict] = None,
        max_items: Optional[int] = None,
        keywords: Optional[str] = None,
        sources: Optional[List[str]] = None,
        countries: Optional[List[str]] = None,
        sort_by: str = "relevance",
        fallback_limit: int = 100,
        max_start: Optional[int] = None,
        on_page=None,
        mw_operators: Optional[str] = None,
        resume_at: int = 0,
        resume_count: int = 0,
        on_checkpoint=None,
        require_complete: bool = False,
        split_above: int | None = None,
        languages: Optional[List[str]] = None,
        scope_mode: str = "auto",
    ) -> List[Dict[str, Any]]:
        """
        下载所有数据（自动分页）

        Args:
            search_id: 搜索ID
            from_date: 开始日期（默认为昨天中午12点）
            to_date: 结束日期（默认为今天中午12点）
            limit: 每页数量（建议 250，失败回退 fallback_limit）
            custom_query: 自定义查询（可选）
            max_items: 最大获取数量（可选，None表示获取全部；无论传入多少都会
                统一钳制到 DAILY_CAP=10000——这是全系统唯一的采集限制）
            fallback_limit: limit 不被接受时的回退值
            max_start: 可选浅翻上限；默认不限制（整天按 start 翻到日上限）
            on_page: 可选回调 on_page(items)，每页成功后调用（用于立刻 upsert）
            mw_operators: 融文 UI 语法严格模式表达式（与 keywords 互斥；仅大写
                AND/OR/NOT 是运算符，小写视为普通词）
            resume_at, resume_count: 已提交的下一页位置和本窗口已采集条数
            on_checkpoint: 每页回调 (items, next_offset, count, finished)
            require_complete: 重试耗尽或分页中断时报告错误
            split_above: 首页命中数超过此值且未超过原窗口上限时通知调用方拆窗

        Returns:
            List[Dict]: 所有新闻列表
        """
        # 统一限制：每个时间窗（生产路径=每日）最多 DAILY_CAP 条。
        # 调用方无需传 max_items；传入值也会被钳制到 DAILY_CAP 以内。
        cap = resolve_window_cap(max_items)
        try:
            if max_items and int(max_items) > cap:
                logger.info(f"max_items={max_items} 超过每日上限，按 {cap} 截断")
        except (TypeError, ValueError):
            pass
        max_items = cap
        if resume_count >= max_items:
            return []

        all_items = []
        fetched = resume_count
        start = resume_at
        total = None
        page = 1
        consecutive_errors = 0  # Fix D：连续失败计数
        effective_limit = max(1, int(limit or 250))
        if self._page_limit_ceiling is not None:
            effective_limit = min(effective_limit, self._page_limit_ceiling)
        fallback_limit = max(1, int(fallback_limit or 100))
        limit_downgraded = effective_limit <= fallback_limit

        # 设置默认日期
        if from_date is None:
            from_date = datetime.now().replace(hour=12, minute=0, second=0, microsecond=0) - timedelta(days=1)
        if to_date is None:
            to_date = datetime.now().replace(hour=12, minute=0, second=0, microsecond=0)

        # 注意：时区转换在 msearch() 方法中统一处理，这里不需要转换
        logger.info(
            f"开始下载数据: {from_date.strftime('%Y-%m-%d %H:%M')} 到 "
            f"{to_date.strftime('%Y-%m-%d %H:%M')} (北京时间) limit={effective_limit} "
            f"窗上限={max_items}"
        )

        # 每个日历日窗只注入一次关键词/平台；翻页只改 start/limit
        day_query = self._materialize_day_query(
            search_id=search_id,
            from_date=from_date,
            to_date=to_date,
            limit=effective_limit,
            sort_by=sort_by,
            custom_query=custom_query,
            keywords=keywords,
            sources=sources,
            countries=countries,
            mw_operators=mw_operators,
            languages=languages,
            scope_mode=scope_mode,
        )

        while True:
            if self._page_limit_ceiling is not None:
                effective_limit = min(effective_limit, self._page_limit_ceiling)
            request_limit = min(effective_limit, max_items - fetched)
            logger.info(f"正在获取第 {page} 页 (start={start}, limit={request_limit})...")

            # Fix B+C：包裹 msearch 调用。wait_for 防单请求挂死（C），
            # try/except 捕获 evaluate 异常等（B），都归一为 ([], {}) 走下面的重试（D）。
            page_request_started = perf_counter()
            try:
                items, response_data = await asyncio.wait_for(
                    self.msearch(
                        search_id=search_id,
                        from_date=from_date,
                        to_date=to_date,
                        limit=request_limit,
                        start=start,
                        sort_by=sort_by,
                        prepared_query=day_query,
                        quiet=(page > 1),
                    ),
                    timeout=self.MSEARCH_TIMEOUT,
                )
            except PermissionError:
                raise
            except asyncio.TimeoutError:
                logger.error(f"第 {page} 页请求超时（{self.MSEARCH_TIMEOUT}s），视为失败")
                items, response_data = [], {
                    "_retryable": True,
                    "_msearch_error": "timeout",
                }
            except Exception as e:
                logger.error(f"第 {page} 页 msearch 异常: {e}")
                items, response_data = [], {
                    "_retryable": True,
                    "_msearch_error": "exception",
                }

            page_request_seconds = perf_counter() - page_request_started
            logger.info(
                f"METRIC msearch page={page} start={start} limit={request_limit} "
                f"request_seconds={page_request_seconds:.3f} items={len(items)} "
                f"outcome={response_data.get('_msearch_error', 'ok')}"
            )

            if not items:
                retryable = (not response_data) or bool(response_data.get("_retryable"))
                if retryable:
                    if response_data.get("_rate_limited") and consecutive_errors + 1 >= self.MAX_PAGE_RETRIES:
                        raise RuntimeError(f"429 Meltwater rate limited (http {response_data.get('_msearch_error')})")
                    if (
                        not response_data.get("_rate_limited")
                        and not limit_downgraded
                        and request_limit > fallback_limit
                        and (
                            response_data.get("_msearch_error")
                            or not response_data
                        )
                    ):
                        logger.warning(
                            f"limit={effective_limit} 本页失败，回退为 {fallback_limit} 重试"
                        )
                        effective_limit = fallback_limit
                        self._page_limit_ceiling = min(
                            self._page_limit_ceiling or fallback_limit, fallback_limit
                        )
                        limit_downgraded = True
                        consecutive_errors = 0
                        continue
                    if consecutive_errors < self.MAX_PAGE_RETRIES:
                        consecutive_errors += 1
                        wait = min(self.RETRY_BACKOFF_BASE ** consecutive_errors, self.RETRY_BACKOFF_CAP)
                        logger.warning(
                            f"第 {page} 页获取失败，{wait}s 后重试（{consecutive_errors}/{self.MAX_PAGE_RETRIES}）"
                        )
                        await asyncio.sleep(wait)
                        continue
                    logger.error(
                        f"第 {page} 页连续 {self.MAX_PAGE_RETRIES} 次失败，结束本时间窗"
                        f"（已获取 {fetched} 条）"
                    )
                    if require_complete:
                        raise RuntimeError(f"第 {page} 页重试耗尽，采集未完成")
                    break
                reported_total = (response_data.get("response") or {}).get("total")
                if require_complete and reported_total is None and not isinstance(
                    (response_data.get("response") or {}).get("hits"), list
                ):
                    raise RuntimeError(f"第 {page} 页缺少结果，无法判断是否零命中")
                if require_complete and max(int(reported_total or 0), total or 0) > fetched:
                    raise RuntimeError(f"第 {page} 页返回空结果，采集未完成")
                logger.info(f"第 {page} 页没有数据，停止")
                break

            consecutive_errors = 0  # 成功，重置

            if split_above is not None and start == 0:
                reported_total = (response_data.get("response") or {}).get("total")
                if reported_total is not None and split_above < int(reported_total) <= max_items:
                    raise SplitSearchWindow

            for i, it in enumerate(items):
                it["relevance_rank"] = start + i

            items = items[:max_items - fetched]
            if total is None and "response" in response_data:
                total = int(response_data["response"].get("total") or 0)
                logger.info(f"总共有 {total} 条数据")
            pagination = (response_data.get("response") or {}).get("nextPagination") or {}
            next_start = pagination.get("start", start + len(items))
            new_count = fetched + len(items)
            finished = new_count >= max_items or not pagination or bool(total and new_count >= total)
            if require_complete and new_count < max_items and (not total or new_count < total):
                if (total and not pagination) or (pagination and next_start != start + len(items)):
                    raise RuntimeError(f"第 {page} 页分页位置不连续，采集未完成")

            if on_page is not None:
                maybe = on_page(items)
                if asyncio.iscoroutine(maybe):
                    await maybe
            elif on_checkpoint is None:
                all_items.extend(items)
            fetched = new_count
            logger.info(f"已获取 {fetched}/{total or '?'} 条数据")

            if on_checkpoint is not None:
                on_checkpoint(items, next_start, fetched, finished)
            
            # 检查是否达到最大数量
            if max_items and fetched >= max_items:
                logger.info(f"已达到最大数量 {max_items}，停止")
                if on_page is None:
                    all_items = all_items[:max_items]
                break
            
            # 检查是否还有下一页
            if 'response' in response_data:
                next_pagination = response_data['response'].get('nextPagination')
                if not next_pagination:
                    logger.info("没有更多数据了（没有nextPagination）")
                    break
                
                # 更新start参数
                new_start = next_pagination.get('start', start + request_limit)

                if new_start <= start:
                    logger.info("nextPagination.start没有变化，停止")
                    break
                if max_start is not None and new_start >= int(max_start):
                    logger.info(
                        f"达到 start 上限 {max_start}，停止"
                    )
                    break
                start = new_start
                
                # 检查是否已经获取完所有数据
                if total and fetched >= total:
                    logger.info("已获取所有数据")
                    break
            else:
                logger.warning("响应中没有nextPagination信息，停止")
                break
            
            page += 1
            
            # 添加延迟避免请求过快
            if self._request_interval <= 0:
                await asyncio.sleep(0.5)
        
        logger.info(f"✓ 总共获取了 {fetched} 条数据")
        return all_items
    
    def _update_search_id_in_query(self, query_obj: Any, search_id: str) -> int:
        """
        递归更新查询中的所有searchId
        
        Args:
            query_obj: 查询对象（可能是dict、list或其他类型）
            search_id: 新的搜索ID
            
        Returns:
            int: 更新的searchId数量
        """
        import re
        
        count = 0
        
        if isinstance(query_obj, dict):
            for key, value in query_obj.items():
                # 检查是否是 metaData.applicationTags 字段
                if key == "field" and value == "metaData.applicationTags":
                    # 查找同级的 value 字段
                    if "value" in query_obj:
                        old_value = query_obj["value"]
                        # 更新 searchId
                        new_value = re.sub(r'searchId=\d+', f'searchId={search_id}', old_value)
                        if new_value != old_value:
                            query_obj["value"] = new_value
                            logger.info(f"✓ 已更新 searchId: {old_value} -> {new_value}")
                            count += 1
                
                # 递归处理嵌套结构（继续搜索，不要提前返回）
                count += self._update_search_id_in_query(value, search_id)
        
        elif isinstance(query_obj, list):
            for item in query_obj:
                count += self._update_search_id_in_query(item, search_id)
        
        return count
    
    def _build_search_query(
        self,
        search_id: str,
        from_date: datetime,
        to_date: datetime,
        limit: int,
        start: int,
        sort_by: str = "relevance",
    ) -> Dict:
        """
        构建搜索查询 - 使用 savedSearch 方式
        
        当指定search_id时，使用savedSearch参数而不是复杂的过滤器
        """
        
        to_str = to_date.strftime("%Y-%m-%dT%H:%M:%S.999Z")
        from_str = from_date.strftime("%Y-%m-%dT%H:%M:%S.000Z")
        
        return {
            "requests": [
                {
                    "id": "query_1",
                    "dataSource": "general-index",
                    "request": {
                        "query": {
                            "and": [
                                {
                                    "savedSearch": search_id
                                },
                                {
                                    "date": {
                                        "from": from_str,
                                        "to": to_str
                                    }
                                }
                            ]
                        },
                        "timezone": "Asia/Shanghai",
                        "pagination": {
                            "sort": {"on": sort_by, "order": "desc"},
                            "limit": limit,
                            "start": start
                        },
                        "documentFormat": {"highlight": True}
                    },
                    "outliers": None,
                    "interval": None,
                    "operation": "search",
                    "language": None,
                    "analysis": None,
                    "metrics": None
                }
            ]
        }
    
    def _parse_response(self, data: Dict, quiet: bool = False) -> List[Dict[str, Any]]:
        """解析API响应"""
        items = []
        
        if not data:
            return items
        
        # 新的API响应格式：单个response对象
        if 'response' in data and isinstance(data['response'], dict):
            hits = data['response'].get('hits', [])
            if not quiet:
                logger.info(f"从response.hits中找到 {len(hits)} 条记录")
            for hit in hits:
                gyda = hit.get('gyda', {})
                if not gyda:
                    continue
                    
                title = gyda.get('title') or ''
                ingress = gyda.get('ingress') or ''
                body = gyda.get('body') or ''
                
                # 提取作者信息
                main_author = gyda.get('mainAuthor', {})
                author_name = ''
                author_handle = ''
                author_url = ''
                if isinstance(main_author, dict):
                    author_handle = main_author.get('handle', '')
                    # 从authors数组中获取更多信息
                    authors = gyda.get('authors', [])
                    if authors and len(authors) > 0:
                        author_info = authors[0]
                        author_name = author_info.get('name', '')
                        author_url = author_info.get('url', '')
                
                # 提取社交媒体指标
                social_scores = gyda.get('socialScores', {})
                metrics = gyda.get('metrics', {})
                
                # 提取命名实体
                named_entities = gyda.get('namedEntities', [])
                entities_str = ', '.join([f"{e.get('name', '')}({e.get('type', '')})" for e in named_entities[:10]]) if named_entities else ''
                
                # 提取关键词和关键短语
                keywords = gyda.get('keywords', [])
                key_phrases = gyda.get('keyPhrases', [])
                
                score = hit.get("score")
                if score is None:
                    score = hit.get("_score")
                if score is None:
                    score = gyda.get("score")

                item = {
                    # 基本信息
                    "id": hit.get('id', gyda.get('externalId', '')),
                    "document_id": gyda.get('documentId', ''),
                    "external_id": gyda.get('externalId', ''),
                    "relevance_score": score,
                    
                    # 内容
                    "title": title[:500] if title else '',
                    "ingress": ingress[:500] if ingress else '',
                    "content": body[:2000] if body else '',  # 增加到2000字符
                    "full_content": body,  # 完整内容
                    
                    # URL和来源
                    "url": gyda.get('url', gyda.get('sourceUrl', '')),
                    "original_url": gyda.get('originalUrl', ''),
                    "source_url": gyda.get('sourceUrl', ''),
                    
                    # 时间
                    "published_at": gyda.get('date', ''),
                    "fetching_time": gyda.get('fetchingTime', ''),
                    
                    # 来源信息
                    "source": gyda.get('source', {}).get('name', '') if isinstance(gyda.get('source'), dict) else gyda.get('provider', ''),
                    "provider": gyda.get('provider', ''),
                    "source_id": gyda.get('sourceId', ''),
                    "media_type": gyda.get('mediaType', ''),
                    "information_type": gyda.get('informationType', ''),
                    
                    # 作者信息
                    "author": author_name or author_handle,
                    "author_handle": author_handle,
                    "author_name": author_name,
                    "author_url": author_url,
                    "author_verified": main_author.get('verifiedAccount', None) if isinstance(main_author, dict) else None,
                    "author_authority": main_author.get('authority', None) if isinstance(main_author, dict) else None,
                    
                    # 语言和地理
                    "language": gyda.get('language', ''),
                    "country": gyda.get('country', ''),
                    "region": gyda.get('region', ''),
                    "place": gyda.get('place', ''),
                    
                    # 情感分析
                    "sentiment": gyda.get('sentiment', ''),
                    "original_sentiment": gyda.get('originalSentiment', ''),
                    
                    # 影响力指标
                    "reach": gyda.get('reach', 0),
                    "potential_reach": gyda.get('potentialReach', 0),
                    "local_reach": gyda.get('localReach', 0),
                    "global_reach": gyda.get('globalReach', 0),
                    "ave": gyda.get('ave', 0),  # Advertising Value Equivalency
                    "emv": gyda.get('emv', 0),  # Earned Media Value
                    
                    # 社交媒体指标
                    "tw_followers": social_scores.get('tw_followers', 0) if social_scores else 0,
                    "tw_following": social_scores.get('tw_following', 0) if social_scores else 0,
                    "tw_retweets": social_scores.get('tw_retweets', 0) if social_scores else 0,
                    "tw_likes": social_scores.get('tw_likes', 0) if social_scores else 0,
                    "tw_replies": social_scores.get('tw_replies', 0) if social_scores else 0,
                    "fb_likes": social_scores.get('fb_likes', 0) if social_scores else 0,
                    "fb_shares": social_scores.get('fb_shares', 0) if social_scores else 0,
                    "fb_post_reactions": social_scores.get('fb_post_reactions', 0) if social_scores else 0,
                    
                    # 内容分析
                    "keywords": ', '.join(keywords) if keywords else '',
                    "key_phrases": ', '.join(key_phrases[:20]) if key_phrases else '',  # 前20个关键短语
                    "named_entities": entities_str,
                    
                    # 匹配信息
                    "match_sentence": gyda.get('matchSentence', ''),
                    "discussion_type": gyda.get('discussionType', ''),
                    
                    # 其他元数据
                    "is_hosted": gyda.get('isHosted', False),
                    "is_nsfw": gyda.get('isNsfw', False),
                    "restriction": gyda.get('restriction', ''),
                    "embed_url": gyda.get('embedUrl', ''),
                    "images": len(gyda.get('images') or []),  # 图片数量
                    "links": len(gyda.get('links') or []),  # 链接数量
                }
                items.append(item)
            return items
        
        # 旧的API响应格式：results或responses数组
        results = data.get("results", []) or data.get("responses", [])
        
        for resp in results:
            docs = resp.get("documents", []) if isinstance(resp, dict) else []
            for doc in docs:
                item = {
                    "id": doc.get("id", ""),
                    "title": doc.get("title", ""),
                    "content": doc.get("ingress", "") or doc.get("content", "")[:500],
                    "url": doc.get("url", ""),
                    "published_at": doc.get("publishedAt", ""),
                    "source": doc.get("source", {}).get("name", "") if isinstance(doc.get("source"), dict) else "",
                    "language": doc.get("language", ""),
                    "author": doc.get("author", ""),
                    "sentiment": doc.get("sentiment", ""),
                }
                items.append(item)
        
        return items
