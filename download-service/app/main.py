"""Download Service API v1"""
import asyncio
import os
from datetime import datetime
from io import BytesIO
from pathlib import Path
from typing import Optional
from urllib.parse import quote
from uuid import UUID

from dotenv import load_dotenv
from fastapi import Depends, FastAPI, HTTPException, Query
from fastapi.responses import FileResponse, Response
from openpyxl import Workbook
from loguru import logger
from pydantic import BaseModel, Field

from app.analysis_routes import build_analysis_params, parse_task_ids
from app.auth import verify_api_key
from app.constants import DEFAULT_CALLER_ID, DEFAULT_SEARCH_ID, STANDALONE_CALLER_ID, is_standalone_mode
from app.schemas import (
    AnalysisMetricResponse,
    AnalysisRefreshResponse,
    CreateTaskRequest,
    DocumentListResponse,
    DocumentResponse,
    DocumentStatsResponse,
    KeywordDocumentStatsItem,
    KeywordDocumentStatsListResponse,
    KeywordDocumentStatsRefreshResponse,
    MediaTypeCountResponse,
    TaskListResponse,
    TaskResponse,
    TaskStatsResponse,
    document_to_detail_response,
    document_to_list_item,
)
from db import analysis as analysis_repo
from db.key_objects import seated_download_plan, slim_key_objects_payload
from db import documents as doc_repo
from db import redis_client as redis_ctl
from db import stats as stats_repo
from db import tasks as task_repo
from db.models import TaskStatus

load_dotenv(Path(__file__).resolve().parents[1] / ".env")

_SERVICE_NAME = "download-api-standalone" if is_standalone_mode() else "download-api"

app = FastAPI(
    title="Download Service (Standalone)" if is_standalone_mode() else "Download Service",
    description="独立 Meltwater 融文下载服务 v1",
    version="1.0.0",
)


class ExportRequest(BaseModel):
    formats: list[str] = Field(default_factory=lambda: ["json", "xlsx"])
    input_name: Optional[str] = None


class A11ExportRequest(BaseModel):
    task_ids: list[UUID] = Field(..., min_length=1)
    task_name: str = ""
    scope_key: str = ""


@app.get("/")
async def root():
    return {
        "name": "Download Service",
        "mode": "standalone" if is_standalone_mode() else "default",
        "version": "1.0.0",
        "docs": "/docs",
    }


@app.post("/v1/tasks", response_model=TaskResponse, dependencies=[Depends(verify_api_key)])
async def create_task(body: CreateTaskRequest):
    try:
        caller_id = body.caller_id or DEFAULT_CALLER_ID
        if is_standalone_mode():
            # 独立 API 只接受 standalone，避免误写入独立库的 A11 语义任务
            if body.caller_id and body.caller_id != STANDALONE_CALLER_ID:
                raise HTTPException(status_code=400, detail="standalone 模式仅允许 caller_id=standalone")
            caller_id = STANDALONE_CALLER_ID

        # 幂等：同 caller + external_ref 已存在则直接返回
        existing, _ = task_repo.list_tasks(
            caller_id=caller_id,
            external_ref=body.external_ref,
            offset=0,
            limit=1,
        )
        if existing:
            return TaskResponse.model_validate(existing[0])

        payload = dict(body.request_payload or {})
        if is_standalone_mode() or caller_id == STANDALONE_CALLER_ID:
            payload.setdefault("mode", "standalone")

        task = task_repo.create_task(
            caller_id=caller_id,
            external_ref=body.external_ref,
            requested_by=body.requested_by,
            keyword_expression=body.keyword_expression,
            from_date=body.from_date,
            to_date=body.to_date,
            search_id=body.search_id or DEFAULT_SEARCH_ID,
            request_payload=payload or None,
        )
        logger.info(f"创建任务 {task.id} caller={task.caller_id} ref={task.external_ref}")
        return TaskResponse.model_validate(task)
    except HTTPException:
        raise
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e


@app.get("/v1/tasks", response_model=TaskListResponse, dependencies=[Depends(verify_api_key)])
async def list_tasks(
    status: Optional[TaskStatus] = Query(None),
    caller_id: Optional[str] = Query(None),
    requested_by: Optional[str] = Query(None),
    external_ref: Optional[str] = Query(None),
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
):
    offset = (page - 1) * limit
    rows, total = task_repo.list_tasks(
        status=status,
        caller_id=caller_id,
        requested_by=requested_by,
        external_ref=external_ref,
        offset=offset,
        limit=limit,
    )
    return TaskListResponse(total=total, items=[TaskResponse.model_validate(r) for r in rows])


@app.get("/v1/tasks/{task_id}", response_model=TaskResponse, dependencies=[Depends(verify_api_key)])
async def get_task(task_id: UUID):
    task = task_repo.get_task(task_id)
    if not task:
        raise HTTPException(status_code=404, detail="任务不存在")
    return TaskResponse.model_validate(task)


@app.delete("/v1/tasks/{task_id}", dependencies=[Depends(verify_api_key)])
async def cancel_task(task_id: UUID):
    if not task_repo.cancel_pending_task(task_id):
        raise HTTPException(status_code=400, detail="只能取消 pending 状态的任务")
    return {"message": "任务已取消", "id": str(task_id)}


@app.get(
    "/v1/tasks/{task_id}/documents",
    response_model=DocumentListResponse,
    dependencies=[Depends(verify_api_key)],
)
async def list_task_documents(
    task_id: UUID,
    page: int = Query(1, ge=1),
    limit: int = Query(50, ge=1, le=200),
):
    if not task_repo.get_task(task_id):
        raise HTTPException(status_code=404, detail="任务不存在")
    offset = (page - 1) * limit
    rows, total = doc_repo.list_documents_by_task(task_id, offset=offset, limit=limit)
    return DocumentListResponse(total=total, items=[document_to_list_item(r) for r in rows])


@app.get(
    "/v1/documents/by-tasks",
    response_model=DocumentListResponse,
    dependencies=[Depends(verify_api_key)],
)
async def list_documents_by_tasks(
    task_ids: str = Query(..., description="逗号分隔的多个 download 任务 ID"),
    page: int = Query(1, ge=1),
    limit: int = Query(50, ge=1, le=200),
    published_from: Optional[datetime] = Query(None),
    published_to: Optional[datetime] = Query(None),
    language: Optional[str] = Query(None),
    country: Optional[str] = Query(None),
    media_type: Optional[str] = Query(None),
    source: Optional[str] = Query(None),
    sort_by: str = Query("reach", pattern="^(reach|published_at|relevance)$"),
):
    """跨多次采集合并文献（经关联表并集，正文按 document_id 唯一）。"""
    parsed_ids: list[UUID] = []
    for part in task_ids.split(","):
        part = part.strip()
        if not part:
            continue
        try:
            parsed_ids.append(UUID(part))
        except ValueError as e:
            raise HTTPException(status_code=400, detail=f"无效 task_ids: {part}") from e
    if not parsed_ids:
        raise HTTPException(status_code=400, detail="task_ids 不能为空")

    offset = (page - 1) * limit
    rows, total = doc_repo.list_documents_by_tasks(
        parsed_ids,
        offset=offset,
        limit=limit,
        published_from=published_from,
        published_to=published_to,
        language=language,
        country=country,
        media_type=media_type,
        source=source,
        sort_by=sort_by,
    )
    return DocumentListResponse(total=total, items=[document_to_list_item(r) for r in rows])


@app.get(
    "/v1/documents/by-tasks/media-type-counts",
    response_model=MediaTypeCountResponse,
    dependencies=[Depends(verify_api_key)],
)
async def media_type_counts_by_tasks(
    task_ids: str = Query(..., description="逗号分隔的多个 download 任务 ID"),
):
    parsed_ids: list[UUID] = []
    for part in task_ids.split(","):
        part = part.strip()
        if not part:
            continue
        try:
            parsed_ids.append(UUID(part))
        except ValueError as e:
            raise HTTPException(status_code=400, detail=f"无效 task_ids: {part}") from e
    if not parsed_ids:
        raise HTTPException(status_code=400, detail="task_ids 不能为空")
    rows = doc_repo.count_documents_by_media_type(parsed_ids)
    return MediaTypeCountResponse(items=[{"media_type": mt, "count": n} for mt, n in rows])


@app.get("/v1/documents", response_model=DocumentListResponse, dependencies=[Depends(verify_api_key)])
async def list_documents(
    task_id: Optional[UUID] = Query(None),
    task_ids: Optional[str] = Query(
        None,
        description="逗号分隔的多个 download 任务 ID；与 task_id 合并后按关联表并集分页",
    ),
    published_from: Optional[datetime] = Query(None),
    published_to: Optional[datetime] = Query(None),
    page: int = Query(1, ge=1),
    limit: int = Query(50, ge=1, le=200),
):
    parsed_ids: list[UUID] = []
    if task_ids:
        for part in task_ids.split(","):
            part = part.strip()
            if not part:
                continue
            try:
                parsed_ids.append(UUID(part))
            except ValueError as e:
                raise HTTPException(status_code=400, detail=f"无效 task_ids: {part}") from e
    offset = (page - 1) * limit
    rows, total = doc_repo.list_documents(
        task_id=task_id,
        task_ids=parsed_ids or None,
        published_from=published_from,
        published_to=published_to,
        offset=offset,
        limit=limit,
    )
    return DocumentListResponse(total=total, items=[document_to_list_item(r) for r in rows])


@app.get("/v1/documents/{doc_id}", response_model=DocumentResponse, dependencies=[Depends(verify_api_key)])
async def get_document(doc_id: int):
    doc = doc_repo.get_document(doc_id)
    if not doc:
        raise HTTPException(status_code=404, detail="文档不存在")
    linked_task = doc_repo.get_any_task_id_for_document(doc.document_id)
    return document_to_detail_response(doc, linked_task)


@app.get("/v1/stats/tasks", response_model=TaskStatsResponse, dependencies=[Depends(verify_api_key)])
async def stats_tasks():
    data = task_repo.task_stats()
    return TaskStatsResponse(total=data["total"], by_status=data["by_status"])


@app.get("/v1/stats/documents", response_model=DocumentStatsResponse, dependencies=[Depends(verify_api_key)])
async def stats_documents():
    return DocumentStatsResponse(by_month=doc_repo.document_stats_by_month())


@app.get(
    "/v1/analysis/{metric}",
    response_model=AnalysisMetricResponse,
    dependencies=[Depends(verify_api_key)],
)
async def get_analysis_metric(
    metric: str,
    keyword_id: str = Query(..., min_length=1, max_length=128),
    task_ids: str = Query(..., description="逗号分隔的 download 任务 ID"),
    published_from: Optional[datetime] = Query(None),
    published_to: Optional[datetime] = Query(None),
    language: Optional[str] = Query(None),
    granularity: str = Query("day"),
    force_refresh: bool = Query(False),
    include: Optional[str] = Query(
        None,
        description="逗号分隔额外字段；platforms 默认不含 daily_by_source，传 daily_by_source 才返回",
    ),
):
    if metric not in analysis_repo.METRIC_COMPUTERS:
        raise HTTPException(status_code=404, detail=f"未知 metric: {metric}")
    parsed_ids = parse_task_ids(task_ids)
    params = build_analysis_params(
        published_from=published_from,
        published_to=published_to,
        language=language,
        granularity=granularity,
    )
    payload, computed_at, from_cache = analysis_repo.get_or_compute_metric(
        keyword_id,
        metric,
        parsed_ids,
        params,
        force_refresh=force_refresh,
    )
    if metric == "platforms":
        wanted = {p.strip() for p in (include or "").split(",") if p.strip()}
        payload = analysis_repo.slim_platforms_payload(
            payload,
            include_daily_by_source="daily_by_source" in wanted,
        )
    if metric == "key_objects":
        payload = slim_key_objects_payload(payload)
    return AnalysisMetricResponse(
        metric=metric,
        keyword_id=keyword_id,
        computed_at=computed_at,
        from_cache=from_cache,
        payload=payload,
    )


@app.get("/v1/analysis/key-objects/export", dependencies=[Depends(verify_api_key)])
async def export_key_objects(
    keyword_id: str = Query(..., min_length=1, max_length=128),
    task_ids: str = Query(..., description="逗号分隔的 download 任务 ID"),
    block: str = Query(..., description="posts | accounts | nodes"),
    top_n: int = Query(20, ge=1, le=100),
    published_from: Optional[datetime] = Query(None),
    published_to: Optional[datetime] = Query(None),
    language: Optional[str] = Query(None),
):
    if block not in {"posts", "accounts", "nodes"}:
        raise HTTPException(status_code=400, detail="block 必须是 posts、accounts 或 nodes")
    parsed_ids = parse_task_ids(task_ids)
    params = build_analysis_params(
        published_from=published_from,
        published_to=published_to,
        language=language,
        granularity="day",
    )
    payload, _, _ = analysis_repo.get_or_compute_metric(
        keyword_id, "key_objects", parsed_ids, params
    )
    plan = seated_download_plan(payload, block, top_n)
    fields = analysis_repo.load_document_export_fields(
        [row["document_id"] for row in plan if row.get("document_id")]
    )
    book = Workbook()
    sheet = book.active
    sheet.title = "关键信息"
    headers = [
        "document_id",
        "角色",
        "平台",
        "指标",
        "指标值",
        "同文篇数",
        "来源数",
        "入边数",
        "说明",
        "标题",
        "正文",
        "URL",
        "来源",
        "作者",
        "发布时间",
        "国家",
        "语言",
    ]
    sheet.append(headers)
    for item in plan:
        doc = fields.get(item["document_id"], {})
        sheet.append(
            [
                item["document_id"],
                item["角色"],
                item["平台"],
                item["指标"],
                item["指标值"],
                item["同文篇数"],
                item["来源数"],
                item["入边数"],
                item["说明"],
                doc.get("标题", ""),
                doc.get("正文", ""),
                doc.get("URL", ""),
                doc.get("来源", ""),
                doc.get("作者", ""),
                doc.get("发布时间", ""),
                doc.get("国家", ""),
                doc.get("语言", ""),
            ]
        )
    buffer = BytesIO()
    book.save(buffer)
    filename = quote(f"关键信息-{block}.xlsx")
    return Response(
        content=buffer.getvalue(),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{filename}"},
    )


@app.post(
    "/v1/analysis/refresh",
    response_model=AnalysisRefreshResponse,
    dependencies=[Depends(verify_api_key)],
)
async def refresh_analysis(
    keyword_id: str = Query(..., min_length=1, max_length=128),
    task_ids: Optional[str] = Query(None, description="可选；省略则按 keywordId 自动发现任务"),
    metrics: Optional[str] = Query(
        None,
        description="可选；逗号分隔 metric，省略则刷新全部",
    ),
):
    if task_ids:
        parsed_ids = parse_task_ids(task_ids)
    else:
        parsed_ids = task_repo.list_usable_task_ids_for_keyword(keyword_id)
        if not parsed_ids:
            raise HTTPException(status_code=404, detail="未找到可分析的任务")

    metric_list: list[str] | None = None
    if metrics:
        metric_list = [p.strip() for p in metrics.split(",") if p.strip()]
        unknown = [m for m in metric_list if m not in analysis_repo.METRIC_COMPUTERS]
        if unknown:
            raise HTTPException(status_code=400, detail=f"未知 metric: {','.join(unknown)}")
        if not metric_list:
            raise HTTPException(status_code=400, detail="metrics 不能为空")

    metrics_refreshed = analysis_repo.refresh_snapshots(
        keyword_id, parsed_ids, metrics=metric_list
    )
    summary = analysis_repo.compute_summary(parsed_ids, analysis_repo.AnalysisParams())
    return AnalysisRefreshResponse(
        keyword_id=keyword_id,
        metrics_refreshed=metrics_refreshed,
        task_ids=[str(t) for t in parsed_ids],
        document_count=int(summary.get("document_count") or 0),
    )


@app.get(
    "/v1/stats/keywords",
    response_model=KeywordDocumentStatsListResponse,
    dependencies=[Depends(verify_api_key)],
)
async def get_keyword_document_stats(
    ids: str = Query(..., description="逗号分隔的业务 keywordId"),
):
    """批量读取关键词并集统计缓存；缺失的 id 不出现在 items 中。"""
    keyword_ids = [p.strip() for p in ids.split(",") if p.strip()]
    if not keyword_ids:
        raise HTTPException(status_code=400, detail="ids 不能为空")
    if len(keyword_ids) > 200:
        raise HTTPException(status_code=400, detail="一次最多查询 200 个 keywordId")

    rows = stats_repo.get_keyword_stats(keyword_ids)
    items: list[KeywordDocumentStatsItem] = []
    for row in rows:
        by_mt = row.by_media_type if isinstance(row.by_media_type, dict) else {}
        items.append(
            KeywordDocumentStatsItem(
                keyword_id=row.keyword_id,
                union_count=int(row.union_count or 0),
                by_media_type={str(k): int(v) for k, v in by_mt.items()},
                largest_task_id=row.largest_task_id,
                display_started_at=row.display_started_at,
                display_completed_at=row.display_completed_at,
                status=row.status,
                computed_at=row.computed_at,
            )
        )
    return KeywordDocumentStatsListResponse(items=items)


@app.post(
    "/v1/stats/keywords/{keyword_id}/refresh",
    response_model=KeywordDocumentStatsRefreshResponse,
    dependencies=[Depends(verify_api_key)],
)
async def refresh_keyword_document_stats(keyword_id: str):
    """手动/回填：重算单关键词并集统计（只写 stats 表）。"""
    kid = keyword_id.strip()
    if not kid:
        raise HTTPException(status_code=400, detail="keyword_id 不能为空")
    try:
        result = stats_repo.recompute_keyword_stats(kid, allow_approx=True)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"统计重算失败: {e}") from e
    return KeywordDocumentStatsRefreshResponse(
        keyword_id=result["keyword_id"],
        union_count=int(result["union_count"]),
        by_media_type=result.get("by_media_type") or {},
        largest_task_id=result.get("largest_task_id"),
        status=str(result.get("status") or "ready"),
    )


@app.post("/v1/exports/a11", dependencies=[Depends(verify_api_key)])
async def export_a11(body: A11ExportRequest):
    """登记 A11 导出。约 2 万条以内由页面等到文件后直接下载，更大的可离开页面。"""
    from batch.a11_jobs import A11ExportError, start_a11_export

    try:
        return await asyncio.to_thread(start_a11_export, body.task_ids, body.task_name, body.scope_key)
    except A11ExportError as e:
        raise HTTPException(status_code=e.status_code, detail=str(e)) from e
    except Exception as e:
        logger.exception("A11 导出登记失败")
        raise HTTPException(status_code=500, detail="导出登记失败") from e


@app.get("/v1/exports/a11/latest", dependencies=[Depends(verify_api_key)])
async def latest_a11_export(scope_key: str = Query(..., min_length=1)):
    from batch.a11_jobs import get_latest_public

    job = get_latest_public(scope_key)
    if not job:
        raise HTTPException(status_code=404, detail="没有导出任务")
    return job


@app.get("/v1/exports/a11/jobs/{job_id}", dependencies=[Depends(verify_api_key)])
async def get_a11_export_job(job_id: str):
    from batch.a11_jobs import get_job_public

    job = get_job_public(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="导出任务不存在")
    return job


@app.get("/v1/exports/a11/jobs/{job_id}/file", dependencies=[Depends(verify_api_key)])
async def download_a11_export_file(job_id: str):
    from batch.a11_jobs import export_file

    found = export_file(job_id)
    if not found:
        raise HTTPException(status_code=404, detail="导出文件尚未准备好")
    path, filename = found
    return FileResponse(path, media_type="application/zip", filename=filename)


def _export_paths(task_id: UUID) -> dict[str, Path]:
    from batch.export import default_export_root

    base = default_export_root() / str(task_id)
    return {
        "dir": base,
        "jsonl": base / "result.jsonl",
        "xlsx": base / "result.xlsx",
        "meta": base / "meta.json",
    }


@app.post("/v1/tasks/{task_id}/export", dependencies=[Depends(verify_api_key)])
async def export_task(task_id: UUID, body: ExportRequest | None = None):
    """生成 JSONL + Excel（Excel 表头=字段对比第二列）。"""
    task = task_repo.get_task(task_id)
    if not task:
        raise HTTPException(status_code=404, detail="任务不存在")
    req = body or ExportRequest()
    try:
        from batch.export import export_task_files

        meta = export_task_files(
            task_id,
            formats=req.formats,
            input_name=req.input_name or "",
        )
        return meta
    except Exception as e:
        logger.exception(f"导出失败 task={task_id}")
        raise HTTPException(status_code=500, detail=str(e)) from e


@app.get("/v1/tasks/{task_id}/export/json", dependencies=[Depends(verify_api_key)])
async def download_export_json(task_id: UUID):
    paths = _export_paths(task_id)
    if not paths["jsonl"].exists():
        # 懒生成
        await export_task(task_id, ExportRequest(formats=["json", "xlsx"]))
    if not paths["jsonl"].exists():
        raise HTTPException(status_code=404, detail="JSON 导出不存在")
    return FileResponse(
        path=paths["jsonl"],
        filename=f"{task_id}.jsonl",
        media_type="application/x-ndjson",
    )


@app.get("/v1/tasks/{task_id}/export/xlsx", dependencies=[Depends(verify_api_key)])
async def download_export_xlsx(task_id: UUID):
    paths = _export_paths(task_id)
    if not paths["xlsx"].exists():
        await export_task(task_id, ExportRequest(formats=["json", "xlsx"]))
    if not paths["xlsx"].exists():
        raise HTTPException(status_code=404, detail="Excel 导出不存在")
    return FileResponse(
        path=paths["xlsx"],
        filename=f"{task_id}.xlsx",
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )


@app.get("/health")
async def health():
    return {
        "status": "healthy",
        "service": _SERVICE_NAME,
        "mode": "standalone" if is_standalone_mode() else "default",
    }


@app.get("/health/worker")
async def health_worker():
    return {
        "status": "healthy",
        "lock_holder": redis_ctl.current_lock_holder(),
        "rate_limit_remaining_sec": redis_ctl.cooldown_remaining_seconds(),
    }


if __name__ == "__main__":
    import uvicorn

    default_port = "18001" if is_standalone_mode() else "18000"
    uvicorn.run(
        "app.main:app",
        host=os.environ.get("API_HOST", "0.0.0.0"),
        port=int(os.environ.get("API_PORT", default_port)),
        reload=True,
    )
