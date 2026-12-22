"""请求校验"""
from datetime import datetime, timedelta, timezone

from app.constants import MAX_RANGE_DAYS

BEIJING_TZ = timezone(timedelta(hours=8))


def _beijing_date(dt: datetime):
    """按北京日历日取 date，避免 UTC date() 把一天算成两天。"""
    if dt.tzinfo is None:
        return dt.date()
    return dt.astimezone(BEIJING_TZ).date()


def inclusive_calendar_days(from_date: datetime, to_date: datetime) -> int:
    return (_beijing_date(to_date) - _beijing_date(from_date)).days + 1


def validate_date_range(from_date: datetime, to_date: datetime) -> None:
    if from_date > to_date:
        raise ValueError("开始时间不能晚于结束时间")
    days = inclusive_calendar_days(from_date, to_date)
    if days > MAX_RANGE_DAYS:
        raise ValueError(f"单次采集时间跨度不能超过 {MAX_RANGE_DAYS} 天")
