"""Read per-day API totals before any data export, checkpoint or queue submission."""
import asyncio
from hashlib import sha256
import json
from typing import NamedTuple
from datetime import datetime

from utils.helpers import DAILY_CAP, split_date_range_by_day


class PreflightError(RuntimeError):
    exit_code = 4


class DailyLimitExceeded(PreflightError):
    exit_code = 3

    def __init__(self, report_id, excess):
        self.report_id = report_id
        super().__init__(f"每日命中量超限，已暂停。按当前上限预计少采 {excess} 条。"
                         f"等待用户决定，预检编号 {report_id}")


class Event(NamedTuple):
    name: str
    start: datetime
    end: datetime
    query: dict


def add_options(parser):
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--preflight-only", action="store_true", help="仅查询每日命中量，不下载或提交")
    group.add_argument("--accept-daily-cap", metavar="预检编号",
                       help="用户同意按每日上限采集后，传入上次超限预检编号，重查范围及超限情况")


def read_total(data):
    if not isinstance(data, dict) or data.get("_msearch_error") or data.get("error"):
        return None
    response = data.get("response")
    if not isinstance(response, dict) or response.get("error"):
        return None
    total = response.get("total")
    if isinstance(total, dict):
        if total.get("relation") != "eq":
            return None
        total = total.get("value")
    if isinstance(total, str) and total.isascii() and total.isdecimal():
        total = int(total)
    if type(total) is not int or total < 0:
        return None
    if total == 0 and response.get("hits"):
        return None
    return total


async def check_daily_totals(client, events, *, accepted=None):
    # No document bodies in the summary or decision ID. Only an identical set of
    # queries and over-limit counts can reuse a user's decision.
    identity = sha256(json.dumps([DAILY_CAP, client.ACCOUNT_ID]).encode())
    days = excess = over = aggregate = 0
    for index, event in enumerate(events, 1):
        query = event.query
        for start, end in split_date_range_by_day(event.start, event.end):
            day = start.date().isoformat()
            try:
                prepared = client._materialize_day_query(from_date=start, to_date=end, limit=1, **query)
                _, data = await asyncio.wait_for(client.msearch(
                    search_id=query["search_id"], from_date=start, to_date=end,
                    start=0, limit=1, sort_by=query["sort_by"], prepared_query=prepared, quiet=True,
                ), timeout=client.MSEARCH_TIMEOUT)
                total = read_total(data)
            except PermissionError as exc:
                code = "QUOTA_EXCEEDED" if str(exc).startswith("[QUOTA_EXCEEDED]") else "ACCESS_DENIED"
                raise PreflightError(f"[{code}] 事件 {index} {event.name} {day} 已暂停，请核对权限和额度。") from exc
            except Exception as exc:
                raise PreflightError(f"预检失败，已暂停。事件 {index} {event.name} {day}，"
                                     f"请检查查询模板或服务状态（{type(exc).__name__}）") from exc
            if total is None:
                raise PreflightError(f"事件 {index} {event.name} {day} 未返回可靠的 total，已暂停")
            gap = max(0, total - DAILY_CAP)
            days += 1
            aggregate += total
            excess += gap
            over += int(gap > 0)
            identity.update(json.dumps(
                [index, event.name, query["search_id"], prepared, gap],
                sort_keys=True, ensure_ascii=False, separators=(",", ":"),
            ).encode("utf-8"))
            print("DAILY_TOTAL=" + json.dumps({
                "event_index": index, "event": event.name, "date": day,
                "total": total, "cap": DAILY_CAP, "excess": gap,
                "status": "超限" if gap else "触顶" if total == DAILY_CAP else "正常",
            }, ensure_ascii=False), flush=True)
    if not days:
        raise PreflightError("未找到可预检的时间范围")
    report_id = identity.hexdigest()[:20]
    print(f"预检完成，共 {days} 个事件日，命中合计 {aggregate} 条，超限 {over} 个事件日，"
          f"预计最多采集 {aggregate - excess} 条（去重前）", flush=True)
    if over and accepted != report_id:
        raise DailyLimitExceeded(report_id, excess)
