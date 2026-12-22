"""统一采集限制（每日 DAILY_CAP=10000）的单元测试。

全系统唯一的下载限制：msearch_all 内部钳制到 DAILY_CAP；
总量限制（max_items）已从所有路径（CLI/REST/worker/batch）移除。
"""
import inspect

from scraper.api_client import resolve_window_cap
from utils.helpers import DAILY_CAP


# ── 钳制函数语义 ──


def test_none_maps_to_daily_cap():
    assert resolve_window_cap(None) == DAILY_CAP == 10_000


def test_zero_and_negative_map_to_daily_cap():
    assert resolve_window_cap(0) == DAILY_CAP
    assert resolve_window_cap(-1) == DAILY_CAP
    assert resolve_window_cap(-100) == DAILY_CAP


def test_small_values_pass_through():
    assert resolve_window_cap(500) == 500
    assert resolve_window_cap(1) == 1


def test_values_above_cap_are_truncated():
    assert resolve_window_cap(10_001) == DAILY_CAP
    assert resolve_window_cap(60_000) == DAILY_CAP


def test_cap_boundary_is_inclusive():
    assert resolve_window_cap(10_000) == DAILY_CAP


def test_invalid_values_fall_back_to_cap():
    assert resolve_window_cap("abc") == DAILY_CAP
    assert resolve_window_cap(object()) == DAILY_CAP


# ── 常量唯一来源与 re-export 一致性 ──


def test_app_constants_reexport_matches():
    from app.constants import DAILY_CAP as APP_DAILY_CAP

    assert APP_DAILY_CAP == DAILY_CAP


# ── 各路径已无总量限制参数 ──


def test_cli_download_data_has_no_max_items():
    from download_only import download_data

    assert "max_items" not in inspect.signature(download_data).parameters


def test_rest_request_model_has_no_max_items():
    from api import DownloadRequest

    assert "max_items" not in DownloadRequest.model_fields


def test_batch_event_job_has_no_max_items():
    from batch.jobs import EventJob

    assert "max_items" not in {f for f in EventJob.__dataclass_fields__}


# ── msearch_all 运行时冒烟（FakePage，无需真实浏览器/登录） ──


def test_msearch_all_runs_with_default_cap():
    """max_items 缺省（None）时 msearch_all 正常走完钳制→物化→取数流程。"""
    import asyncio
    from datetime import datetime

    from tests.conftest import FakePage
    from scraper.api_client import MeltwaterAPIClient

    fake_result = {
        "ok": True,
        "status": 200,
        "hitCount": 2,
        "slimHits": [
            {"id": "a", "gyda": {"title": "标题甲", "body": "正文", "date": "2026-09-23"}},
            {"id": "b", "gyda": {"title": "标题乙", "body": "正文", "date": "2026-09-23"}},
        ],
        "total": 2,
        "nextPagination": None,
    }
    client = MeltwaterAPIClient(page=FakePage(evaluate_result=fake_result))  # type: ignore[arg-type]
    client.access_token = "fake-token"

    items = asyncio.run(
        client.msearch_all(
            search_id="1",
            from_date=datetime(2026, 9, 23),
            to_date=datetime(2026, 9, 23, 23, 59),
            limit=100,
        )
    )
    assert len(items) == 2
    assert items[0]["title"] == "标题甲"
