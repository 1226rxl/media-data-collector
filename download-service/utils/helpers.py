"""通用辅助函数"""
import json
import sys
from pathlib import Path
from typing import Dict, List, Optional, Tuple
from datetime import datetime, timedelta, timezone

BEIJING_TZ = timezone(timedelta(hours=8))

# 唯一采集限制：每日（每个时间窗）最多条数，所有路径统一在 msearch_all 内钳制
DAILY_CAP = 10_000


def to_naive_beijing(dt: datetime) -> datetime:
    """转为北京时间墙钟并去掉 tzinfo。

    Meltwater msearch 把 naive datetime 当作北京时间再减 8 小时得到 UTC。
    regional 传入的是 aware UTC，若只 strip tzinfo，会被再减一次 8 小时。
    naive（CLI）则假定已经是北京时间。
    """
    if dt.tzinfo is None:
        return dt
    return dt.astimezone(BEIJING_TZ).replace(tzinfo=None)


# 添加项目根目录到Python路径
sys.path.insert(0, str(Path(__file__).parent))
from utils.paths import get_data_path, get_project_root


def load_intercepted_query() -> Dict:
    """加载拦截到的查询"""
    query_file = get_data_path("intercepted_msearch_request.json")
    with open(query_file, "r", encoding="utf-8") as f:
        real_query = json.load(f)
    
    # 使用第二个查询（带pagination的那个）
    if len(real_query["requests"]) > 1:
        return {"requests": [real_query["requests"][1]]}
    else:
        return real_query


def pick_replayable_msearch_body(captured_bodies: List[Dict]) -> Optional[Dict]:
    """从捕获的 msearch POST body 列表中挑选可回放的搜索请求，归一化为 {"requests": [chosen]}。

    explore 页面会同时发出多种 msearch 请求：
    - operation=None 的结果查询（带 pagination.limit）→ 唯一经过验证可回放取数的形态
    - operation="search" 的聚合/组件查询（无分页参数）
    - operation="ai-analysis" 的 AI 分析查询 → 回放时 0 hits（2026-09-25 实测）

    捕获端若盲目保存第一个 body，可能存进 ai-analysis 变体，导致正式查询 0 数据。

    优先级：operation=None > 非 ai-analysis > None（全为 ai-analysis 时）。
    """
    fallback = None
    for body in captured_bodies:
        if not isinstance(body, dict):
            continue
        for req in body.get("requests", []):
            if not isinstance(req, dict):
                continue
            op = req.get("operation")
            if op is None:
                return {"requests": [req]}
            if fallback is None and op != "ai-analysis":
                fallback = req
    if fallback is not None:
        return {"requests": [fallback]}
    return None


def parse_date(date_str: str) -> datetime:
    """解析日期字符串，支持多种格式"""
    formats = [
        "%Y-%m-%d",           # 2026-04-19
        "%Y-%m-%d %H:%M",     # 2026-04-19 12:00
        "%Y-%m-%d %H:%M:%S",  # 2026-04-19 12:00:00
        "%Y/%m/%d",           # 2026/04/19
        "%Y/%m/%d %H:%M",     # 2026/04/19 12:00
    ]
    
    for fmt in formats:
        try:
            return datetime.strptime(date_str, fmt)
        except ValueError:
            continue
    
    raise ValueError(f"无法解析日期: {date_str}，支持的格式: YYYY-MM-DD, YYYY-MM-DD HH:MM, YYYY/MM/DD 等")


def split_date_range_by_day(from_date: datetime, to_date: datetime) -> List[Tuple[datetime, datetime]]:
    """
    将日期范围按天分割
    
    Args:
        from_date: 开始日期
        to_date: 结束日期
        
    Returns:
        List[Tuple[datetime, datetime]]: 日期范围列表，每个元素是(开始时间, 结束时间)
    """
    from_date = to_naive_beijing(from_date)
    to_date = to_naive_beijing(to_date)
    if to_date < from_date:
        raise ValueError("结束时间早于开始时间")
    date_ranges = []

    if from_date.date() == to_date.date():
        return [(from_date, to_date)]
    
    # 按天分割
    current_date = from_date
    while current_date <= to_date:
        # 计算当天的结束时间（23:59:59）
        day_end = current_date.replace(hour=23, minute=59, second=59, microsecond=0)
        
        # 如果day_end超过了to_date，使用to_date
        if day_end > to_date:
            day_end = to_date
    
        date_ranges.append((current_date, day_end))
        
        # 移动到下一天的00:00:00
        current_date = (current_date + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    
    return date_ranges


def split_date_range_by_minutes(
    from_date: datetime, to_date: datetime, minutes: int = 60
) -> List[Tuple[datetime, datetime]]:
    """按时钟对齐的分钟窗切分，避免整天一条查询导致 msearch 深分页。

    minutes=60 时：08:30→08:59:59，09:00→09:59:59。
    minutes=15 时：对齐 :00/:15/:30/:45。
    """
    if to_date <= from_date:
        return []
    minutes = max(1, int(minutes))
    step = timedelta(minutes=minutes)
    ranges: List[Tuple[datetime, datetime]] = []
    current = from_date

    while current < to_date:
        if minutes >= 60 and minutes % 60 == 0:
            hours = minutes // 60
            aligned = current.replace(minute=0, second=0, microsecond=0)
            nxt = aligned + timedelta(hours=hours)
        else:
            slot = (current.minute // minutes) * minutes
            aligned = current.replace(minute=slot, second=0, microsecond=0)
            nxt = aligned + step

        if nxt > to_date:
            ranges.append((current, to_date))
            break
        chunk_end = nxt - timedelta(seconds=1)
        if chunk_end < current:
            ranges.append((current, to_date))
            break
        ranges.append((current, chunk_end))
        current = nxt

    return ranges
