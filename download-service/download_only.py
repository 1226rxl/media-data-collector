#!/usr/bin/env python3
"""
仅下载数据脚本 - 不进行AI分析

使用方法：
    python download_only.py
    python download_only.py --search-id YOUR_SEARCH_ID
    python download_only.py --from "2026-04-18" --to "2026-04-19"
    python download_only.py --format json  # 或 excel, both
    python download_only.py --search-id YOUR_SEARCH_ID --auto-intercept  # 自动拦截新的search_id
"""

import asyncio
import os
import sys
import argparse
import re
from urllib.parse import parse_qs, urlsplit
import json
from contextlib import AsyncExitStack
from hashlib import sha256
from pathlib import Path
from datetime import datetime, timedelta, timezone
from dotenv import load_dotenv
from loguru import logger

# 添加项目根目录到Python路径（必须在其他本地导入之前）
_PROJECT_ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(_PROJECT_ROOT))

from utils.paths import get_project_root

# 从项目根目录加载 .env
load_dotenv(get_project_root() / ".env")

from app.constants import DEFAULT_SORT_BY
from scraper.browser import BrowserSession
from scraper.session_store import browser_mode
from scraper.preflight import Event, PreflightError, add_options, check_daily_totals
from scraper.collection import collect_day, collect_days, open_checkpoint, resolve_day_concurrency
from scraper.runtime import open_api_client
from storage.writer import save, save_excel
from main import load_config
from utils.helpers import parse_date, split_date_range_by_day, pick_replayable_msearch_body, DAILY_CAP
from utils.paths import get_data_path, output_root, run_directory


async def intercept_search_query(session: BrowserSession, search_id: str) -> bool:
    """
    拦截指定search_id的查询配置
    
    Args:
        session: 浏览器会话
        search_id: 搜索ID
        
    Returns:
        bool: 是否成功拦截
    """
    logger.info(f"正在拦截 search_id={search_id} 的查询配置...")
    
    msearch_requests = []
    
    async def handle_request(request):
        if 'msearch' in request.url and request.method == "POST":
            logger.info(f"✓ 拦截到 msearch 请求")
            if request.post_data:
                try:
                    data = json.loads(request.post_data)
                    msearch_requests.append(data)
                except:
                    pass
    
    session.page.on("request", handle_request)
    
    # 访问explore页面触发API请求
    explore_url = f"https://app.meltwater.com/a/explore/results?searchId={search_id}"
    logger.info(f"访问页面: {explore_url}")
    
    try:
        await session.page.goto(explore_url, wait_until="domcontentloaded", timeout=30000)
    except Exception as e:
        logger.warning(f"访问页面失败: {e}")

    # 等待足够时间让 SPA 完成渲染并发起 msearch 请求
    await asyncio.sleep(300)

    # 移除监听器
    session.page.remove_listener("request", handle_request)
    
    if msearch_requests:
        # 挑选可回放的搜索请求（operation=None 的结果查询），归一化保存
        body = pick_replayable_msearch_body(msearch_requests)
        if body is None:
            logger.warning(
                "⚠️  拦截到的全是 ai-analysis 请求，无结果查询；保存第一个原始 body 备查"
            )
            body = msearch_requests[0]
        # 保存到专用文件
        output_file = get_data_path(f"intercepted_msearch_{search_id}.json")
        with open(output_file, "w", encoding="utf-8") as f:
            json.dump(body, f, indent=2, ensure_ascii=False)
        logger.info(f"✓ 查询配置已保存: {output_file}")
        return True
    else:
        logger.warning(f"⚠️  未能拦截到 search_id={search_id} 的查询配置")
        return False


def parse_search_id(value: str) -> str:
    value = value.strip()
    if re.fullmatch(r"[0-9]+", value):
        return value
    url = urlsplit(value)
    ids = parse_qs(url.query, keep_blank_values=True).get("searchId", [])
    if (url.scheme == "https" and url.hostname == "app.meltwater.com"
            and url.path.rstrip("/") == "/a/explore/results" and len(ids) == 1
            and re.fullmatch(r"[0-9]+", ids[0])):
        return ids[0]
    raise argparse.ArgumentTypeError("请提供数字 Search ID 或包含唯一 searchId 的融文 Explore 链接")


def parse_languages(value: str) -> list[str]:
    aliases = {"中文(简体)": "zh-Hans", "简体中文": "zh-Hans", "zh-hans": "zh-Hans",
               "中文(繁体)": "zh-Hant", "繁体中文": "zh-Hant", "zh-hant": "zh-Hant",
               "英语": "en", "英文": "en", "english": "en"}
    codes = []
    value = re.sub(r"(?<=[）)])(?=中文|英语|英文)", ",", value)
    for part in re.split(r"[,，、\s]+", value.strip()):
        key = part.lower().replace("（", "(").replace("）", ")")
        code = aliases.get(key, key)
        if not re.fullmatch(r"[a-z]{2,3}(?:-[A-Z][a-z]{3})?", code):
            raise ValueError(f"无法识别语言 {part!r}，请用融文语言代码，例如 zh-Hans,zh-Hant,en")
        if code not in codes:
            codes.append(code)
    return sorted(codes)


async def open_search(stack, config, client_settings, search_id, auto_intercept=False):
    if browser_mode():
        from scraper.desktop import DesktopSession
        session = await stack.enter_async_context(DesktopSession(search_id))
        client = await stack.enter_async_context(open_api_client(session, client_settings))
        client.verification_search_id = session.search_id
        if not await client.ensure_token():
            raise RuntimeError("融文认证未完成。请检查登录状态和搜索权限。")
        return client, session.template

    session = await stack.enter_async_context(BrowserSession(config))
    # 仅在缺文件或显式 --auto-intercept 时重拦；每次重拦会拖很久，易把短时 API token 拖过期
    query_file = get_data_path(f"intercepted_msearch_{search_id}.json")
    need_intercept = bool(auto_intercept) or (not query_file.exists())

    logger.info("正在登录 Meltwater...")
    ok = await session.login()
    if not ok:
        logger.error("❌ 登录失败")
        sys.exit(1)
    logger.info("✓ 登录成功")
    logger.info("")

    if need_intercept:
        if not query_file.exists():
            logger.info(f"⚠️  未找到 search_id={search_id} 的查询配置文件")
            logger.info("   将自动拦截查询配置...")
        else:
            logger.info("按 --auto-intercept 强制重新拦截查询配置...")
        intercept_ok = await intercept_search_query(session, search_id)
        if not intercept_ok:
            logger.error("❌ 拦截查询配置失败")
            logger.error("请确认保存搜索可用且当前账号有权访问，再用 --auto-intercept 重试")
            sys.exit(1)
        logger.info("")
    else:
        logger.info(f"✓ 复用查询配置: intercepted_msearch_{search_id}.json")
        logger.info("")

    # 创建API客户端
    api_client = await stack.enter_async_context(open_api_client(session, client_settings))
    api_client.verification_search_id = search_id

    # 确保有有效的token（会自动检查缓存，只在需要时才登录）
    token_ok = await api_client.ensure_token()
    if not token_ok:
        logger.error("❌ 获取token失败")
        sys.exit(1)

    logger.info("")

    # 加载拦截的查询配置
    query_file = get_data_path(f"intercepted_msearch_{search_id}.json")
    custom_query = None

    if query_file.exists():
        logger.info(f"正在加载查询配置: intercepted_msearch_{search_id}.json")
        try:
            with open(query_file, "r", encoding="utf-8") as f:
                real_query = json.load(f)

            # 挑选可回放的结果查询（operation=None），兼容旧的多请求文件
            picked = pick_replayable_msearch_body([real_query])
            if picked is not None:
                custom_query = picked
                logger.info("✓ 查询配置加载成功")
            else:
                logger.warning("⚠️  查询配置中无可回放的结果查询（全是 ai-analysis），将使用 savedSearch 方式")
        except Exception as e:
            logger.warning(f"⚠️  加载查询配置失败: {e}")
            logger.warning("   将使用 savedSearch 方式")
    else:
        logger.warning(f"⚠️  查询配置文件不存在，将使用 savedSearch 方式")

    logger.info("")

    return api_client, custom_query


async def download_data(
    search_id: str = None,
    from_date: datetime = None,
    to_date: datetime = None,
    output_format: str = "both",
    auto_intercept: bool = False,
    keywords: str = None,
    mw_operators: str = None,
    sources: str = None,
    countries: str = None,
    sort_by: str = DEFAULT_SORT_BY,
    page_size: int = None,
    resume: bool = False,
    split_dense: bool = False,
    day_concurrency: int = None,
    out: str = None,
    languages: str = None,
    preserve_search: bool = False,
    preflight_only: bool = False,
    accept_daily_cap: str = None,
):
    """
    仅下载数据，不进行AI分析

    采集上限：每日（每个时间窗）10000 条（DAILY_CAP），无总量限制，
    由 msearch_all 内部统一钳制。

    Args:
        search_id: 搜索ID（可选，默认从config.yaml读取）
        from_date: 开始日期（可选，默认为今日00:00）
        to_date: 结束日期（可选，默认为今日23:59）
        output_format: 输出格式 (json, excel, both)
        auto_intercept: 是否自动拦截查询配置
        keywords: 宽松模式关键词（与 mw_operators 互斥）
        mw_operators: 融文UI语法严格模式表达式（与 keywords 互斥）
    """
    if preserve_search:
        if not search_id or any((keywords, mw_operators, sources, countries, languages)):
            raise ValueError("--preserve-search 需要指定 Search ID，且不能同时传入检索词、平台、国家或语言")
    for expression in (keywords, mw_operators):
        if expression is not None and not expression.strip():
            raise ValueError("检索词为空，不能退回链接中的旧检索式")
    language_list = parse_languages(languages) if languages is not None else None
    config = load_config()
    destination = output_root(out)
    worker_cfg = config.get("worker", {})
    concurrency = resolve_day_concurrency(
        day_concurrency if day_concurrency is not None else worker_cfg.get("day_concurrency", 4)
    )
    client_settings = dict(worker_cfg, day_concurrency=concurrency)
    page_size = page_size if page_size is not None else int(worker_cfg.get("page_limit", 250))
    
    logger.remove()
    logger.add(sys.stderr, level="INFO", format="{time:HH:mm:ss} | {message}")
    
    # 如果没有指定search_id，从配置文件读取
    if not browser_mode() and search_id is None:
        search_id = config.get("scraper", {}).get("search_id")
    if not browser_mode() and not search_id:
        raise ValueError("请配置 MELTWATER_SEARCH_ID，或提供 --search-id")
    if not browser_mode() and not os.environ.get("MELTWATER_ACCOUNT_ID", "").strip():
        raise ValueError("请在 .env 配置 MELTWATER_ACCOUNT_ID")
    if not browser_mode() and "auth" in config and not all(config["auth"].get(k) for k in ("username", "password")):
        raise ValueError("请在服务 .env 中设置 MELTWATER_USERNAME 和 MELTWATER_PASSWORD")
    
    # 设置默认日期范围：今日 00:00 到 23:59（北京时间）
    today = datetime.now(timezone(timedelta(hours=8))).replace(tzinfo=None)
    if from_date is None:
        from_date = today.replace(hour=0, minute=0, second=0, microsecond=0)
    if to_date is None:
        to_date = today.replace(hour=23, minute=59, second=59, microsecond=0)
    if from_date > to_date:
        raise ValueError("开始日期晚于结束日期")
    
    logger.info(f"下载参数:")
    logger.info(f"  Search ID: {search_id or '本机最近搜索或窗口中选择'}")
    logger.info(f"  时间范围: {from_date.strftime('%Y-%m-%d %H:%M')} 到 {to_date.strftime('%Y-%m-%d %H:%M')} (北京时间)")
    logger.info(f"  输出格式: {output_format}")
    logger.info(f"  自动拦截: {'是' if auto_intercept else '否'}")
    if mw_operators:
        logger.info(f"  关键词[mw-operators严格模式]: {mw_operators}")
    else:
        logger.info(f"  关键词: {keywords if keywords else '（使用搜索预设）'}")
    logger.info(f"  每日上限: {DAILY_CAP} 条（唯一采集限制）")
    if preserve_search:
        logger.info("  保留保存搜索的检索词和筛选条件")
    else:
        logger.info(f"  平台来源: {sources if sources else '全部'}")
        logger.info(f"  国家过滤: {countries if countries else '全部'}")
    if language_list:
        logger.info(f"  语言过滤: {', '.join(language_list)}")
    logger.info(f"  排序方式: {sort_by}")
    logger.info("")

    # 解析平台来源列表
    source_list = [s.strip() for s in sources.split(",")] if sources else None
    if source_list == ["新闻"]:
        source_list = ["news"]

    # 解析国家列表
    country_list = [c.strip() for c in countries.split(",")] if countries else None

    # 启动浏览器会话
    async with AsyncExitStack() as stack:
        api_client, custom_query = await open_search(stack, config, client_settings, search_id, auto_intercept)
        if browser_mode():
            search_id = api_client.verification_search_id
        query = dict(search_id=search_id, custom_query=custom_query, keywords=keywords,
                     mw_operators=mw_operators, sources=source_list, countries=country_list,
                     sort_by=sort_by, languages=language_list,
                     scope_mode="saved" if preserve_search else "auto")
        await check_daily_totals(api_client, [Event(str(search_id), from_date, to_date, query)],
                                 accepted=accept_daily_cap)
        if preflight_only:
            return

        checkpoint = None
        if resume:
            identity = json.dumps(
                [3 if (keywords or mw_operators or country_list or source_list) else 2,
                 str(destination), os.environ.get("MELTWATER_ACCOUNT_ID"),
                 config.get("auth", {}).get("username"), search_id,
                 from_date.isoformat(), to_date.isoformat(), keywords, mw_operators,
                 source_list, country_list, sort_by, split_dense, custom_query,
                 *([{"languages": language_list}] if language_list else []),
                 *(["saved-filters-v1"] if preserve_search else
                   ["explicit-query-v1"] if keywords or mw_operators else
                   ["title-news-v1"] if source_list and [s.lower() for s in source_list] == ["news"] else [])],
                sort_keys=True, ensure_ascii=False,
            )
            key = sha256(identity.encode("utf-8")).hexdigest()
            checkpoint = stack.enter_context(open_checkpoint(get_data_path(f"resume_{key}.sqlite")))

        date_ranges = split_date_range_by_day(from_date, to_date)
        async def collect_one(idx, day_start, day_end):
            logger.info(f"第 {idx}/{len(date_ranges)} 批: {day_start} 到 {day_end} (北京时间)")
            return await collect_day(
                api_client, day_start, day_end,
                checkpoint=checkpoint, split_dense=split_dense, require_complete=True,
                limit=page_size, **query,
                fallback_limit=int(worker_cfg.get("page_limit_fallback", 100)),
            )

        daily_items = await collect_days(date_ranges, collect_one, concurrency=concurrency)
        all_items = [item for items in daily_items for item in items]

        if checkpoint:
            all_items = checkpoint.items()

        if not all_items:
            logger.warning("⚠️  未获取到任何数据")
            if checkpoint:
                checkpoint.clear()
            return
        
        # 保存数据
        output_files = []
        folder = run_directory(destination, datetime.now().strftime("%Y%m%d-%H%M%S-direct"))
        output = dict(config.get("output", {}), dir=str(folder), format="json")
        output["filename"] = Path(output.get("filename") or "meltwater_feed").name
        config = dict(config, output=output)
        logger.info(f"OUTPUT={folder}")
        
        if output_format in ["json", "both"]:
            logger.info("正在保存 JSON 文件...")
            json_path = save(all_items, config)
            output_files.append(json_path)
            logger.info(f"✓ JSON 文件已保存: {json_path}")
        
        if output_format in ["excel", "both"]:
            logger.info("正在保存 Excel 文件...")
            excel_path = save_excel(all_items, output_dir=config["output"]["dir"])
            output_files.append(excel_path)
            logger.info(f"✓ Excel 文件已保存: {excel_path}")
        
        logger.info("")
        logger.info("=" * 70)
        if checkpoint:
            checkpoint.clear()
        logger.info("✅ 数据下载完成！")
        logger.info("=" * 70)
        logger.info(f"共下载 {len(all_items)} 条数据")
        for path in output_files:
            logger.info(f"  - {path}")


def main():
    # 解析命令行参数
    parser = argparse.ArgumentParser(
        description="舆情数据下载工具（仅下载，不分析）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
示例:
  # 使用默认参数（今日00:00到23:59）
  python download_only.py
  
  # 指定search_id
  python download_only.py --search-id YOUR_SEARCH_ID
  
  # 指定时间范围
  python download_only.py --from "2026-04-25" --to "2026-04-26"
  
  # 指定输出格式
  python download_only.py --format excel
  
  # 融文UI语法严格模式（仅大写 AND/OR/NOT 是运算符，小写视为普通词）
  python download_only.py --mw-operators 'Xi AND Trump' --from "2026-09-23" --to "2026-09-23"
  
  # 自动拦截新的search_id（如果查询文件不存在）
  python download_only.py --search-id YOUR_SEARCH_ID
  
  # 强制重新拦截查询配置
  python download_only.py --search-id YOUR_SEARCH_ID --auto-intercept
  
  # 完整参数
  python download_only.py --search-id YOUR_SEARCH_ID --from "2026-04-25 00:00" --to "2026-04-26 23:59" --format both
        """
    )
    
    parser.add_argument(
        "--search-id",
        type=parse_search_id,
        help="数字 Search ID 或融文 Explore 链接，浏览器模式默认尝试最近一次已验证的搜索"
    )
    
    parser.add_argument(
        "--from",
        dest="from_date",
        type=str,
        help="开始日期，格式: YYYY-MM-DD 或 YYYY-MM-DD HH:MM（默认：今日00:00）"
    )
    
    parser.add_argument(
        "--to",
        dest="to_date",
        type=str,
        help="结束日期，单写日期包含当天至 23:59:59，显式 HH:MM 或 HH:MM:SS 按原时间截止"
    )
    
    parser.add_argument(
        "--format",
        type=str,
        choices=["json", "excel", "both"],
        default="both",
        help="输出格式：json, excel, 或 both（默认：both）"
    )
    
    parser.add_argument(
        "--auto-intercept",
        action="store_true",
        help="自动拦截查询配置（如果查询文件不存在，会自动拦截）"
    )

    parser.add_argument("--preserve-search", action="store_true",
                        help="明确复现保存搜索的检索词和筛选，仅调整采集时间、排序与分页")
    kw_group = parser.add_mutually_exclusive_group()
    kw_group.add_argument(
        "--keywords",
        type=str,
        help="宽松模式关键词表达式：运算符大小写不敏感（and=AND），逗号等同OR。示例: --keywords 'AI OR 人工智能'"
    )

    kw_group.add_argument(
        "--mw-operators",
        dest="mw_operators",
        type=str,
        help="融文UI语法严格模式表达式：仅大写 AND/OR/NOT 是运算符，小写视为普通词，逗号按空白忽略。与 --keywords 互斥。示例: --mw-operators 'Xi AND Trump NOT Pence'"
    )

    parser.add_argument(
        "--sources",
        type=str,
        default=None,
        help="指定平台来源，逗号分隔。如: --sources youtube,twitter,facebook,instagram,tiktok,reddit"
    )

    parser.add_argument("--languages", help="语言代码或名称，用逗号分隔，例如 zh-Hans,zh-Hant,en")

    parser.add_argument(
        "--countries",
        type=str,
        default=None,
        help="指定来源国家，逗号分隔的ISO国家代码。如: --countries cn,us,jp"
    )

    parser.add_argument(
        "--sort",
        type=str,
        default=DEFAULT_SORT_BY,
        choices=["reach", "date", "relevance", "engagement", "social_echo", "views", "sentiment"],
        help="按日排序，默认按相关性降序（%(default)s）"
    )

    parser.add_argument("--out", help="结果根目录，默认当前项目的 outputs/")
    parser.add_argument("--resume", action="store_true", help="保存分页进度，使用相同检索条件重新运行可续采")
    parser.add_argument("--split-dense", action="store_true", help="按时间排序时，对高命中且未超额的查询窗试用串行拆窗")
    parser.add_argument("--page-size", type=int, choices=[100, 125, 250, 400], default=None,
                        help="每页请求条数，默认读取配置；失败时回退到 100")
    parser.add_argument("--day-concurrency", type=int, choices=[1, 2, 3, 4], default=None,
                        help="跨天并发数，默认读取配置，最多 4 天")

    add_options(parser)
    args = parser.parse_args()
    
    # 打印欢迎信息
    print("=" * 70)
    print(" " * 20 + "舆情数据下载工具")
    print(" " * 22 + "(仅下载，不分析)")
    print("=" * 70)
    print()
    
    # 解析日期参数
    from_date = None
    to_date = None
    
    try:
        if args.from_date:
            from_date = parse_date(args.from_date)
        if args.to_date:
            to_date = parse_date(args.to_date)
            if " " not in args.to_date:
                to_date = to_date.replace(hour=23, minute=59, second=59)
    except ValueError as e:
        print()
        print(f"❌ 日期格式错误: {e}")
        return 1
    
    try:
        asyncio.run(download_data(
            search_id=args.search_id,
            from_date=from_date,
            to_date=to_date,
            output_format=args.format,
            auto_intercept=args.auto_intercept,
            keywords=args.keywords,
            mw_operators=args.mw_operators,
            sources=args.sources,
            countries=args.countries,
            languages=args.languages,
            preserve_search=args.preserve_search,
            preflight_only=args.preflight_only,
            accept_daily_cap=args.accept_daily_cap,
            sort_by=args.sort,
            page_size=args.page_size,
            resume=args.resume,
            split_dense=args.split_dense,
            day_concurrency=args.day_concurrency,
            out=args.out,
        ))
        return 0
    except PreflightError as exc:
        print(str(exc), file=sys.stderr)
        return exc.exit_code
    except KeyboardInterrupt:
        print()
        print("⚠️  用户中断执行")
        return 130
    except Exception as e:
        print()
        if browser_mode():
            print(f"[ERROR] {e if isinstance(e, (ValueError, RuntimeError)) else type(e).__name__}")
            return 1
        print(f"[ERROR] {e}")
        import traceback
        traceback.print_exc()
        return 1


if __name__ == "__main__":
    sys.exit(main())
