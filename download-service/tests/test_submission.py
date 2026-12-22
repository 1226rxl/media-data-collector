from datetime import datetime, timezone

from batch.submission import (
    allocate_submission_dir,
    event_rollup,
    render_note,
    submission_folder_name,
)


def test_submission_folder_uses_beijing_stamp():
    moment = datetime(2026, 9, 21, 7, 5, tzinfo=timezone.utc)
    assert submission_folder_name(moment, "经济领域重点事件") == "20260921-1505-经济领域重点事件"


def test_allocate_submission_dir_adds_suffix(tmp_path):
    first = allocate_submission_dir(tmp_path, "20260921-1505-事件")
    first.mkdir()
    second = allocate_submission_dir(tmp_path, "20260921-1505-事件")
    assert second.name == "20260921-1505-事件-2"


def test_note_records_zero_hit_without_xlsx():
    manifest = {"id": "20260921-1505-事件", "created_at": "2026-09-21 15:05"}
    rolled = event_rollup(
        [{"task_id": "t1", "start": "2024-03-06", "end": "2024-03-12", "status": "failed", "items": 0, "error": "未获取到任何数据"}],
        xlsx_exists=False,
    )
    text = render_note(
        manifest,
        [
            {
                "name": "事件甲",
                "filename": "事件甲.xlsx",
                "keyword": '("甲")',
                "start": "2024-03-06",
                "end": "2024-03-12",
                "status": rolled["status"],
                "items": rolled["items"],
                "xlsx": rolled["xlsx"],
                "detail": rolled["detail"],
            }
        ],
    )
    assert "未获取到数据" in text
    assert "未生成" in text
    assert "已写出" not in text


def test_rollup_waits_until_windows_finish():
    rolled = event_rollup(
        [{"task_id": "t1", "start": "2024-03-06", "end": "2024-03-12", "status": "running", "items": 20, "error": ""}],
        xlsx_exists=False,
    )
    assert rolled["status"] == "进行中"
    assert rolled["xlsx"] == "尚未写出"
    assert rolled["ready_ids"] == []


def test_rollup_in_progress_detail_includes_counts():
    from batch.submission import format_progress_line

    rolled = event_rollup(
        [
            {
                "task_id": "t1",
                "start": "2026-10-01T00:00:00+08:00",
                "end": "2026-10-11T23:59:00+08:00",
                "status": "running",
                "items": 33,
                "error": "",
                "day_count": 11,
                "started_at": None,
            }
        ],
        xlsx_exists=False,
    )
    assert "running" in rolled["detail"]
    assert "已入库33" in rolled["detail"]
    assert "11天" in rolled["detail"]
    line = format_progress_line(
        {
            "name": "海洋命运共同体",
            "status": rolled["status"],
            "items": rolled["items"],
            "xlsx": rolled["xlsx"],
            "detail": rolled["detail"],
        }
    )
    assert "已入库 33" in line
    assert "进行中" in line


def test_worker_log_hint_picks_day_line(tmp_path):
    from batch.submission import worker_log_hint

    log = tmp_path / "worker.log"
    log.write_text(
        "\n".join(
            [
                "2026-10-11 17:00:00.000 | INFO | x:y:1 - Browser started",
                "2026-10-11 17:01:00.000 | INFO | x:y:1 - 任务 abc 第 3/11 天: 2026-10-03 00:00 ~ 2026-10-03 23:59",
            ]
        ),
        encoding="utf-8",
    )
    hint = worker_log_hint(log)
    assert "第 3/11 天" in hint
