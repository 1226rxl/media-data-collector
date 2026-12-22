from datetime import date
from pathlib import Path

from openpyxl import Workbook

from app.crawl_scope import resolve_sources
from batch.jobs import load_events, parse_time_range, split_windows


def test_split_windows_over_30_days():
    windows = split_windows(date(2024, 1, 19), date(2024, 2, 28))
    assert len(windows) == 2
    assert windows[0].start == date(2024, 1, 19)
    assert windows[0].end == date(2024, 2, 17)
    assert windows[1].start == date(2024, 2, 18)
    assert windows[1].end == date(2024, 2, 28)
    assert (windows[0].end - windows[0].start).days + 1 == 30


def test_parse_time_range_zhi():
    start, end = parse_time_range("2024-07-21 至 2024-07-31")
    assert start == date(2024, 7, 21)
    assert end == date(2024, 7, 31)
    assert len(split_windows(start, end)) == 1


def test_load_events_reads_three_columns(tmp_path: Path):
    path = tmp_path / "教育领域重点事件.xlsx"
    wb = Workbook()
    ws = wb.active
    ws.append(["备注"])
    ws.append(["事件名称", "发生地域", "关键词表达式", "时间范围", "声量"])
    ws.append(["事件甲", "北京", '("甲")', "2024-01-01 至 2024-01-02", 3])
    ws.append(["事件甲", "上海", '("乙")', "2024-03-01 至 2024-05-15", 4])
    wb.save(path)

    jobs = load_events(path)
    assert len(jobs) == 2
    assert jobs[0].name == "事件甲"
    assert jobs[0].output_stem == "事件甲"
    assert jobs[0].keyword_expression == '("甲")'
    assert jobs[1].output_stem == "事件甲-2"
    assert len(split_windows(jobs[1].start, jobs[1].end)) == 3


def test_load_events_accepts_opinion_event_name(tmp_path: Path):
    path = tmp_path / "经济领域重点事件.xlsx"
    wb = Workbook()
    ws = wb.active
    ws.append(["舆情事件名称", "关键词表达式", "时间范围"])
    ws.append(["普华永道案", '("普华永道")', "2024-03-01 至 2024-03-02"])
    wb.save(path)

    jobs = load_events(path)
    assert len(jobs) == 1
    assert jobs[0].name == "普华永道案"


def test_load_events_ignores_deprecated_cap_column(tmp_path: Path):
    """「最多条数」列已废弃：存在时直接忽略，每日统一上限 DAILY_CAP。"""
    path = tmp_path / "补采.xlsx"
    wb = Workbook()
    ws = wb.active
    ws.append(["事件名称", "关键词表达式", "时间范围", "最多条数"])
    ws.append(["事件甲", '("甲")', "2024-03-06 至 2024-03-12", 10000])
    ws.append(["事件乙", '("乙")', "2024-06-20 至 2024-06-26", None])
    wb.save(path)

    jobs = load_events(path)
    assert len(jobs) == 2
    assert jobs[0].name == "事件甲"
    assert not hasattr(jobs[0], "max_items")


def test_resolve_sources_keeps_a11_whitelist():
    configured = ["twitter", "news"]
    assert resolve_sources("regional", None, configured) == configured
    assert resolve_sources("standalone", {"mode": "standalone"}, configured) is None
    assert resolve_sources("regional", {"all_platforms": True}, configured) is None
