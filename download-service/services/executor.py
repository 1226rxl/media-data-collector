"""单任务 Meltwater 采集执行器：按天翻页，每页立刻 upsert。"""
import asyncio
import json
import sys
from contextlib import AsyncExitStack
from pathlib import Path
from time import perf_counter

from loguru import logger

_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT))

from app.constants import (
    DAILY_CAP,
    DEFAULT_SORT_BY,
    DEFAULT_SOURCES,
    PAGE_LIMIT,
    PAGE_LIMIT_FALLBACK,
    STANDALONE_CALLER_ID,
)
from app.crawl_scope import resolve_sources
from db import cache as pg_cache
from db import documents as doc_repo
from db import tasks as task_repo
from db.models import DownloadTask
from scraper.browser import BrowserSession
from scraper.session_store import browser_mode
from scraper.collection import collect_day, collect_days, resolve_day_concurrency
from scraper.runtime import open_api_client
from utils.helpers import split_date_range_by_day, to_naive_beijing


def _pick_msearch_body(raw: dict) -> dict | None:
    from utils.helpers import pick_replayable_msearch_body

    return pick_replayable_msearch_body([raw]) if isinstance(raw, dict) else None


def _intercept_file_path(search_id: str) -> Path:
    from utils.paths import get_data_path

    return get_data_path(f"intercepted_msearch_{search_id}.json")


def _load_intercept_file(search_id: str) -> dict | None:
    path = _intercept_file_path(search_id)
    if not path.is_file():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        logger.warning(f"读取本地 intercept 失败 {path}: {e}")
        return None
    return raw if isinstance(raw, dict) else None


def _save_intercept_file(search_id: str, payload: dict) -> None:
    path = _intercept_file_path(search_id)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        logger.info(f"✓ intercept 已写入本地文件 {path.name}")
    except OSError as e:
        logger.warning(f"写入本地 intercept 失败: {e}")


async def intercept_search_query(session: BrowserSession, search_id: str, wait_seconds: int = 120) -> bool:
    msearch_requests = []
    done = asyncio.Event()

    async def handle_request(request):
        if "msearch" in request.url and request.method == "POST" and request.post_data:
            try:
                msearch_requests.append(json.loads(request.post_data))
                done.set()
            except json.JSONDecodeError:
                pass

    session.page.on("request", handle_request)
    explore_url = f"https://app.meltwater.com/a/explore/results?searchId={search_id}"
    logger.info(f"访问页面拦截配置: {explore_url}")

    try:
        await session.page.goto(explore_url, wait_until="domcontentloaded", timeout=60000)
    except Exception as e:
        logger.warning(f"访问 explore 页面失败: {e}")

    try:
        await asyncio.wait_for(done.wait(), timeout=wait_seconds)
    except asyncio.TimeoutError:
        logger.warning(f"拦截 msearch 超时（{wait_seconds}s）")

    session.page.remove_listener("request", handle_request)

    if not msearch_requests:
        return False

    from utils.helpers import pick_replayable_msearch_body

    payload = pick_replayable_msearch_body(msearch_requests)
    if payload is None:
        logger.warning("⚠️  拦截到的全是 ai-analysis 请求，无结果查询；保存第一个原始 body 备查")
        payload = msearch_requests[0]
    _save_intercept_file(search_id, payload)
    pg_cache.set_intercept(search_id, payload)
    logger.info(f"✓ intercept 配置已写入 PostgreSQL (search_id={search_id})")
    return True


def _load_custom_query(search_id: str) -> dict | None:
    file_raw = _load_intercept_file(search_id)
    if file_raw:
        picked = _pick_msearch_body(file_raw)
        if picked:
            try:
                pg_cache.set_intercept(search_id, file_raw)
                logger.info(f"使用本地 intercept 文件并已同步到 PG (search_id={search_id})")
            except Exception as e:
                logger.warning(f"同步 intercept 到 PG 失败（仍用本地文件）: {e}")
            return picked

    raw = pg_cache.get_intercept(search_id)
    if not raw:
        return None
    return _pick_msearch_body(raw)


def _is_rate_limit_error(exc: BaseException) -> bool:
    text = str(exc)
    return "429" in text


class PageWriteError(RuntimeError):
    pass


async def _run_db(function, *args):
    operation = asyncio.create_task(asyncio.to_thread(function, *args))
    try:
        return await asyncio.shield(operation)
    except asyncio.CancelledError:
        await operation
        raise


async def execute_task(task: DownloadTask, config: dict) -> int:
    search_id = task.search_id
    intercept_wait = int(config.get("worker", {}).get("intercept_wait_seconds", 120))
    total_written = 0
    db_write_seconds = 0.0
    task_started = perf_counter()
    last_progress_at = None
    write_lock = asyncio.Lock()
    worker_cfg = config.get("worker", {})
    concurrency = resolve_day_concurrency(worker_cfg.get("day_concurrency", 4))

    async def publish_progress() -> None:
        nonlocal total_written, last_progress_at
        total_written = await _run_db(doc_repo.count_documents_for_task, task.id)
        await _run_db(task_repo.set_items_count, task.id, total_written)
        last_progress_at = perf_counter()

    async def on_page(items: list) -> int:
        nonlocal db_write_seconds
        async with write_lock:
            write_started = perf_counter()
            try:
                written = await _run_db(doc_repo.upsert_documents, task.id, items)
            except Exception as exc:
                raise PageWriteError(f"本页入库失败 task={task.id}: {exc}") from exc
            if last_progress_at is None or perf_counter() - last_progress_at >= 5:
                await publish_progress()
            write_seconds = perf_counter() - write_started
            db_write_seconds += write_seconds
            logger.info(
                f"METRIC task={task.id} db_page_seconds={write_seconds:.3f} "
                f"db_total_seconds={db_write_seconds:.3f}"
            )
            logger.info(f"任务 {task.id} 本页处理 {written} 条")
            return written

    browser_started = perf_counter()
    async with AsyncExitStack() as stack:
        if browser_mode():
            from scraper.desktop import DesktopSession
            session = await stack.enter_async_context(DesktopSession(search_id, worker=True))
            if (task.request_payload or {}).get("desktop_profile") != session.profile:
                raise RuntimeError("批量任务所属账户与本机会话不匹配。")
        else:
            session = await stack.enter_async_context(BrowserSession(config))
        logger.info(f"METRIC task={task.id} browser_start_seconds={perf_counter() - browser_started:.3f}")
        custom_query = session.template if browser_mode() else _load_custom_query(search_id)
        if not custom_query:
            logger.info("未找到 intercept 缓存，登录并拦截...")
            ok = await session.login()
            if not ok:
                raise RuntimeError("Meltwater 登录失败")
            if not await intercept_search_query(session, search_id, intercept_wait):
                raise RuntimeError(f"拦截 search_id={search_id} 失败")
            custom_query = _load_custom_query(search_id)
            if not custom_query:
                raise RuntimeError("拦截后仍无可用 msearch 骨架")

        api_client = await stack.enter_async_context(open_api_client(session, worker_cfg))
        api_client.verification_search_id = search_id
        token_started = perf_counter()
        if browser_mode():
            if not await api_client.ensure_token():
                raise RuntimeError("本机融文会话失效，请重新登录。")
        elif not api_client.load_recent_cached_token():
            logger.info("Cached token unavailable or expired; logging in")
            if not await session.login():
                raise RuntimeError("Meltwater 登录失败")
            if not await api_client.login_and_get_token():
                raise RuntimeError("获取 Meltwater API token 失败")
            api_client._save_token_to_file()

        logger.info(f"METRIC task={task.id} token_ready_seconds={perf_counter() - token_started:.3f}")
        from_date = to_naive_beijing(task.from_date)
        to_date = to_naive_beijing(task.to_date)

        page_limit = int(worker_cfg.get("page_limit", PAGE_LIMIT))
        fallback_limit = int(worker_cfg.get("page_limit_fallback", PAGE_LIMIT_FALLBACK))
        sort_by = str(worker_cfg.get("sort_by") or DEFAULT_SORT_BY)
        split_dense = worker_cfg.get("split_dense", False) is True and sort_by == "date"
        sources_raw = worker_cfg.get("sources") or DEFAULT_SOURCES
        if isinstance(sources_raw, str):
            configured = [s.strip() for s in sources_raw.split(",") if s.strip()]
        else:
            configured = [str(s).strip() for s in sources_raw if str(s).strip()]
        sources = resolve_sources(task.caller_id, task.request_payload, configured)
        source_label = "全平台" if sources is None else str(sources)

        date_ranges = split_date_range_by_day(from_date, to_date)
        standalone = task.caller_id == STANDALONE_CALLER_ID
        failed_days = []
        logger.info(
            f"任务 {task.id} 共 {len(date_ranges)} 个日期范围，拆窗={split_dense}，"
            f"每日上限 {DAILY_CAP} 条，limit={page_limit}，sort={sort_by}，"
            f"来源={source_label}，跨天并发={concurrency}"
        )

        async def collect_one(day_idx, day_start, day_end):
            logger.info(
                f"任务 {task.id} 第 {day_idx}/{len(date_ranges)} 天: "
                f"{day_start.strftime('%Y-%m-%d %H:%M')} ~ {day_end.strftime('%Y-%m-%d %H:%M')}"
            )
            day_written = 0

            async def write_page(items):
                nonlocal day_written
                day_written += await on_page(items)

            day_started = perf_counter()
            try:
                await collect_day(
                    api_client, day_start, day_end,
                    split_dense=split_dense,
                    require_complete=standalone,
                    scope_mode="auto" if standalone else "legacy",
                    search_id=search_id,
                    limit=page_limit,
                    custom_query=custom_query,
                    keywords=task.keyword_expression,
                    sources=sources,
                    sort_by=sort_by,
                    fallback_limit=fallback_limit,
                    on_page=write_page,
                )
            except Exception as exc:
                if _is_rate_limit_error(exc) or isinstance(exc, (PageWriteError, PermissionError)):
                    raise
                if standalone:
                    failed_days.append(day_start.date().isoformat())
                logger.exception(
                    f"任务 {task.id} 第 {day_idx} 天采集失败，继续后续日期: {exc}"
                )
            async with write_lock:
                await publish_progress()
            logger.info(
                f"任务 {task.id} 第 {day_idx} 天处理 {day_written} 条"
            )
            logger.info(
                f"METRIC task={task.id} day={day_idx} crawl_seconds={perf_counter() - day_started:.3f} "
                f"processed_items={day_written}"
            )

        await collect_days(date_ranges, collect_one, concurrency=concurrency)
        if failed_days:
            raise RuntimeError("以下日期采集不完整，请检查日志并补采 " + ", ".join(sorted(failed_days)))

    logger.info(
        f"METRIC task={task.id} total_seconds={perf_counter() - task_started:.3f} "
        f"db_total_seconds={db_write_seconds:.3f} items={total_written}"
    )
    if total_written == 0:
        logger.warning(f"任务 {task.id} 未获取到任何数据")
    else:
        logger.info(f"任务 {task.id} 采集结束，共 {total_written} 条")
    return total_written
