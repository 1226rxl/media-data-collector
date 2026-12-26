"""Bounded time windows and optional local CLI checkpoints."""

import asyncio
import json
import sqlite3
from contextlib import closing, contextmanager
from datetime import timedelta

from loguru import logger

from scraper.api_client import SplitSearchWindow
from utils.helpers import DAILY_CAP


def resolve_day_concurrency(value=4):
    return max(1, min(4, int(value)))


async def collect_days(date_ranges, collect, *, concurrency=4):
    results = [None] * len(date_ranges)
    pending = iter(enumerate(date_ranges))

    async def worker():
        for index, (start, end) in pending:
            results[index] = await collect(index + 1, start, end)

    workers = [
        asyncio.create_task(worker())
        for _ in range(min(resolve_day_concurrency(concurrency), len(date_ranges)))
    ]
    try:
        await asyncio.gather(*workers)
    finally:
        for task in workers:
            task.cancel()
        await asyncio.gather(*workers, return_exceptions=True)
    return results


class CollectionCheckpoint:
    def __init__(self, db):
        self.db = db
        db.executescript("""
            CREATE TABLE IF NOT EXISTS progress (
                window TEXT PRIMARY KEY, cursor INTEGER NOT NULL, count INTEGER NOT NULL,
                state TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS pages (
                sequence INTEGER PRIMARY KEY, payload TEXT NOT NULL, window_key TEXT NOT NULL DEFAULT ''
            );
        """)
        columns = {row[1] for row in db.execute("PRAGMA table_info(pages)")}
        if "window_key" not in columns:
            db.execute("ALTER TABLE pages ADD COLUMN window_key TEXT NOT NULL DEFAULT ''")
            db.commit()

    def progress(self, window):
        return self.db.execute(
            "SELECT cursor, count, state FROM progress WHERE window = ?", (window,)
        ).fetchone() or (0, 0, "pending")

    def save(self, window, cursor, count, state, items=()):
        with self.db:
            if items:
                self.db.execute(
                    "INSERT INTO pages(payload,window_key) VALUES (?,?)",
                    (json.dumps(items, ensure_ascii=False), window),
                )
            self.db.execute(
                "INSERT OR REPLACE INTO progress VALUES (?, ?, ?, ?)",
                (window, cursor, count, state),
            )

    def items(self):
        return [
            item for (payload,) in self.db.execute(
                "SELECT payload FROM pages ORDER BY substr(window_key,1,10),sequence"
            )
            for item in json.loads(payload)
        ]

    def clear(self):
        with self.db:
            self.db.execute("DELETE FROM pages")
            self.db.execute("DELETE FROM progress")
        self.db.execute("VACUUM")


@contextmanager
def open_checkpoint(path):
    # Holding a write lock in a separate database allows page commits while
    # preventing another process from using this checkpoint at the same time.
    with closing(sqlite3.connect(path.with_suffix(".lock.sqlite"), timeout=0)) as lock:
        try:
            lock.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as exc:
            if getattr(exc, "sqlite_errorcode", None) != sqlite3.SQLITE_BUSY:
                raise
            raise RuntimeError("相同检索条件的续采任务正在运行") from exc
        with closing(sqlite3.connect(path)) as db:
            yield CollectionCheckpoint(db)


async def collect_day(
    api, start, end, *, checkpoint=None, split_dense=False, on_page=None, require_complete=False, **query
):
    """Collect one original time window, sharing its cap across any child windows."""
    collected = []
    parent_key = f"{start.isoformat()}/{end.isoformat()}"
    midpoint = start + (end - start + timedelta(seconds=1)) / 2
    midpoint = midpoint.replace(microsecond=0)
    can_split = split_dense and query.get("sort_by") == "date" and end - start >= timedelta(hours=2)

    async def fetch(left, right, key, budget, split_above=None):
        cursor, count, state = checkpoint.progress(key) if checkpoint else (0, 0, "pending")
        if state == "done":
            return count

        def save_page(items, next_cursor, new_count, done):
            nonlocal cursor, count
            if checkpoint:
                checkpoint.save(key, next_cursor, new_count, "done" if done else "pending", items)
            elif on_page is None:
                collected.extend(items)
            cursor, count = next_cursor, new_count

        await api.msearch_all(
            **query, from_date=left, to_date=right, max_items=budget,
            resume_at=cursor, resume_count=count, on_page=on_page,
            on_checkpoint=save_page, require_complete=bool(require_complete or checkpoint or split_dense),
            split_above=split_above,
        )
        if checkpoint and checkpoint.progress(key)[2] != "done":
            checkpoint.save(key, cursor, count, "done")
        return count

    saved_split = checkpoint and checkpoint.progress(parent_key)[2] == "split"
    if not saved_split:
        try:
            await fetch(start, end, parent_key, DAILY_CAP, 5_000 if can_split else None)
            return collected
        except SplitSearchWindow:
            logger.info(f"{start} 至 {end} 命中较多，分两个时间窗串行采集")
            if checkpoint:
                checkpoint.save(parent_key, 0, 0, "split")
            await asyncio.sleep(0.5)

    # Newer half first preserves descending date order. The API includes the
    # entire end second, so the older half ends one second before the midpoint.
    used = await fetch(midpoint, end, f"{parent_key}/newer", DAILY_CAP)
    if used < DAILY_CAP:
        await asyncio.sleep(0.5)
        await fetch(start, midpoint - timedelta(seconds=1), f"{parent_key}/older", DAILY_CAP - used)
    return collected
